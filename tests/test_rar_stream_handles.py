"""Call the real FUSE handle callbacks without requiring a kernel mount."""

import errno
import io
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))

pytest.importorskip('mfusepy', exc_type=ImportError)
from ratarmount.FuseMount import FuseMount


def test_released_handles_do_not_accumulate(tmp_path):
    with FuseMount(str(tmp_path), str(tmp_path / 'mount')) as mount:
        for _ in range(1000):
            stream = io.BytesIO(b'payload')
            handle = mount._add_new_handle(stream, os.O_RDONLY)
            assert mount.release('/payload', handle) == 0
            assert stream.closed
            assert not mount.openedFiles
        with pytest.raises(OSError, match=os.strerror(errno.ESTALE)) as exc:
            mount.release('/payload', handle)
        assert exc.value.errno == errno.ESTALE


def test_release_closes_os_descriptor(tmp_path):
    with FuseMount(str(tmp_path), str(tmp_path / 'mount')) as mount:
        path = tmp_path / 'data'
        path.write_bytes(b'payload')
        descriptor = os.open(path, os.O_RDONLY)
        handle = mount._add_new_handle(descriptor, os.O_RDONLY)
        assert mount.release('/data', handle) == 0
        assert not mount.openedFiles
        with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as exc:
            os.fstat(descriptor)
        assert exc.value.errno == errno.EBADF
