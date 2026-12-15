"""Integration preparation: read-only classification, recursive routing, mount guards."""

import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import rarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'docs/rar-stream-reuse/integration'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core/tests'))

import mount as guard
import readprobe
import route
from ratarmountcore.mountsource.compositing.automount import AutoMountLayer
from ratarmountcore.mountsource.factory import open_mount_source
from ratarmountcore.mountsource.formats.rar_stream import RarStreamReader
from test_RarStreamReuseReal import (  # noqa: F401
    MAIN,
    MIB,
    create_archive,
    file_hash,
    real_archives,
    real_tools,
    real_unrar,
)

CASES = (
    ('rar4-solid-old-m1', 'compressed', 1),
    ('rar5-solid-m5', 'compressed', 5),
    ('rar4-single-m3', 'compressed', 3),
    ('rar5-multi-m2', 'compressed', 2),
    ('rar5-single-m4', 'compressed', 4),
    ('rar4-stored-multi', 'stored', 0),
    ('rar5-stored-multi', 'stored', 0),
)


def linked_release(archives, case, target):
    _, _, volumes = archives[case]
    target.mkdir()
    for volume in volumes:
        os.link(volume, target / volume.name)
    return target


@pytest.mark.parametrize(('case', 'expected', 'method'), CASES)
def test_classification(real_archives, tmp_path, case, expected, method):  # noqa: F811
    release = linked_release(real_archives, case, tmp_path / 'completed release')
    before = {f: route.identity(f) for f in release.iterdir()}
    result = route.classify(release)
    assert result['route'] == expected, result
    assert result['archives'][0]['methods'] == [method]
    assert result['archives'][0]['volumes'] == len(before)
    assert before == {f: route.identity(f) for f in release.iterdir()}
    assert all(f.stat().st_nlink >= 2 for f in release.iterdir())


def test_plain_and_mixed(real_archives, real_tools, tmp_path):  # noqa: F811
    plain = tmp_path / 'ordinary.nsp'
    plain.write_bytes(b'generated plain file')
    assert route.classify(plain)['route'] == 'stored'
    release = tmp_path / 'mixed'
    release.mkdir()
    linked_release(real_archives, 'rar4-stored-multi', release / 'stored')
    linked_release(real_archives, 'rar5-multi-m2', release / 'compressed')
    os.link(plain, release / plain.name)
    assert route.classify(release)['route'] == 'compressed'

    # Actual mixed methods in one archive, not just mixed archives.
    root = tmp_path / 'mixed-methods'
    root.mkdir()
    (root / 'first.bin').write_bytes(b'stored data' * 1024)
    (root / 'second.bin').write_bytes(b'compressed data' * 1024)
    creator, _ = real_tools
    archive = create_archive(creator, root, (4, 0, False, 0, False, 0), ['first.bin'])
    subprocess.run(
        [str(creator), 'a', '-ma4', '-m1', '-ep', '-idq', '-y', str(archive), 'second.bin'],
        cwd=root,
        check=True,
        timeout=30,
        stdout=subprocess.PIPE,
    )
    result = route.classify(root)
    assert result['route'] == 'compressed', result
    assert result['archives'][0]['methods'] == [0, 1]


def test_incomplete_or_corrupt(real_archives, real_tools, tmp_path):  # noqa: F811
    release = linked_release(real_archives, 'rar4-solid-old-m1', tmp_path / 'missing')
    (release / 'fixture.r02').unlink()
    assert route.classify(release)['route'] == 'hold'
    release = linked_release(real_archives, 'rar5-solid-m5', tmp_path / 'orphan')
    next(release.glob('*.part01.rar')).unlink()
    assert route.classify(release)['route'] == 'hold'
    release = linked_release(real_archives, 'rar4-stored-multi', tmp_path / 'truncated')
    last = sorted(release.glob('*.r??'))[-1]
    content = last.read_bytes()
    # Do NOT modify the hardlinked fixture.
    last.unlink()
    last.write_bytes(content[:-8])
    assert route.classify(release)['route'] == 'hold'
    (tmp_path / 'bad.rar').write_bytes(b'not a rar')
    assert route.classify(tmp_path / 'bad.rar')['route'] == 'hold'
    root = tmp_path / 'encrypted'
    root.mkdir()
    (root / 'payload.bin').write_bytes(b'generated data' * 100)
    creator, _ = real_tools
    subprocess.run(
        [str(creator), 'a', '-ma5', '-hpfixture-password', '-idq', '-y', str(root / 'encrypted.rar'), 'payload.bin'],
        cwd=root,
        check=True,
        timeout=30,
        stdout=subprocess.PIPE,
    )
    assert route.classify(root)['route'] == 'hold'


def test_unknown_and_symlink(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    assert route.classify(root)['route'] == 'hold'
    (root / 'unknown.001').write_bytes(b'payload')
    assert route.classify(root)['route'] == 'hold'
    (root / 'unknown.001').unlink()
    (root / 'link').symlink_to(tmp_path / 'nonexistent')
    assert route.classify(root)['route'] == 'hold'
    (root / 'link').unlink()
    os.mkfifo(root / 'special')
    assert route.classify(root)['route'] == 'hold'


def test_inventory_read_only(real_archives, tmp_path):  # noqa: F811
    stored, compressed = tmp_path / 'stored', tmp_path / 'compressed'
    stored.mkdir()
    compressed.mkdir()
    (stored / 'compressed').mkdir()
    (stored / 'same').write_text('plain', encoding='utf-8')
    (compressed / 'same').write_text('plain', encoding='utf-8')
    linked_release(real_archives, 'rar4-solid-old-m1', stored / 'misrouted')
    linked_release(real_archives, 'rar5-multi-m2', compressed / 'correct')
    (stored / 'plain').write_text('plain', encoding='utf-8')
    (stored / 'broken.rar').write_text('bad', encoding='utf-8')
    result = route.inventory(stored, compressed, 'compressed')
    assert sorted(row['action'] for row in result) == [
        'keep',
        'keep',
        'review-collision',
        'review-collision',
        'review-hold',
        'review-move',
    ]
    assert len(result) == 6
    (stored / 'compressed' / 'unexpected').touch()
    with pytest.raises(route.HoldError, match='sentinel'):
        route.inventory(stored, compressed, 'compressed')
    with pytest.raises(route.HoldError, match='disjoint'):
        route.inventory(stored, stored, 'compressed')


def test_lazy_recursive_view(real_archives, real_unrar, tmp_path):  # noqa: F811
    root = tmp_path / 'compressed'
    root.mkdir()
    old = linked_release(real_archives, 'rar4-solid-old-m1', root / 'old')
    new = linked_release(real_archives, 'rar5-solid-m5', root / 'new')
    opts = {
        'rarStreamReuse': True,
        'recursionDepth': 1,
        'recursiveExtensions': route.RECURSIVE_EXTENSIONS.split(','),
        'lazyMounting': True,
        'prioritizedBackends': ['rarfile'],
    }
    with AutoMountLayer(open_mount_source(str(root)), **opts) as source:
        for folder, case in ((old, 'rar4-solid-old-m1'), (new, 'rar5-solid-m5')):
            rel = '/' + folder.name
            modes = source.list_mode(rel)
            for name, mode in modes.items():
                assert bool(stat.S_ISDIR(mode)) == route.first_volume(folder / name)
            for name in source.list(rel):
                info = source.lookup(f'{rel}/{name}')
                assert bool(stat.S_ISDIR(info.mode)) == route.first_volume(folder / name)
            archive, reference, _ = real_archives[case]
            member = source.lookup(f'{rel}/{archive.name}/{MAIN}')
            assert member
            with source.open(member) as reader:
                assert isinstance(reader, RarStreamReader)
                reader.seek(4 * MIB)
                with reference.open('rb') as expected:
                    expected.seek(4 * MIB)
                    assert reader.read(MIB) == expected.read(MIB)
        # Discover a new completed release without restarting the mount.
        late = linked_release(real_archives, 'rar5-multi-m2', root / 'added-after-mount')
        archive, reference, _ = real_archives['rar5-multi-m2']
        assert late.name in source.list('/')
        assert stat.S_ISDIR(source.list_mode('/' + late.name)[archive.name])
        info = source.lookup(f'/{late.name}/{archive.name}/{MAIN}')
        with source.open(info) as reader:
            assert isinstance(reader, RarStreamReader)
            assert hashlib.sha256(reader.read()).hexdigest() == file_hash(reference)
        # Mixed groups may contain stored RARs; their reader is unchanged.
        stored = linked_release(real_archives, 'rar5-stored-multi', root / 'stored-in-mixed')
        archive, reference, _ = real_archives['rar5-stored-multi']
        info = source.lookup(f'/{stored.name}/{archive.name}/{MAIN}')
        with source.open(info) as reader:
            assert isinstance(reader, rarfile.DirectReader)
            reader.seek(8 * MIB)
            with reference.open('rb') as expected:
                expected.seek(8 * MIB)
                assert reader.read(MIB) == expected.read(MIB)
        plain = root / 'ordinary.nsp'
        plain.write_bytes(b'plain generated')
        with source.open(source.lookup('/ordinary.nsp')) as reader:
            assert reader.read() == b'plain generated'
        # Exactly one virtual directory per archive set, no volume continuation.
        assert len(source.mounted) == 5


def test_mountinfo_guard(tmp_path, monkeypatch):
    mountpoint = tmp_path / 'some space'
    mountinfo = tmp_path / 'mountinfo'
    encoded = str(mountpoint).replace(' ', r'\040')
    mountinfo.write_text(
        f'42 23 0:44 / {encoded} ro,nosuid,nodev - fuse {guard.FSNAME} ro\n',
        encoding='utf-8',
    )
    assert guard.mounts_at(mountpoint, mountinfo) == [('fuse', guard.FSNAME, ['ro', 'nosuid', 'nodev'])]
    entries = [('fuse', guard.FSNAME, ['ro'])]
    monkeypatch.setattr(guard, 'mounts_at', lambda _path: entries)
    assert guard.owns_mount(mountpoint)
    for wrong in (
        [('fuse', guard.FSNAME, ['rw'])],
        [('ext4', guard.FSNAME, ['ro'])],
        [('fuse', 'other', ['ro'])],
        entries + entries,
    ):
        with patch.object(guard, 'mounts_at', return_value=wrong), patch.object(subprocess, 'run') as command:
            assert not guard.owns_mount(mountpoint)
            with pytest.raises(RuntimeError, match='unexpected'):
                guard.stop(mountpoint)
            command.assert_not_called()


def test_start_fails_closed(tmp_path, monkeypatch):
    source, mountpoint, source_root = tmp_path / 'src', tmp_path / 'mount', tmp_path
    source.mkdir()
    mountpoint.mkdir()
    # Missing or wrong source mount cannot be mistaken for an empty source.
    monkeypatch.setattr(guard, 'mounts_at', lambda _p: [])
    with pytest.raises(RuntimeError, match='expected source filesystem'):
        guard.start(source, mountpoint, source_root, ['nfs4'], 'test:/export')
    # Nonempty or already mounted output never launches even with valid source.
    monkeypatch.setattr(guard, 'check_source', lambda *_args: None)
    (mountpoint / 'unexpected').touch()
    with pytest.raises(RuntimeError, match='not empty'):
        guard.start(source, mountpoint, source_root, ['nfs4'], 'test:/export')
    monkeypatch.setattr(guard, 'mounts_at', lambda _p: [('fuse', 'other', ['rw'])])
    with pytest.raises(RuntimeError, match='already mounted'):
        guard.start(source, mountpoint, source_root, ['nfs4'], 'test:/export')


def test_full_reference_readprobe(tmp_path):
    payload = b'generated bytes' * 700_001
    file = tmp_path / 'fixture.bin'
    file.write_bytes(payload)
    result = readprobe.probe(file, hashlib.sha256(payload).hexdigest(), progress=False)
    assert result['matches']
    assert result['range_opens'] == 2
    assert result['bytes'] == len(payload)
    assert not readprobe.probe(file, '0' * 64, progress=False)['matches']


def test_default_lazy_mode_unchanged(real_archives, tmp_path):  # noqa: F811
    release = linked_release(real_archives, 'rar5-multi-m2', tmp_path / 'root')
    archive, _, _ = real_archives['rar5-multi-m2']
    options = {
        'rarStreamReuse': False,
        'recursionDepth': 1,
        'recursiveExtensions': route.RECURSIVE_EXTENSIONS.split(','),
        'lazyMounting': True,
        'prioritizedBackends': ['rarfile'],
    }
    with AutoMountLayer(open_mount_source(str(release)), **options) as source:
        assert stat.S_ISREG(source.list_mode('/')[archive.name])
        assert stat.S_ISDIR(source.lookup('/' + archive.name).mode)
        assert stat.S_ISDIR(source.list_mode('/')[archive.name])


def test_route_only_cli(tmp_path):
    script = Path(route.__file__)
    plain = tmp_path / 'plain.bin'
    plain.write_bytes(b'plain')
    result = subprocess.run(
        [sys.executable, str(script), 'classify', '--route-only', str(plain)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == 'stored'
    assert '"route": "stored"' in result.stderr
    broken = tmp_path / 'broken.rar'
    broken.write_bytes(b'not rar')
    result = subprocess.run(
        [sys.executable, str(script), 'classify', '--route-only', str(broken)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout.strip() == 'hold'
