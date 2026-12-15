"""Synthetic decoder tests: exercise the real rarfile PipeReader seek logic without UnRAR or FUSE."""

import concurrent.futures
import errno
import io
import os
import random
import shutil
import sys
import time
import zlib
from pathlib import Path

import pytest
import rarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers import find_test_file
from ratarmountcore.mountsource.compositing.automount import AutoMountLayer
from ratarmountcore.mountsource.factory import open_mount_source
from ratarmountcore.mountsource.formats import rar
from ratarmountcore.mountsource.formats.rar_stream import RarStreamPool, RarStreamReader

MIB = 1024**2


class DecoderHarness:
    """Instrument the bytes delivered by a fake process, not the bytes requested by the caller."""

    def __init__(self, data):
        self.data = data
        self.launches = 0
        self.decoded = 0
        self.active = 0
        self.peak = 0
        self.fail = None
        self.failOpen = False

    def popen(self, command):
        if self.failOpen:
            raise OSError("Decoder launch failed")
        harness = self

        class Output(io.BytesIO):
            def read(self, size=-1):
                if harness.fail:
                    raise harness.fail
                result = super().read(size)
                harness.decoded += len(result)
                return result

            def readinto(self, buffer):
                if harness.fail:
                    raise harness.fail
                count = super().readinto(buffer)
                harness.decoded += count
                return count

        class Process:
            stdout = Output(harness.data[command[0]])
            stderr = stdin = None
            returncode = None

            def wait(self):
                assert self.returncode is None, "Process waited more than once"
                self.returncode = 0
                harness.active -= 1
                return 0

        self.launches += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        return Process()


def make_info(name, payload, compression=rarfile.RAR_M1):
    info = rarfile.Rar3Info()
    info.filename = name
    info.type = rarfile.RAR_BLOCK_FILE
    info.flags = 0
    info.host_os = rarfile.RAR_OS_UNIX
    info.mode = 0o100644
    info.compress_type = compression
    info.file_size = len(payload)
    info.CRC = zlib.crc32(payload)
    info._md_class = rarfile.CRC32Context
    info._md_expect = info.CRC
    return info


@pytest.fixture
def archive(monkeypatch, tmp_path):
    def create(data, history=64, idle=30, chunk=11, encrypted=False):
        harness = DecoderHarness(data)
        monkeypatch.setattr(rarfile, 'custom_popen', harness.popen)
        pool = RarStreamPool(history, idle, chunk)
        monkeypatch.setattr(rar, 'RAR_STREAM_POOL', pool)
        path = tmp_path / 'fixture.rar'
        path.write_bytes(b'fake first volume')
        second = tmp_path / 'fixture.r00'
        second.write_bytes(b'fake second volume')
        infos = [make_info(name, payload) for name, payload in data.items()]

        class FakeArchive:
            def __init__(self, fileOrPath, mode):
                pass

            def infolist(self):
                return infos

            def needs_password(self):
                return encrypted

            def volumelist(self):
                return [str(path), str(second)]

            def open(self, info, mode="r"):
                if info.compress_type == rarfile.RAR_M0 or info.file_redir or info.is_symlink():
                    return io.BytesIO(data[info.filename])
                return rarfile.PipeReader(None, info, [info.filename])

            def close(self):
                pass

            def setpassword(self, password):
                pass

        monkeypatch.setattr(rarfile, 'RarFile', FakeArchive)
        return path, second, harness, pool, infos

    return create


def read_range(source, name, offset, count):
    # Mirrors FUSE open -> seek/read -> release for every range.
    with source.open(source.lookup('/' + name), buffering=0) as reader:
        reader.seek(offset)
        return reader.read(count)


def test_sequential_replay_baseline_and_reuse(archive):
    payload = random.Random(17).randbytes(64 * MIB)
    path, _, harness, pool, _ = archive({'member': payload}, history=64 * MIB, chunk=MIB)
    for enabled in (False, True):
        startLaunches, startDecoded = harness.launches, harness.decoded
        with rar.RarMountSource(str(path), rarStreamReuse=enabled) as source:
            for offset in range(0, len(payload), 8 * MIB):
                assert read_range(source, 'member', offset, 8 * MIB) == payload[offset : offset + 8 * MIB]
            assert len(pool._history) <= 64 * MIB
        launches = harness.launches - startLaunches
        decoded = harness.decoded - startDecoded
        print(f"reuse={enabled}: launches={launches}; decoded={decoded // MIB} MiB; delivered=64 MiB")
        assert (launches, decoded) == ((1, 64 * MIB) if enabled else (8, 288 * MIB))
        assert harness.active == 0
    assert harness.peak == 1


def test_readahead_backward_seek_and_independent_cursors(archive):
    payload = random.Random(19).randbytes(257)
    path, _, harness, pool, _ = archive({'member': payload})
    with rar.RarMountSource(str(path), rarStreamReuse=True) as source:
        info = source.lookup('/member')
        with source.open(info) as a, source.open(info) as b:
            assert isinstance(a, RarStreamReader)
            assert a.read(50) == payload[:50]
            assert b.seek(20) == 20
            assert b.read(90) == payload[20:110]  # cached prefix plus continuing decode
            assert a.tell() == 50
            assert a.read(20) == payload[50:70]  # wholly within 64-byte history
            assert harness.launches == 1
            assert a.seek(1) == 1  # outside history: replay
            assert a.read(2) == payload[1:3]
            assert harness.launches == 2
            assert b.tell() == 110
            assert b.read(50) == payload[110:160]
            assert len(pool._history) == 64
            assert b.seek(-5, os.SEEK_END) == len(payload) - 5
            assert b.read(99) == payload[-5:]
            assert b.read() == b''
            assert harness.active == 0
            assert b.seek(20, os.SEEK_END) == len(payload) + 20
            assert b.read() == b''
            with pytest.raises(ValueError, match="Negative seek"):
                b.seek(-1)
        assert a.closed
        with pytest.raises(ValueError, match="closed file"):
            a.read(1)
        assert harness.launches == 2
        # History survives logical close and decoder EOF.
        assert read_range(source, 'member', len(payload) - 10, 10) == payload[-10:]
        assert harness.launches == 2
    assert not pool._history


def test_readinto_buffered_and_random_offsets(archive):
    payload = random.Random(21).randbytes(305)
    path, _, harness, _, _ = archive({'member': payload})
    with (
        rar.RarMountSource(str(path), rarStreamReuse=True) as source,
        io.BufferedReader(source.open(source.lookup('/member')), buffer_size=17) as reader,
    ):
        generator = random.Random(123)
        for _ in range(100):
            offset = generator.randrange(len(payload) + 1)
            count = generator.randrange(50)
            reader.seek(offset)
            buf = bytearray(count)
            assert reader.readinto(buf) == len(payload[offset : offset + count])
            assert buf[: min(count, len(payload) - offset)] == payload[offset : offset + count]
        reader.seek(0)
        assert reader.read() == payload
    assert harness.active == 0
    assert harness.peak == 1


def test_multiple_members_and_sources_share_one_decoder(archive):
    data = {'a': b'a' * 200, 'b': b'b' * 200}
    path, _, harness, pool, _ = archive(data)
    with rar.RarMountSource(str(path), rarStreamReuse=True) as first:
        with rar.RarMountSource(str(path), rarStreamReuse=True) as second:
            assert read_range(first, 'a', 0, 20) == b'a' * 20
            assert read_range(second, 'a', 0, 20) == b'a' * 20
            assert read_range(second, 'b', 0, 20) == b'b' * 20
            assert read_range(first, 'a', 20, 20) == b'a' * 20
            assert harness.launches == 4
        # Closing the inactive source must not evict the other source's stream.
        assert read_range(first, 'a', 40, 20) == b'a' * 20
        assert harness.launches == 4
        assert len(pool._history) == 64
    assert harness.active == 0
    assert harness.peak == 1


def test_concurrent_logical_readers(archive):
    payload = random.Random(5).randbytes(1024)
    path, _, harness, _, _ = archive({'member': payload})
    with rar.RarMountSource(str(path), rarStreamReuse=True) as source:
        offsets = list(range(0, len(payload), 17))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            outputs = executor.map(lambda offset: read_range(source, 'member', offset, 17), offsets)
            assert b''.join(outputs) == payload
        assert harness.peak == 1
    assert harness.active == 0


@pytest.mark.parametrize('error', [OSError('decoder read failed'), KeyboardInterrupt()])
def test_failure_or_cancellation_discards_stream(archive, error):
    payload = b'abcdef' * 50
    path, _, harness, pool, _ = archive({'member': payload})
    with (
        rar.RarMountSource(str(path), rarStreamReuse=True) as source,
        source.open(source.lookup('/member')) as reader,
    ):
        assert reader.read(20) == payload[:20]
        harness.fail = error
        with pytest.raises(type(error)):
            reader.read(20)
        assert reader.tell() == 20
        assert harness.active == 0
        assert not pool._history
        harness.fail = None
        assert reader.read(20) == payload[20:40]
        assert harness.launches == 2
    assert harness.active == 0


def test_failed_launch_premature_eof_and_crc(archive):
    payload = random.Random(11).randbytes(100)
    path, _, harness, pool, _ = archive({'member': payload})
    with rar.RarMountSource(str(path), rarStreamReuse=True) as source:
        harness.failOpen = True
        with pytest.raises(OSError, match='launch failed'):
            read_range(source, 'member', 4, 10)
        assert not pool._history
        harness.failOpen = False

        harness.data['member'] = payload[:30]
        with pytest.raises(rarfile.BadRarFile, match='Failed the read enough data'):
            read_range(source, 'member', 0, 40)
        assert harness.active == 0
        assert not pool._history

        harness.data['member'] = payload[:-1] + bytes([payload[-1] ^ 1])
        # Skipped bytes also pass through read(), so the CRC error is not disabled by seek().
        with pytest.raises(rarfile.BadRarFile, match='CRC check failed'):
            read_range(source, 'member', 90, 10)
        assert harness.active == 0
        assert not pool._history
        harness.data['member'] = payload
        assert read_range(source, 'member', 90, 10) == payload[90:]


def test_short_reads_from_generic_decoder():
    data = b'abcdefghijklmnopqrstuvwxyz'
    pool = RarStreamPool(historySize=13, chunkSize=5)
    owner = object()

    class ShortDecoder(io.BytesIO):
        def read(self, size=-1):
            return super().read(min(size, 2))

    try:
        with RarStreamReader(owner, 'short', len(data), lambda: ShortDecoder(data), lambda: None, pool) as reader:
            reader.seek(8)
            assert reader.read(11) == data[8:19]
            reader.seek(9)
            assert reader.read(10) == data[9:19]
    finally:
        pool.discard(owner)


def test_idle_expiry_and_mount_close(archive):
    data = b'a' * 200
    path, _, harness, pool, _ = archive({'member': data}, idle=0.05)
    with rar.RarMountSource(str(path), rarStreamReuse=True) as source:
        reader = source.open(source.lookup('/member'))
        try:
            assert reader.read(10) == data[:10]
            # Expiry must run even with a logical reader still open and no subsequent I/O.
            deadline = time.monotonic() + 2
            while harness.active and time.monotonic() < deadline:
                time.sleep(0.01)
            assert harness.active == 0
            assert not pool._history
            assert reader.read(10) == data[10:20]
            assert harness.launches == 2
        except BaseException:
            reader.close()
            raise
    assert harness.active == 0
    with reader, pytest.raises(OSError, match='source is closed'):
        reader.read(1)


def test_volume_change_invalidates_cached_data_and_open_handles(archive):
    path, second, harness, pool, _ = archive({'member': b'a' * 200})
    with (
        rar.RarMountSource(str(path), rarStreamReuse=True) as source,
        source.open(source.lookup('/member')) as reader,
    ):
        assert reader.read(20) == b'a' * 20
        second.write_bytes(b'changed later volume')
        with pytest.raises(OSError, match="volumes changed") as exc:
            read_range(source, 'member', 0, 10)
        assert exc.value.errno == errno.ESTALE
        assert harness.active == 0
        assert not pool._history
        with pytest.raises(OSError, match="volumes changed") as exc:
            reader.read(1)
        assert exc.value.errno == errno.ESTALE


def test_default_stored_and_redirect_paths_do_not_reuse(archive):
    data = {'stored': b'stored', 'link': b'target', 'member': b'a' * 200}
    path, _, harness, _, infos = archive(data)
    infos[0].compress_type = rarfile.RAR_M0
    infos[1].file_redir = (rarfile.RAR5_XREDIR_UNIX_SYMLINK, 0, 'target')
    for enabled in (True, False):
        with rar.RarMountSource(str(path), rarStreamReuse=enabled) as source:
            for name in ('stored', 'link'):
                with source.open(source.lookup('/' + name)) as reader:
                    assert not isinstance(reader, RarStreamReader)
                    assert reader.read() == data[name]
    assert harness.launches == 0


def test_unsupported_source_and_encrypted_archive_use_original_reader(archive):
    path, _, harness, _, _ = archive({'member': b'a' * 200}, encrypted=True)
    with (
        rar.RarMountSource(str(path), rarStreamReuse=True, passwords=[b'pw']) as source,
        source.open(source.lookup('/member')) as reader,
    ):
        assert not isinstance(reader, RarStreamReader)
        assert reader.read(10) == b'a' * 10
    assert harness.active == 0

    _, _, harness, _, _ = archive({'member': b'a' * 200})
    with (
        rar.RarMountSource(io.BytesIO(b'file-like input'), rarStreamReuse=True) as source,
        source.open(source.lookup('/member')) as reader,
    ):
        assert not isinstance(reader, RarStreamReader)
        assert reader.read(10) == b'a' * 10
    assert harness.active == 0


def test_volume_removal_detected_on_existing_handle(archive):
    path, second, harness, pool, _ = archive({'member': b'a' * 200})
    with (
        rar.RarMountSource(str(path), rarStreamReuse=True) as source,
        source.open(source.lookup('/member')) as reader,
    ):
        assert reader.read(20) == b'a' * 20
        second.unlink()
        source._lastVolumeCheck = 0  # Simulate the periodic revalidation interval having elapsed.
        with pytest.raises(OSError, match="volumes changed") as exc:
            reader.read(1)
        assert exc.value.errno == errno.ESTALE
        assert harness.active == 0
        assert not pool._history


def test_idle_expiry_reaps_real_pipe_process():
    # Still synthetic data, but the original PipeReader launches and closes a real child.
    payload = b'a' * (2 * MIB)
    info = make_info('member', payload)
    pool = RarStreamPool(historySize=64, idleSeconds=0.05, chunkSize=16)
    owner = object()
    processes = []

    def opener():
        reader = rarfile.PipeReader(
            None, info, [sys.executable, '-c', f"import sys; sys.stdout.buffer.write(b'a' * {len(payload)})"]
        )
        processes.append(reader._proc)
        return reader

    try:
        with RarStreamReader(owner, 'member', len(payload), opener, lambda: None, pool) as reader:
            assert reader.read(10) == payload[:10]
            proc = processes[0]
            assert proc is not None
            # Poll the pool's expiry state rather than poll()ing the process, which would reap it ourselves.
            deadline = time.monotonic() + 3
            while proc.returncode is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert proc.returncode is not None
            assert not pool._history
    finally:
        pool.discard(owner)


def test_close_failure_prevents_opening_second_decoder():
    payload = b'abcdef'
    pool = RarStreamPool(historySize=4, chunkSize=2)
    owner = object()
    otherOwner = object()
    launches = 0
    active = 0

    class CloseFailsOnce(io.BytesIO):
        failed = False

        def close(self):
            nonlocal active
            if self.closed:
                return
            if not self.failed:
                self.failed = True
                raise OSError("Close failed")
            super().close()
            active -= 1

    def opener():
        nonlocal launches, active
        assert active == 0
        launches += 1
        active += 1
        return CloseFailsOnce(payload)

    try:
        with (
            RarStreamReader(owner, 'a', len(payload), opener, lambda: None, pool) as first,
            RarStreamReader(otherOwner, 'b', len(payload), opener, lambda: None, pool) as second,
        ):
            assert first.read(1) == b'a'
            with pytest.raises(OSError, match="Close failed"):
                second.read(1)
            assert launches == active == 1
            assert not pool._history
            assert second.read(1) == b'a'
            assert launches == 2
            assert active == 1
            pool.discard(owner)
            assert active == 1
            # The second source owns the surviving decoder; a read error or a close here
            # must not accidentally release it on behalf of the first owner.
            with pytest.raises(OSError, match="Close failed"):
                pool.discard(otherOwner)
            pool.discard(otherOwner)
            assert active == 0
    finally:
        pool.discard(owner)
        pool.discard(otherOwner)


def test_real_stored_fixture_uses_direct_reader_with_reuse_enabled():
    with rar.RarMountSource(find_test_file('folder-symlink.rar'), rarStreamReuse=True) as source:
        for path, expected in (('/foo/fighter/ufo', b'iriya\n'), ('/foo/jet', b'fighter')):
            with source.open(source.lookup(path)) as reader:
                assert not isinstance(reader, RarStreamReader)
                assert reader.read() == expected


def test_recursive_folder_forwards_opt_in_to_real_rar_source(tmp_path):
    shutil.copyfile(find_test_file('zip.rar'), tmp_path / 'archive.rar')
    # One recursion level prevents the compressed nested ZIP from being mounted/read.
    # This proves option propagation and real RAR classification, not actual decompression.
    with AutoMountLayer(open_mount_source(str(tmp_path)), recursionDepth=1, rarStreamReuse=True) as source:
        info = source.lookup('/archive.rar/natsu.zip')
        assert info is not None
        with source.open(info, buffering=0) as reader:
            assert isinstance(reader, RarStreamReader)
            assert reader.tell() == 0
