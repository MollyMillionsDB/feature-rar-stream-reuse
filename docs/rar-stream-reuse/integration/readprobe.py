#!/usr/bin/env python3
"""Read-only, repeated-open full-file integrity and throughput probe."""

import argparse
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

MIB = 1024**2
RANGE_SIZE = 8 * MIB
CHUNK = 256 * 1024


def probe(path, expected, *, progress=True):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise ValueError("expected a nonempty regular file")
    size = info.st_size
    digest = hashlib.sha256()
    start = time.monotonic()
    offset = 0
    opens = 0
    next_report = 64 * MIB
    while offset < size:
        end = min(offset + RANGE_SIZE, size)
        with path.open("rb", buffering=0) as stream:
            opens += 1
            if os.fstat(stream.fileno()).st_size != size:
                raise OSError("file size changed")
            while offset < end:
                data = os.pread(stream.fileno(), min(CHUNK, end - offset), offset)
                if not data:
                    raise OSError(f"unexpected EOF at byte {offset}")
                digest.update(data)
                offset += len(data)
        if progress and offset >= next_report:
            elapsed = time.monotonic() - start
            print(
                json.dumps({"bytes": offset, "elapsed_s": round(elapsed, 2), "MB_s": round(offset / elapsed / 1e6, 2)}),
                flush=True,
            )
            next_report = offset + 64 * MIB
    elapsed = time.monotonic() - start
    actual = digest.hexdigest()
    return {
        "bytes": offset,
        "range_opens": opens,
        "elapsed_s": round(elapsed, 3),
        "MB_s": round(offset / elapsed / 1e6, 3),
        "MiB_s": round(offset / elapsed / MIB, 3),
        "sha256": actual,
        "matches": actual == expected.lower(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("expected_sha256", help="independent reference digest, never derived from candidate")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-fA-F0-9]{64}", args.expected_sha256):
        parser.error("expected a SHA-256 hex digest")
    result = probe(args.path, args.expected_sha256)
    print(json.dumps(result, indent=2), flush=True)
    return 0 if result["matches"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
