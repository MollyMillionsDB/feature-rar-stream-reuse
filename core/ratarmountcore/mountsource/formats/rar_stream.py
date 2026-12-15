"""Opt-in forward decoder reuse for immutable compressed RAR members."""

import errno
import io
import logging
import operator
import os
import threading
import time
from typing import IO, Callable, Optional

logger = logging.getLogger(__name__)


class RarStreamPool:
    """One retained decoder and a fixed-size rolling history, shared across eligible sources.

    Logical handles own only their positions. Serialize decoder access and eviction, including
    idle expiry, so that one handle cannot move or close the underlying stream during another read.
    The pool must not be used across a process fork.
    """

    def __init__(self, historySize: int = 64 * 1024**2, idleSeconds: float = 30, chunkSize: int = 1024**2):
        if min(historySize, idleSeconds, chunkSize) <= 0:
            raise ValueError("Stream limits must be positive")
        self.historySize = historySize
        self.idleSeconds = idleSeconds
        self.chunkSize = min(chunkSize, historySize)
        self._lock = threading.Lock()
        self._key: Optional[tuple[object, str]] = None
        self._decoder: Optional[IO[bytes]] = None
        self._history = bytearray()
        self._position = 0
        self._timer: Optional[threading.Timer] = None
        self._deadline = 0.0

    def _close_decoder(self):
        if self._decoder is not None:
            # Keep ownership if close fails. Never launch another decoder until this one
            # has been successfully closed.
            self._decoder.close()
            self._decoder = None

    def _reset(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._history = bytearray()
        self._position = 0
        self._close_decoder()
        self._key = None

    def discard(self, owner: object):
        """Close the retained decoder only if it belongs to this source."""
        with self._lock:
            if self._key is not None and self._key[0] is owner:
                self._reset()

    def _schedule_expiry(self, delay: float):
        timer = threading.Timer(delay, self._expire)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _expire(self):
        with self._lock:
            # A cancelled timer may already have reached this lock.
            if threading.current_thread() is not self._timer:
                return
            remaining = self._deadline - time.monotonic()
            if remaining > 0:
                self._schedule_expiry(remaining)
            else:
                try:
                    self._reset()
                except Exception:
                    logger.exception("Failed to close idle RAR decoder")

    def _keep_alive(self):
        self._deadline = time.monotonic() + self.idleSeconds
        if self._timer is None:
            self._schedule_expiry(self.idleSeconds)

    def _decode(self, count: int) -> bytes:
        assert self._decoder is not None
        data = self._decoder.read(count)
        if not data or len(data) > count:
            raise OSError(errno.EIO, "Invalid or premature EOF from compressed RAR decoder")

        # Each read is at most chunkSize, which is at most the history size.
        # Write into the ring without copying or shifting the entire history.
        index = self._position % len(self._history)
        first = min(len(data), len(self._history) - index)
        view = memoryview(data)
        self._history[index : index + first] = view[:first]
        if first < len(data):
            self._history[: len(data) - first] = view[first:]
        self._position += len(data)
        return data

    def _append_history(self, result: bytearray, start: int, end: int):
        count = end - start
        index = start % len(self._history)
        first = min(count, len(self._history) - index)
        view = memoryview(self._history)
        result.extend(view[index : index + first])
        if first < count:
            result.extend(view[: count - first])

    def read_at(
        self,
        owner: object,
        member: str,
        size: int,
        opener: Callable[[], IO[bytes]],
        validate: Callable[[], None],
        offset: int,
        count: int,
    ) -> bytes:
        with self._lock:
            key = (owner, member)
            try:
                validate()
                count = min(count, size - offset)
                if count <= 0:
                    return b''

                if not self._history or self._key != key or offset < max(0, self._position - len(self._history)):
                    self._reset()
                    self._key = key
                    self._history = bytearray(min(size, self.historySize))
                    self._decoder = opener()

                # No backend seek: even skipped bytes traverse read(), preserving rarfile's
                # incremental checksum validation when the stream reaches its end.
                while self._position < offset:
                    self._decode(min(self.chunkSize, offset - self._position))

                end = offset + count
                result = bytearray()
                if offset < self._position:
                    self._append_history(result, offset, min(end, self._position))
                while self._position < end:
                    result.extend(self._decode(min(self.chunkSize, end - self._position)))

                if self._position == size:
                    self._close_decoder()

                validate()  # A long forward read may have crossed the validation interval.
                self._keep_alive()
                return bytes(result)
            except BaseException:
                # A partially consumed or failed stream cannot safely be reused. Do not mask the
                # original decoder error (or cancellation) with a cleanup error.
                if self._key is not None and self._key[0] is owner:
                    try:
                        self._reset()
                    except Exception:
                        logger.exception("Failed to close RAR decoder after read failure")
                raise


# One pool per process, not one cache/process per archive or logical handle.
RAR_STREAM_POOL = RarStreamPool()


class RarStreamReader(io.RawIOBase):
    def __init__(
        self,
        owner: object,
        member: str,
        size: int,
        opener: Callable[[], IO[bytes]],
        validate: Callable[[], None],
        pool: RarStreamPool,
    ):
        super().__init__()
        self._owner = owner
        self._member = member
        self.name = member
        self._size = size
        self._opener = opener
        self._validate = validate
        self._pool = pool
        self._offset = 0

    def readable(self):
        return not self.closed

    def seekable(self):
        return not self.closed

    def tell(self):
        if self.closed:
            raise ValueError("I/O operation on closed file")
        return self._offset

    def seek(self, offset, whence=os.SEEK_SET):
        position = operator.index(offset)
        if whence == os.SEEK_CUR:
            position += self.tell()
        elif whence == os.SEEK_END:
            position += self._size
        elif whence != os.SEEK_SET:
            raise ValueError("Invalid seek origin")
        self.tell()  # Check that the logical reader is open.
        if position < 0:
            raise ValueError("Negative seek position")
        self._offset = position
        return position

    def read(self, size=-1):
        offset = self.tell()
        size = -1 if size is None else operator.index(size)
        count = self._size - offset if size < 0 else size
        data = self._pool.read_at(self._owner, self._member, self._size, self._opener, self._validate, offset, count)
        self._offset += len(data)
        return data

    def readinto(self, buffer):
        view = memoryview(buffer).cast('B')
        if view.readonly:
            raise TypeError("readinto requires a writable buffer")
        data = self.read(len(view))
        view[: len(data)] = data
        return len(data)
