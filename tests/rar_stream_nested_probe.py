"""Opt-in disposable Linux VM probe: nested read-only binds, lazy discovery, real FUSE.

Requires root/CAP_SYS_ADMIN, /dev/fuse, FUSE3, UnRAR 7.00, generated fixtures from
test_RarStreamReuseReal.py, and a working user_allow_other configuration.
Do not run on a live server; all mounts are under a newly created temporary tree.
"""

import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INTEGRATION = REPO / 'docs/rar-stream-reuse/integration'
sys.path.insert(0, str(INTEGRATION))

import mount as guard
import route

MAIN = '01-payload.bin'


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, timeout=30, **kwargs)


def hash_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while data := stream.read(1024**2):
            digest.update(data)
    return digest.hexdigest()


def publish_fixture(fixtures, case, seed, publication):
    # Copy generated test volumes only onto disposable tmpfs, then hardlink.
    original = fixtures / case
    source = seed / case
    source.mkdir(mode=0o755)
    destination = publication / case
    destination.mkdir(mode=0o755)
    for volume in original.iterdir():
        if route.is_rar_volume(volume):
            shutil.copyfile(volume, source / volume.name)
            os.link(source / volume.name, destination / volume.name)
            assert os.path.samefile(source / volume.name, destination / volume.name)
    assert route.classify(destination)['route'] == 'compressed'
    first = next(v for v in destination.iterdir() if route.first_volume(v))
    return Path(case) / first.name / MAIN, hash_file(original / MAIN)


def scan(root):
    # os.walk uses scandir's d_type, as ordinary library scanners do.
    return {Path(folder).relative_to(root) / name for folder, _, names in os.walk(root) for name in names}


def probe(fixtures, uid, gid):
    with tempfile.TemporaryDirectory(prefix='rar-stream-nested-') as name:
        base = Path(name)
        base.chmod(0o755)
        source_fs, output, stored, library = (base / 'sourcefs', base / 'fuse', base / 'stored', base / 'library')
        for path in (source_fs, output, stored, library):
            path.mkdir(mode=0o755)
        os.chown(output, uid, gid)
        (stored / 'compressed').mkdir()
        (stored / 'ordinary.bin').write_bytes(b'generated ordinary reference')
        proc = None
        env = os.environ.copy()
        log = base / 'mount.log'
        nested = library / 'compressed'
        try:
            run('mount', '-t', 'tmpfs', '-o', 'size=256m,mode=755', 'tmpfs', source_fs)
            source, seed = source_fs / 'publication', source_fs / 'seed'
            source.mkdir()
            seed.mkdir()
            initial, initial_hash = publish_fixture(fixtures, 'rar5-multi-m2', seed, source)
            env.update(
                RAR_STREAM_SOURCE=str(source),
                RAR_STREAM_SOURCE_MOUNT=str(source_fs),
                RAR_STREAM_SOURCE_FSTYPES='tmpfs',
                RAR_STREAM_SOURCE_ID='tmpfs',
                RAR_STREAM_MOUNT=str(output),
            )
            cmd = [sys.executable, str(INTEGRATION / 'mount.py')]
            with log.open('wb') as stream:
                proc = subprocess.Popen([*cmd, 'start'], env=env, user=uid, group=gid, stdout=stream, stderr=stream)
            deadline = time.monotonic() + 60
            while not guard.owns_mount(output):
                if proc.poll() is not None:
                    raise RuntimeError(f'mount process exited early: {proc.returncode}')
                if time.monotonic() >= deadline:
                    raise RuntimeError('mount startup timed out')
                time.sleep(0.25)
            subprocess.run([*cmd, 'wait'], env=env, user=uid, group=gid, check=True, timeout=10)
            assert guard.owns_mount(output)
            # Simulate the kernel bind topology only, not Docker or rar2fs.
            run('mount', '--bind', stored, library)
            run('mount', '-o', 'remount,bind,ro', library)
            run('mount', '--bind', output, nested)
            run('mount', '-o', 'remount,bind,ro', nested)
            assert 'ro' in guard.mounts_at(library)[0][2]
            assert guard.owns_mount(nested)

            def verify(relative, expected):
                path = Path('compressed') / relative
                visible = scan(library)
                assert path in visible, f'not discovered by os.walk: {path}; got {visible}'
                assert hash_file(library / path) == expected
                print(f'Verified {path}: {expected}', flush=True)

            assert (library / 'ordinary.bin').read_bytes() == b'generated ordinary reference'
            verify(initial, initial_hash)
            late, late_hash = publish_fixture(fixtures, 'rar4-single-m3', seed, source)
            verify(late, late_hash)
            assert sum(p.name == MAIN for p in scan(library)) == 2
            # A different user can traverse/read with allow_other/default_permissions.
            other = run(
                sys.executable,
                '-c',
                'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())',
                nested / initial,
                user=uid + 1,
                group=gid + 1,
                capture_output=True,
                text=True,
            )
            assert other.stdout.strip() == initial_hash
            assert stat.S_ISDIR(output.stat().st_mode)
            run('umount', nested)
            run('umount', library)
            run(*cmd, 'stop', env=env, user=uid, group=gid)
            assert proc.wait(timeout=30) == 0
            assert not guard.mounts_at(output)
            print('PASS: nested read-only mounts, two archive hashes, new release discovered, clean stop', flush=True)
        finally:
            # Only temporary test-owned mounts. Never lazy-unmount live mounts.
            for path in (nested, library):
                if guard.mounts_at(path):
                    run('umount', path)
            if guard.owns_mount(output):
                run(sys.executable, INTEGRATION / 'mount.py', 'stop', env=env, user=uid, group=gid)
            if proc and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=30)
            if log.exists():
                print(log.read_text(errors='replace'), flush=True)
            if guard.mounts_at(source_fs):
                run('umount', source_fs)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixtures', type=Path)
    parser.add_argument('--uid', type=int, default=1000)
    parser.add_argument('--gid', type=int, default=1000)
    args = parser.parse_args()
    if os.geteuid() != 0 or not Path('/dev/fuse').exists() or args.uid <= 0 or args.gid <= 0:
        parser.error('requires disposable root/FUSE runner and non-root service UID/GID')
    probe(args.fixtures.resolve(strict=True), args.uid, args.gid)
