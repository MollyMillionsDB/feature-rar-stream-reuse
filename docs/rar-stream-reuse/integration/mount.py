#!/usr/bin/env python3
"""Guard the dedicated compressed-library FUSE service; no automatic recovery."""

import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from route import RECURSIVE_EXTENSIONS

FSNAME = "rar-stream-reuse"


def unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def mounts_at(path, mountinfo="/proc/self/mountinfo"):
    """Read kernel state without traversing a potentially disconnected mount."""
    result = []
    with open(mountinfo, encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            fields, sep, after = line.rstrip("\n").partition(" - ")
            if not sep:
                continue
            left, right = fields.split(), after.split()
            if unescape(left[4]) == str(path):
                result.append((right[0], unescape(right[1]), left[5].split(",")))
    return result


def require_dir(path):
    if not path.is_absolute() or path != path.resolve(strict=True) or not path.is_dir():
        raise RuntimeError(f"expected an absolute, canonical existing directory: {path}")


def path_env(name):
    value = os.environ.get(name, "")
    path = Path(value)
    if not value or not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise RuntimeError(f"invalid or missing {name}")
    return path


def config():
    source = path_env("RAR_STREAM_SOURCE")
    mountpoint = path_env("RAR_STREAM_MOUNT")
    source_root = path_env("RAR_STREAM_SOURCE_MOUNT")
    if source_root not in source.parents or (
        source_root == mountpoint or source_root in mountpoint.parents or mountpoint in source_root.parents
    ):
        raise RuntimeError("source must be below its expected mount; output must be disjoint")
    types = os.environ.get("RAR_STREAM_SOURCE_FSTYPES", "nfs,nfs4").split(",")
    source_id = os.environ.get("RAR_STREAM_SOURCE_ID", "")
    if not source_id or not all(types):
        raise RuntimeError("explicit source identity and filesystem type required")
    return source, mountpoint, source_root, types, source_id


def check_source(source, source_root, types, source_id):
    # Accessing the source triggers a configured automount. Do not accept
    # a directory on the local root FS when the expected remote mount is absent.
    require_dir(source)
    entries = [entry for entry in mounts_at(source_root) if entry[0] != "autofs"]
    # autofs may remain as a lower mount; the top visible data mount must match.
    if len(entries) != 1 or entries[0][0] not in types or entries[0][1] != source_id:
        raise RuntimeError(f"expected source filesystem not mounted at {source_root}: {entries}")
    # Prevent an unrelated nested mount from silently supplying source data.
    root_device = source_root.stat().st_dev
    if source.stat().st_dev != root_device:
        raise RuntimeError(f"source is not on expected filesystem: {source}")


def owns_mount(mountpoint):
    entries = mounts_at(mountpoint)
    return (
        len(entries) == 1
        and (entries[0][0] == "fuse" or entries[0][0].startswith("fuse."))
        and entries[0][1] == FSNAME
        and "ro" in entries[0][2]
    )


def start(source, mountpoint, source_root, types, source_id):
    check_source(source, source_root, types, source_id)
    if mounts_at(mountpoint):
        raise RuntimeError(f"mountpoint already mounted: {mountpoint}")
    require_dir(mountpoint)
    with os.scandir(mountpoint) as entries:
        if next(entries, None) is not None:
            raise RuntimeError(f"mountpoint not empty: {mountpoint}")
    if not os.access("/dev/fuse", os.R_OK | os.W_OK):
        raise RuntimeError("/dev/fuse unavailable or inaccessible to the service identity")
    for tool in ("unrar", "fusermount3"):
        if not shutil.which(tool):
            raise RuntimeError(f"required tool missing: {tool}")
    # rarfile selects unrar first. Confirm the tested native decoder version.
    version = subprocess.run(["unrar"], capture_output=True, timeout=5, check=False).stdout
    if not re.search(rb"\bUNRAR 7\.00\b", version):
        raise RuntimeError("expected UnRAR 7.00; verify another version before changing this gate")
    repo = Path(__file__).resolve().parents[3]
    os.environ["PYTHONPATH"] = os.pathsep.join((str(repo), str(repo / "core")))
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "ratarmount",
            "--foreground",
            "--rar-stream-reuse",
            "--recursion-depth=1",
            "--lazy",
            "--no-file-versions",
            "--recursive-extensions=" + RECURSIVE_EXTENSIONS,
            "--index-file=:memory:",
            "--use-backend",
            "rarfile",
            "-o",
            "ro,allow_other,default_permissions,fsname=" + FSNAME,
            str(source),
            str(mountpoint),
        ],
    )


def wait_ready(source, mountpoint, source_root, types, source_id):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if owns_mount(mountpoint):
            check_source(source, source_root, types, source_id)
            if stat.S_ISDIR(mountpoint.stat().st_mode):
                print(f"ready: {mountpoint}", flush=True)
                return
        time.sleep(1)
    raise RuntimeError(f"expected read-only FUSE mount not ready: {mountpoint}")


def check(mountpoint):
    if not owns_mount(mountpoint) or not stat.S_ISDIR(mountpoint.stat().st_mode):
        raise RuntimeError(f"expected read-only FUSE mount not ready: {mountpoint}")


def stop(mountpoint):
    entries = mounts_at(mountpoint)
    if not entries:
        return
    if not owns_mount(mountpoint):
        raise RuntimeError(f"refusing to unmount an unexpected filesystem: {entries}")
    subprocess.run(["fusermount3", "-u", str(mountpoint)], check=True, timeout=20)
    if mounts_at(mountpoint):
        raise RuntimeError("mount still present; investigate before restart")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("start", "wait", "check", "stop"):
        print("usage: mount.py {start|wait|check|stop}", file=sys.stderr)
        return 2
    try:
        # Unmount only by mountinfo identity; no NFS source traversal on stop.
        if sys.argv[1] == "stop":
            stop(path_env("RAR_STREAM_MOUNT"))
        elif sys.argv[1] == "check":
            check(path_env("RAR_STREAM_MOUNT"))
        elif sys.argv[1] == "wait":
            wait_ready(*config())
        else:
            start(*config())
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"rar-stream-reuse: {error}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
