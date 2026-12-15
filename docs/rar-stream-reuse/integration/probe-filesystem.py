#!/usr/bin/env python3
"""Check exact mounted filesystem and atomic hardlink/rename semantics.

The only writes are inside a private, newly created scratch directory.
Run under the actual completion identity; never run against archive data.
"""

import argparse
import ctypes
import errno
import json
import os
import pathlib
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", required=True, type=pathlib.Path)
    parser.add_argument("--type", required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--parent", required=True, type=pathlib.Path)
    args = parser.parse_args()
    # The approved deployment uses paths without mountinfo escapes.
    entries = []
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            left, right = line.rstrip().split(" - ", 1)
            if left.split()[4] == str(args.mount) and right.split()[0] != "autofs":
                entries.append(tuple(right.split()[:2]))
    if entries != [(args.type, args.identity)]:
        raise SystemExit(f"Unexpected data mount: {entries}")
    parent = args.parent
    if (
        parent != parent.resolve(strict=True)
        or args.mount not in parent.parents
        or parent.stat().st_dev != args.mount.stat().st_dev
    ):
        raise SystemExit("Parent is not within the verified mounted filesystem")
    with tempfile.TemporaryDirectory(prefix=".rar-stream-probe-", dir=parent) as temp:
        scratch = pathlib.Path(temp)
        original = scratch / "original"
        original.write_bytes(b"synthetic probe\n")
        source = scratch / "source"
        source.mkdir()
        os.link(original, source / "linked")
        before = original.stat()
        if (source / "linked").stat().st_ino != before.st_ino:
            raise RuntimeError("hardlink identity mismatch")
        target = scratch / "renamed"
        call = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        code = errno.ENOSYS
        no_replace = False
        if call is not None:
            call.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            call.restype = ctypes.c_int

            def renameat2(old, new):
                result = call(-100, os.fsencode(old), -100, os.fsencode(new), 1)
                return 0 if result == 0 else ctypes.get_errno()

            code = renameat2(source, target)
            if code == 0:
                no_replace = True
                conflict = scratch / "conflict"
                conflict.mkdir()
                if renameat2(target, conflict) != errno.EEXIST:
                    raise RuntimeError("no-replace collision check failed")
        if not no_replace:
            if code not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise OSError(code, os.strerror(code))
            # Only inside our exclusive probe directory. Production fallback
            # requires operator-reviewed exclusive writer/lock contract.
            os.rename(source, target)
        after = (target / "linked").stat()
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise RuntimeError("rename changed hardlink identity")
        print(
            json.dumps(
                {
                    "mount": str(args.mount),
                    "type": args.type,
                    "uid": os.getuid(),
                    "gid": os.getgid(),
                    "hardlink": "pass",
                    "rename": "pass",
                    "rename_noreplace": "supported" if no_replace else "unsupported",
                    "fallback_errno": None if no_replace else code,
                }
            ),
            flush=True,
        )
    print("Probe scratch removed.")


if __name__ == "__main__":
    main()
