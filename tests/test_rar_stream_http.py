"""Loopback HTTP range delivery via actual FUSE callbacks or a real mounted file.

Kernel mount tests are opt-in and fail (not skip) if explicitly requested without working FUSE.
Use only generated fixtures and vendor tools configured as in test_RarStreamReuseReal.
"""

import contextlib
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core/tests'))

# Share the version-pinned, independently verified real archive fixtures.
from ratarmountcore.mountsource.formats import rar
from test_RarStreamReuseReal import (  # noqa: F401
    MAIN,
    MIB,
    RealDecoderMeasurements,
    file_hash,
    real_archives,
    real_tools,
    setup_unrar,
)

CHUNK = 256 * 1024
RANGE_SIZE = 8 * MIB
PATH = '/' + MAIN


class CallbackAccess:
    """Serialize FUSE callbacks as ratarmount's nothreads=True mount does."""

    def __init__(self, mount):
        self.mount = mount
        self.lock = threading.Lock()
        self.peakHistory = 0

    @contextlib.contextmanager
    def open(self):
        with self.lock:
            handle = self.mount.open(PATH, os.O_RDONLY)
        try:

            def read(offset, size):
                with self.lock:
                    data = self.mount.read(PATH, size, offset, handle)
                    self.peakHistory = max(self.peakHistory, len(rar.RAR_STREAM_POOL._history))
                    return data

            yield read
        finally:
            with self.lock:
                self.mount.release(PATH, handle)


class FileAccess:
    def __init__(self, path):
        self.path = path

    @contextlib.contextmanager
    def open(self):
        with self.path.open('rb', buffering=0) as stream:
            yield lambda offset, size: os.pread(stream.fileno(), size, offset)


@contextlib.contextmanager
def serve(access, size):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            match = re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers.get('Range', ''))
            if self.path != PATH:
                self.send_error(404)
                return
            if not match:
                self.send_error(416)
                return
            start, end = map(int, match.groups())
            if start > end or start >= size:
                self.send_error(416)
                return
            end = min(end, size - 1)
            try:
                with access.open() as read:
                    self.send_response(206)
                    self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                    self.send_header('Content-Length', str(end - start + 1))
                    self.end_headers()
                    while start <= end:
                        data = read(start, min(CHUNK, end - start + 1))
                        if not data:
                            raise OSError('Unexpected EOF')
                        self.wfile.write(data)
                        start += len(data)
            except (BrokenPipeError, ConnectionResetError):
                # The context manager must release the handle even if a client disconnects.
                pass

    # Loopback only; do not expose archive bytes to an external network.
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.daemon_threads = False
        worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        worker.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()


def get_range(port, start, count, size):
    end = min(start + count, size) - 1
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=120)
    try:
        connection.request('GET', PATH, headers={'Range': f'bytes={start}-{end}'})
        response = connection.getresponse()
        assert response.status == 206
        assert response.getheader('Content-Range') == f'bytes {start}-{end}/{size}'
        assert int(response.getheader('Content-Length')) == end - start + 1
        data = response.read()
        assert len(data) == end - start + 1
        return data
    finally:
        connection.close()


def run_transfers(port, reference, concurrent):
    """Two independent hashes in lockstep for overlapping concurrent clients."""
    size = reference.stat().st_size
    streams = 2 if concurrent else 1
    digests = [hashlib.sha256() for _ in range(streams)]
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=streams) as pool:
        for offset in range(0, size, RANGE_SIZE):
            futures = [pool.submit(get_range, port, offset, RANGE_SIZE, size) for _ in range(streams)]
            for digest, future in zip(digests, futures):
                digest.update(future.result())
    elapsed = time.monotonic() - start
    hashes = [digest.hexdigest() for digest in digests]
    assert hashes == [file_hash(reference)] * streams
    return {
        'delivered_bytes': size * streams,
        'seconds': round(elapsed, 3),
        'mib_per_second': round(size * streams / MIB / elapsed, 2),
        'sha256': hashes,
    }


def verify_probes(port, reference):
    size = reference.stat().st_size
    # Out-of-window backward seek, nearby backward seek, far forward seek, overlapping range, final byte.
    offsets = [(size - MIB, 4096), (0, 4096), (12 * MIB, MIB), (11 * MIB, MIB), (size - 1, 1)]
    with reference.open('rb') as expected:
        for offset, count in offsets:
            expected.seek(offset)
            assert get_range(port, offset, count, size) == expected.read(count)


@contextlib.contextmanager
def background_probe(enabled):
    """Periodic hash workload; measure its deadline lateness, not game-server TPS."""
    samples = []
    stop = threading.Event()
    ready = threading.Event()

    def work():
        data = b'x' * MIB
        deadline = time.monotonic()
        ready.set()
        while not stop.is_set():
            hashlib.sha256(data).digest()
            samples.append(max(0, time.monotonic() - deadline))
            deadline += 0.02
            stop.wait(max(0, deadline - time.monotonic()))

    thread: Optional[threading.Thread] = None
    if enabled:
        thread = threading.Thread(target=work)
        thread.start()
        assert ready.wait(5)
    try:
        yield samples
    finally:
        stop.set()
        if thread:
            thread.join(timeout=5)
            assert not thread.is_alive()


def benchmark(decoder, archive, reference, mode, concurrent):
    import resource

    from ratarmount.FuseMount import FuseMount

    setup_unrar(decoder)
    measurements = RealDecoderMeasurements()
    with TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            stack.enter_context(measurements.instrument())
            access = (
                FileAccess(reference)
                if mode == 'plain'
                else CallbackAccess(stack.enter_context(FuseMount(str(archive), tmp, rarStreamReuse=mode == 'reuse')))
            )
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            selfBefore = resource.getrusage(resource.RUSAGE_SELF)
            with serve(access, reference.stat().st_size) as port, background_probe(concurrent) as samples:
                result = run_transfers(port, reference, concurrent)
            # Context exit joins request handlers and releases all handles before sampling.
            result['launches'] = len(measurements.processes)
            result['pipe_bytes'] = measurements.bytes
            result['background_samples'] = len(samples)
            result['background_p95_ms'] = (
                round(sorted(samples)[int(0.95 * (len(samples) - 1))] * 1000, 2) if samples else None
            )
            if isinstance(access, CallbackAccess):
                assert len(access.mount.openedFiles) == 0
                result['history_peak_bytes'] = access.peakHistory
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            selfAfter = resource.getrusage(resource.RUSAGE_SELF)
            result['child_cpu_seconds'] = round(after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime, 3)
            result['python_cpu_seconds'] = round(
                selfAfter.ru_utime + selfAfter.ru_stime - selfBefore.ru_utime - selfBefore.ru_stime, 3
            )
            # Linux VmHWM describes this exec'd process. getrusage.ru_maxrss can include
            # the pytest parent's inherited pre-exec high-water mark.
            result['python_peak_rss_kib'] = int(
                next(
                    line.split()[1]
                    for line in Path('/proc/self/status').read_text().splitlines()
                    if line.startswith('VmHWM:')
                )
            )
            with serve(access, reference.stat().st_size) as port:
                verify_probes(port, reference)
            if isinstance(access, CallbackAccess):
                assert len(access.mount.openedFiles) == 0
        measurements.assert_reaped()
        assert not rar.RAR_STREAM_POOL._history
    return result


@pytest.mark.parametrize('case', ['rar4-solid-old-m1', 'rar5-solid-m5'])
@pytest.mark.parametrize('concurrent', [False, True])
def test_http_callback_transfer(real_archives, real_tools, case, concurrent):  # noqa: F811
    archive, reference, _ = real_archives[case]
    _, decoder = real_tools
    results = {}
    for mode in ('plain', 'default', 'reuse'):
        raw = subprocess.check_output(
            [sys.executable, __file__, str(decoder), str(archive), str(reference), mode, str(int(concurrent))],
            text=True,
            timeout=180,
        )
        results[mode] = json.loads(raw.splitlines()[-1])
        print(f'{case} concurrent={concurrent} {mode}: {json.dumps(results[mode], sort_keys=True)}', flush=True)
    assert results['default']['sha256'] == results['reuse']['sha256'] == results['plain']['sha256']
    assert results['reuse']['launches'] == 1
    assert results['reuse']['pipe_bytes'] == reference.stat().st_size
    assert results['reuse']['pipe_bytes'] < results['default']['pipe_bytes']
    assert results['reuse']['history_peak_bytes'] <= 64 * MIB


def test_http_disconnect_releases_handle(real_archives, real_tools, tmp_path):  # noqa: F811
    from ratarmount.FuseMount import FuseMount

    archive, reference, _ = real_archives['rar4-solid-old-m1']
    _, decoder = real_tools
    setup_unrar(decoder)
    measurements = RealDecoderMeasurements()
    with measurements.instrument(), FuseMount(str(archive), str(tmp_path / 'mount'), rarStreamReuse=True) as mount:
        access = CallbackAccess(mount)
        with serve(access, reference.stat().st_size) as port:
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
            try:
                connection.request('GET', PATH, headers={'Range': f'bytes=0-{reference.stat().st_size - 1}'})
                with connection.getresponse() as response:
                    assert response.status == 206
                    assert len(response.read(CHUNK)) == CHUNK
            finally:
                connection.close()
        assert not mount.openedFiles
        with serve(access, reference.stat().st_size) as port, reference.open('rb') as expected:
            assert get_range(port, 0, MIB, reference.stat().st_size) == expected.read(MIB)
        assert not mount.openedFiles
    measurements.assert_reaped()
    assert not rar.RAR_STREAM_POOL._history


def is_kernel_mount(mountpoint):
    # Avoid stat() on an initializing or disconnected FUSE mount. This mountpoint is
    # a test-owned directory; decode Linux mountinfo path escapes.
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        path = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), line.split()[4])
        if path == str(mountpoint):
            return True
    return False


@contextlib.contextmanager
def mounted_file(decoder, archive, mountpoint, reuse):
    """Mount using the real CLI and unmount before waiting for its foreground process."""
    mountpoint.mkdir()
    mountpoint = mountpoint.resolve()
    command = [sys.executable, __file__, '--mount-worker', str(decoder), str(archive), str(mountpoint), str(int(reuse))]
    with (mountpoint.parent / 'mount.log').open('w+') as log:
        proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        mounted = False
        try:
            deadline = time.monotonic() + 120
            while not is_kernel_mount(mountpoint):
                assert proc.poll() is None, 'Mount process exited'
                assert time.monotonic() < deadline, 'Mount timed out'
                time.sleep(0.1)
            mounted = True
            yield mountpoint / MAIN
        finally:
            try:
                if mounted:
                    subprocess.run(['fusermount3', '-u', str(mountpoint)], check=True, timeout=30)
                    assert proc.wait(timeout=30) == 0
            finally:
                # A late mount after a startup timeout or a disconnected FUSE process
                # must not leave the test-owned mountpoint behind.
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
                if is_kernel_mount(mountpoint):
                    subprocess.run(['fusermount3', '-u', '-z', str(mountpoint)], check=True, timeout=20)
                log.seek(0)
                print(log.read(), flush=True)
                assert not is_kernel_mount(mountpoint)


@pytest.mark.parametrize('case', ['rar4-solid-old-m1', 'rar5-solid-m5'])
@pytest.mark.parametrize('reuse', [False, True])
def test_kernel_fuse_http(real_archives, real_tools, tmp_path, case, reuse):  # noqa: F811
    if os.environ.get('RAR_STREAM_TEST_FUSE') != '1':
        pytest.skip('explicit RAR_STREAM_TEST_FUSE=1 required for real kernel mount')
    assert Path('/dev/fuse').exists(), 'Requested FUSE test but /dev/fuse is unavailable'
    archive, reference, _ = real_archives[case]
    _, decoder = real_tools
    with mounted_file(decoder, archive, tmp_path / 'mount', reuse) as path:
        assert path.stat().st_size == reference.stat().st_size
        with serve(FileAccess(path), reference.stat().st_size) as port:
            result = run_transfers(port, reference, concurrent=True)
            print(f'kernel FUSE {case} reuse={reuse}: {json.dumps(result, sort_keys=True)}', flush=True)
            verify_probes(port, reference)


if __name__ == '__main__':
    if sys.argv[1] == '--mount-worker':
        from ratarmount.cli import cli

        _, _, decoderPath, archivePath, mountPath, reuseFlag = sys.argv
        setup_unrar(decoderPath)
        sys.exit(cli(['--foreground', *(['--rar-stream-reuse'] if int(reuseFlag) else []), archivePath, mountPath]))
    _, decoderPath, archivePath, referencePath, mode, concurrentFlag = sys.argv
    print(json.dumps(benchmark(decoderPath, Path(archivePath), Path(referencePath), mode, bool(int(concurrentFlag)))))
