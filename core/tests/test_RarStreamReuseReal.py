"""Opt-in real RAR validation with locally supplied RAR 6.24 and UnRAR 7.00.

Run only with authorized vendor tools; does not download tools or use user archives.
All fixture data is generated in pytest's temporary directories.
"""

import contextlib
import errno
import hashlib
import json
import os
import random
import shutil
import stat
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest
import rarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ratarmountcore.mountsource.formats import rar
from ratarmountcore.mountsource.formats.rar_stream import RarStreamPool, RarStreamReader

MIB = 1024**2
MAIN = '01-payload.bin'
PREFIX = '00-prefix.bin'
TAIL = '02-tail.bin'
LARGE_SIZE = 96 * MIB
SMALL_SIZE = 12 * MIB

# format, method, solid, volume size, old RAR4 volume names, payload size
CASES = {
    'rar4-solid-old-m1': (4, 1, True, 8, True, LARGE_SIZE),
    'rar5-solid-m5': (5, 5, True, 8, False, LARGE_SIZE),
    'rar4-single-m3': (4, 3, False, 0, False, SMALL_SIZE),
    'rar5-multi-m2': (5, 2, False, 4, False, SMALL_SIZE),
    'rar5-single-m4': (5, 4, False, 0, False, SMALL_SIZE),
    'rar4-stored-multi': (4, 0, False, 4, True, SMALL_SIZE),
    'rar5-stored-multi': (5, 0, False, 4, False, SMALL_SIZE),
}


def setup_unrar(executable):
    rarfile.UNRAR_TOOL = str(executable)
    rarfile.tool_setup(unrar=True, unar=False, bsdtar=False, sevenzip=False, sevenzip2=False, force=True)


@pytest.fixture(scope='session')
def real_tools():
    if sys.platform != 'linux':
        pytest.skip('real RAR metrics harness targets Linux')
    creator = os.environ.get('RAR_STREAM_REAL_RAR')
    decoder = os.environ.get('RAR_STREAM_REAL_UNRAR')
    if not creator and not decoder:
        pytest.skip('real RAR validation requires explicit RAR_STREAM_REAL_RAR and RAR_STREAM_REAL_UNRAR')
    assert creator, 'RAR must be provided'
    assert decoder, 'UnRAR must be provided'
    assert os.access(creator, os.X_OK)
    assert os.access(decoder, os.X_OK)
    return Path(creator).resolve(), Path(decoder).resolve()


@pytest.fixture
def real_unrar(real_tools, monkeypatch):
    _, decoder = real_tools
    monkeypatch.setattr(rarfile, 'UNRAR_TOOL', str(decoder))
    monkeypatch.setattr(rarfile, 'CURRENT_SETUP', None)
    setup_unrar(decoder)
    return decoder


def generate_payload(path, size, seed):
    """Variable bytes in each block, with some compressible redundancy."""
    rng = random.Random(seed)
    with path.open('wb') as output:
        for _ in range(size // MIB):
            block = rng.randbytes(3 * MIB // 4)
            output.write(block)
            output.write(block[: MIB // 4])


def create_archive(creator, root, spec, files):
    version, method, solid, split, oldNames, _ = spec
    archive = root / 'fixture.rar'
    command = [
        str(creator),
        'a',
        f'-ma{version}',
        f'-m{method}',
        '-md4m',
        '-ds',
        '-s' if solid else '-s-',
        '-ep',
        '-idq',
        '-y',
    ]
    if split:
        command.append(f'-v{split}m')
    if oldNames:
        command.append('-vn')
    command.extend([str(archive), *files])
    subprocess.run(command, cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
    if not archive.exists():
        archive = min(root.glob('fixture.part*.rar'), key=lambda path: int(path.stem.split('part')[-1]))
    return archive


def file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while data := stream.read(MIB):
            digest.update(data)
    return digest.hexdigest()


def extract_hash(decoder, archive, member):
    # Independent vendor extraction, streamed to a hash without persisting an extracted copy.
    command = [str(decoder), 'p', '-inul', '-p-', str(archive), member]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        digest = hashlib.sha256()
        assert proc.stdout is not None
        while data := proc.stdout.read(MIB):
            digest.update(data)
        assert proc.wait(timeout=30) == 0
    return digest.hexdigest()


@pytest.fixture(scope='session')
def real_archives(real_tools, tmp_path_factory):
    creator, decoder = real_tools
    base = tmp_path_factory.mktemp('real-rar')
    result = {}
    for case, spec in CASES.items():
        root = base / case
        root.mkdir()
        for name, size, seed in ((PREFIX, 2 * MIB, 11), (MAIN, spec[-1], 42), (TAIL, 3 * MIB, 83)):
            generate_payload(root / name, size, seed)
        archive = create_archive(creator, root, spec, [PREFIX, MAIN, TAIL])
        with rarfile.RarFile(archive) as source:
            volumes = [Path(p) for p in source.volumelist()]
            info = source.getinfo(MAIN)
            assert isinstance(info, rarfile.Rar3Info if spec[0] == 4 else rarfile.Rar5Info)
            assert info.compress_type == rarfile.RAR_M0 + spec[1]
            assert source.is_solid() == spec[2]
            assert (len(volumes) > 1) == bool(spec[3])
            assert info.file_size == spec[-1]
        assert extract_hash(decoder, archive, MAIN) == file_hash(root / MAIN)
        result[case] = (archive, root / MAIN, volumes)
        print(f'{case}: {len(volumes)} volume(s), {spec[-1] // MIB} MiB, vendor SHA256 verified', flush=True)
    return result


class RealDecoderMeasurements:
    """Counts actual UnRAR launches and bytes consumed from its stdout."""

    def __init__(self):
        self.processes = []
        self.bytes = 0
        self.peakActive = 0
        self.sampledPeakRssKib = 0
        self.tempfiles = set()
        self._nextSample = 0.0

    def _sample_rss(self, proc):
        now = time.monotonic()
        if proc is None or now < self._nextSample:
            return
        self._nextSample = now + 0.02
        # Sample the child's own RSS, not its inherited fork high-water mark.
        try:
            for line in Path(f'/proc/{proc.pid}/status').read_text().splitlines():
                if line.startswith('VmRSS:'):
                    self.sampledPeakRssKib = max(self.sampledPeakRssKib, int(line.split()[1]))
                    break
        except FileNotFoundError:
            pass  # The child may have already exited.

    @contextlib.contextmanager
    def instrument(self):
        realPopen = rarfile.custom_popen
        realRead = rarfile.PipeReader._read

        def popen(command):
            proc = realPopen(command)
            self.processes.append(proc)
            self.peakActive = max(self.peakActive, sum(p.returncode is None for p in self.processes))
            self._nextSample = 0.0
            self._sample_rss(proc)
            return proc

        def read(instance, count):
            data = realRead(instance, count)
            self.bytes += len(data)
            if instance._tempfile:
                self.tempfiles.add(Path(instance._tempfile))
            self._sample_rss(instance._proc)
            return data

        with patch.object(rarfile, 'custom_popen', popen), patch.object(rarfile.PipeReader, '_read', read):
            yield self

    def assert_reaped(self):
        # Don't call poll() here: it can reap a process and hide a missed wait.
        assert all(proc.returncode is not None for proc in self.processes)
        assert all(proc.stdout is not None and proc.stdout.closed for proc in self.processes)
        assert not any(path.exists() for path in self.tempfiles)


def verify_range(source, info, reference, offset, count, reuse):
    with source.open(info, buffering=0) as reader:
        assert isinstance(reader, RarStreamReader) == reuse
        reader.seek(offset)
        actual = reader.read(count)
    reference.seek(offset)
    assert actual == reference.read(count)


def benchmark_ranges(decoder, archive, referencePath, reuse):
    """Isolate parent/child CPU and RSS high-water measurements in a fresh process."""
    import resource

    setup_unrar(decoder)
    measure = RealDecoderMeasurements()
    childBefore = resource.getrusage(resource.RUSAGE_CHILDREN)
    selfBefore = resource.getrusage(resource.RUSAGE_SELF)
    start = time.monotonic()
    digest = hashlib.sha256()
    delivered = 0
    historyPeak = 0
    with (
        measure.instrument(),
        rar.RarMountSource(str(archive), rarStreamReuse=reuse) as source,
        referencePath.open('rb') as reference,
    ):
        info = source.lookup('/' + MAIN)
        assert info is not None
        for offset in range(0, info.size, 8 * MIB):
            with source.open(info, buffering=0) as reader:
                reader.seek(offset)
                data = reader.read(8 * MIB)
            assert data == reference.read(len(data))
            digest.update(data)
            delivered += len(data)
            historyPeak = max(historyPeak, len(rar.RAR_STREAM_POOL._history))
    elapsed = time.monotonic() - start
    measure.assert_reaped()
    assert measure.processes[-1].returncode == 0
    childAfter = resource.getrusage(resource.RUSAGE_CHILDREN)
    selfAfter = resource.getrusage(resource.RUSAGE_SELF)
    assert delivered == referencePath.stat().st_size
    assert digest.hexdigest() == file_hash(referencePath)
    assert len(rar.RAR_STREAM_POOL._history) == 0
    return {
        'launches': len(measure.processes),
        'stdout_bytes': measure.bytes,
        'delivered_bytes': delivered,
        'seconds': round(elapsed, 3),
        'child_cpu_seconds': round(
            childAfter.ru_utime + childAfter.ru_stime - childBefore.ru_utime - childBefore.ru_stime, 3
        ),
        'python_cpu_seconds': round(
            selfAfter.ru_utime + selfAfter.ru_stime - selfBefore.ru_utime - selfBefore.ru_stime, 3
        ),
        'python_peak_rss_kib': selfAfter.ru_maxrss,
        'child_os_highwater_rss_kib': childAfter.ru_maxrss,
        'child_sampled_peak_rss_kib': measure.sampledPeakRssKib,
        'peak_active_children': measure.peakActive,
        'history_peak_bytes': historyPeak,
        'sha256': digest.hexdigest(),
    }


@pytest.mark.parametrize('case', ['rar4-solid-old-m1', 'rar5-solid-m5'])
def test_real_sequential_ranges(real_tools, real_archives, case):
    archive, reference, _ = real_archives[case]
    _, decoder = real_tools
    results = []
    for reuse in (False, True):
        raw = subprocess.check_output(
            [sys.executable, __file__, str(decoder), str(archive), str(reference), str(int(reuse))],
            text=True,
            timeout=180,
        )
        result = json.loads(raw)
        print(f'{case} reuse={reuse}: {json.dumps(result, sort_keys=True)}', flush=True)
        results.append(result)
    baseline, candidate = results
    assert baseline['sha256'] == candidate['sha256']
    assert baseline['delivered_bytes'] == candidate['delivered_bytes'] == LARGE_SIZE
    assert baseline['launches'] == 12
    assert candidate['launches'] == 1
    assert baseline['stdout_bytes'] == 624 * MIB
    assert candidate['stdout_bytes'] == LARGE_SIZE
    assert candidate['history_peak_bytes'] == 64 * MIB
    assert candidate['peak_active_children'] == 1


@pytest.mark.parametrize('case', list(CASES))
def test_real_offsets_and_member_switches(real_unrar, real_archives, case):
    archive, referencePath, _ = real_archives[case]
    compressed = CASES[case][1] > 0
    size = referencePath.stat().st_size
    for reuse in (False, True):
        measure = RealDecoderMeasurements()
        with (
            measure.instrument(),
            rar.RarMountSource(str(archive), rarStreamReuse=reuse) as source,
            referencePath.open('rb') as reference,
        ):
            info = source.lookup('/' + MAIN)
            assert info is not None
            # Reopen at high offsets, rewind (including outside the ring for the large files), and cross the end.
            for offset, count in [(0, 123), (size - MIB, 2 * MIB), (size - 3 * MIB, 12345), (3 * MIB, 2 * MIB)]:
                verify_range(source, info, reference, offset, count, reuse and compressed)
            with source.open(info, buffering=0) as first, source.open(info, buffering=0) as second:
                first.seek(31)
                second.seek(size - 123)
                reference.seek(31)
                assert first.read(997) == reference.read(997)
                reference.seek(size - 123)
                assert second.read(1024) == reference.read(1024)
                assert first.tell() == 1028
                tail = source.lookup('/' + TAIL)
                assert tail is not None
                with (referencePath.parent / TAIL).open('rb') as tailReference:
                    verify_range(source, tail, tailReference, MIB, 65537, reuse and compressed)
                reference.seek(1028)
                assert first.read(123) == reference.read(123)
        measure.assert_reaped()
        if not compressed:
            assert not measure.processes
        elif reuse:
            assert measure.peakActive == 1


def copy_volumes(tmp_path, archive, volumes):
    for volume in volumes:
        shutil.copyfile(volume, tmp_path / volume.name)
    return tmp_path / archive.name, [tmp_path / volume.name for volume in volumes]


@pytest.mark.parametrize('case', ['rar4-solid-old-m1', 'rar5-solid-m5'])
@pytest.mark.parametrize('fault', ['missing', 'corrupt'])
def test_real_preexisting_archive_fault(real_unrar, real_archives, tmp_path, case, fault):
    archive, _, volumes = real_archives[case]
    damaged, copies = copy_volumes(tmp_path, archive, volumes)
    target = copies[len(copies) // 2]
    if fault == 'missing':
        target.unlink()
    else:
        with target.open('r+b') as stream:
            stream.seek(target.stat().st_size // 2)
            value = stream.read(1)
            stream.seek(-1, os.SEEK_CUR)
            stream.write(bytes([value[0] ^ 0xFF]))
    check = subprocess.run(
        [str(real_unrar), 't', '-inul', '-p-', str(damaged)],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    assert check.returncode != 0, 'Fixture must actually fail independent validation'

    measure = RealDecoderMeasurements()

    def read_all():
        with rar.RarMountSource(str(damaged), rarStreamReuse=True) as source:
            info = source.lookup('/' + MAIN)
            assert info is not None
            with source.open(info, buffering=0) as reader:
                while reader.read(MIB):
                    pass

    with measure.instrument(), pytest.raises((OSError, rarfile.Error)):
        read_all()
    measure.assert_reaped()
    assert not rar.RAR_STREAM_POOL._history
    assert rar.RAR_STREAM_POOL._decoder is None


@pytest.mark.parametrize('case', ['rar4-solid-old-m1', 'rar5-solid-m5'])
def test_real_volume_change_invalidates_active_reader(real_unrar, real_archives, tmp_path, case):
    archive, _, volumes = real_archives[case]
    changed, copies = copy_volumes(tmp_path, archive, volumes)
    measure = RealDecoderMeasurements()
    with measure.instrument(), rar.RarMountSource(str(changed), rarStreamReuse=True) as source:
        info = source.lookup('/' + MAIN)
        assert info is not None
        with source.open(info, buffering=0) as reader:
            reader.read(128)
            copies[-1].unlink()
            # Force the normal open-time full identity check.
            with pytest.raises(OSError, match='volumes changed') as exc:
                source.open(info)
            assert exc.value.errno == errno.ESTALE
            with pytest.raises(OSError, match='volumes changed') as exc:
                reader.read(128)
            assert exc.value.errno == errno.ESTALE
            measure.assert_reaped()
            assert not rar.RAR_STREAM_POOL._history


def test_real_idle_and_cancellation(real_unrar, real_archives, monkeypatch):
    archive, reference, _ = real_archives['rar4-solid-old-m1']
    pool = RarStreamPool(historySize=64 * MIB, idleSeconds=0.2)
    monkeypatch.setattr(rar, 'RAR_STREAM_POOL', pool)
    measure = RealDecoderMeasurements()
    with measure.instrument(), rar.RarMountSource(str(archive), rarStreamReuse=True) as source:
        info = source.lookup('/' + MAIN)
        assert info is not None
        with source.open(info, buffering=0) as reader, reference.open('rb') as expected:
            assert reader.read(MIB) == expected.read(MIB)
            assert len(measure.processes) == 1
            deadline = time.monotonic() + 10
            while measure.processes[0].returncode is None and time.monotonic() < deadline:
                time.sleep(0.02)
            measure.assert_reaped()
            assert not pool._history
            assert reader.read(MIB) == expected.read(MIB)
            assert len(measure.processes) == 2
            with (
                patch.object(rarfile.PipeReader, '_read', side_effect=KeyboardInterrupt),
                pytest.raises(KeyboardInterrupt),
            ):
                reader.read(MIB)
            measure.assert_reaped()
            assert not pool._history
            assert reader.read(MIB) == expected.read(MIB)
    measure.assert_reaped()


def test_real_large_offset(real_tools, real_unrar, tmp_path):
    creator, _ = real_tools
    # Sparse reference with offset-dependent markers, not an actual compression-ratio benchmark.
    # This crosses the signed 32-bit boundary without holding gigabytes in memory.
    size = 2048 * MIB + 8 * MIB
    reference = tmp_path / MAIN
    with reference.open('wb') as stream:
        stream.truncate(size)
        for offset in range(0, size, MIB):
            stream.seek(offset)
            stream.write(hashlib.sha256(str(offset).encode()).digest() * 128)
    archive = create_archive(creator, tmp_path, (4, 1, True, 2, True, size), [MAIN])
    assert extract_hash(real_unrar, archive, MAIN) == file_hash(reference)
    measure = RealDecoderMeasurements()
    with (
        measure.instrument(),
        rar.RarMountSource(str(archive), rarStreamReuse=True) as source,
        reference.open('rb') as expected,
    ):
        info = source.lookup('/' + MAIN)
        assert info is not None
        for offset, count in [(1024 * MIB, MIB), (2048 * MIB, MIB), (2047 * MIB, MIB), (size - MIB, 2 * MIB)]:
            verify_range(source, info, expected, offset, count, True)
        assert len(measure.processes) == 1
        assert measure.bytes == size
        assert measure.peakActive == 1
        assert len(rar.RAR_STREAM_POOL._history) <= 64 * MIB
    measure.assert_reaped()
    print(f'large offset: {size // MIB} MiB decoded, one launch, verified beyond 2 GiB', flush=True)


@pytest.mark.parametrize('version', [4, 5])
def test_real_windows_permissions(real_tools, real_unrar, tmp_path, version):
    creator, _ = real_tools
    # Generate a compressed archive, then replace only its member header OS/mode
    # attributes and header CRC to reproduce a Windows-created archive.
    (tmp_path / 'folder').mkdir()
    payload = b'Windows attribute regression\n' * 8192
    (tmp_path / 'folder' / MAIN).write_bytes(payload)
    archive = tmp_path / 'windows.rar'
    subprocess.run(
        [str(creator), 'a', f'-ma{version}', '-m1', '-idq', '-r', '-y', str(archive), 'folder'],
        cwd=tmp_path,
        check=True,
        timeout=30,
        stdout=subprocess.PIPE,
    )

    def vint(value):
        result = bytearray()
        while value >= 128:
            result.append((value & 127) | 128)
            value >>= 7
        result.append(value)
        return result

    content = bytearray(archive.read_bytes())
    with rarfile.RarFile(archive) as source:
        assert source.getinfo('folder/' + MAIN).compress_type == rarfile.RAR_M1
        for info in sorted(source.infolist(), key=lambda entry: entry.header_offset, reverse=True):
            start = info.header_offset
            header = content[start : start + info.header_size]
            mode = 0x10 if info.is_dir() else 0x20
            if version == 4:
                header[15] = rarfile.RAR_OS_WIN32
                struct.pack_into('<I', header, 28, mode)
                struct.pack_into('<H', header, 0, zlib.crc32(header[2:]) & 0xFFFF)
            else:
                # Locate RAR5 variable-length mode and host OS fields. Rewrite
                # header length and CRC, preserving payload and other metadata.
                _, bodyStart = rarfile.load_vint(header, 4)
                _, pos = rarfile.load_vint(header, bodyStart)
                flags, pos = rarfile.load_vint(header, pos)
                if flags & rarfile.RAR5_BLOCK_FLAG_EXTRA_DATA:
                    _, pos = rarfile.load_vint(header, pos)
                if flags & rarfile.RAR5_BLOCK_FLAG_DATA_AREA:
                    _, pos = rarfile.load_vint(header, pos)
                flags, pos = rarfile.load_vint(header, pos)
                _, modeStart = rarfile.load_vint(header, pos)
                _, modeEnd = rarfile.load_vint(header, modeStart)
                pos = modeEnd + 4 * bool(flags & rarfile.RAR5_FILE_FLAG_HAS_MTIME)
                pos += 4 * bool(flags & rarfile.RAR5_FILE_FLAG_HAS_CRC32)
                _, hostStart = rarfile.load_vint(header, pos)
                _, hostEnd = rarfile.load_vint(header, hostStart)
                body = header[bodyStart:modeStart] + vint(mode) + header[modeEnd:hostStart]
                body += vint(rarfile.RAR5_OS_WINDOWS) + header[hostEnd:]
                body = vint(len(body)) + body
                header = struct.pack('<I', zlib.crc32(body)) + body
            content[start : start + info.header_size] = header
    archive.write_bytes(content)
    assert extract_hash(real_unrar, archive, 'folder/' + MAIN) == hashlib.sha256(payload).hexdigest()

    for enabled in (False, True):
        with rar.RarMountSource(str(archive), rarStreamReuse=enabled) as source:
            path = '/folder/' + MAIN
            info = source.lookup(path)
            assert info is not None
            expectedMode = 0o440 if enabled else 0o040
            assert stat.S_IMODE(info.mode) == expectedMode
            modes = source.list_mode('/folder')
            assert isinstance(modes, dict)
            assert modes[MAIN] == info.mode
            files = source.list('/folder')
            assert isinstance(files, dict)
            assert files[MAIN].mode == info.mode
            directory = source.lookup('/folder')
            assert directory is not None
            assert stat.S_IMODE(directory.mode) == (0o550 if enabled else 0o020)
            with source.open(info) as reader:
                assert reader.read() == payload


if __name__ == '__main__':
    print(json.dumps(benchmark_ranges(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), bool(int(sys.argv[4])))))
