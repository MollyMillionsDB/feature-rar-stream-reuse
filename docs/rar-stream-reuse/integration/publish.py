#!/usr/bin/env python3
"""Complete-release hardlink publisher and explicit legacy routing manifest.

Only operate inside a trusted, single-writer publication namespace. The
completion caller attests source completeness/immutability; metadata is not CRC.
"""

import argparse
import contextlib
import ctypes
import errno
import fcntl
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from mount import mounts_at
from route import HoldError, classify

STORED = "uncompressed"
COMPRESSED = "compressed"
ROUTES = {"stored": STORED, "compressed": COMPRESSED}
RESERVED = {STORED, COMPRESSED}


def require_dir(path):
    if not path.is_absolute() or path != path.resolve(strict=True) or not path.is_dir():
        raise HoldError(f"expected a real canonical directory: {path}")
    return path


def present(path):
    return os.path.lexists(path)


def safe_name(name):
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise HoldError(f"unsafe release name: {name!r}")
    return name


def snapshot(path):
    """Fingerprint full tree without reading payload; ctime changes on link/rename."""
    result = {}

    def visit(item, relative):
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode):
            # Directory mtime changes when children are published. Retain inode
            # identity for migration, but ignore directory times.
            result[relative] = [
                "dir",
                info.st_dev,
                info.st_ino,
                stat.S_IMODE(info.st_mode),
            ]
            for child in sorted(item.iterdir()):
                visit(
                    child,
                    child.name if relative == "." else relative + "/" + child.name,
                )
        elif stat.S_ISREG(info.st_mode):
            result[relative] = [
                "file",
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                stat.S_IMODE(info.st_mode),
            ]
        else:
            raise HoldError(f"symlink or special file: {item}")

    visit(path, ".")
    return result


def file_map(tree):
    return {name: data for name, data in tree.items() if data[0] == "file"}


def layout(server, stage, allow_missing=False):
    require_dir(server)
    if not allow_missing or present(stage):
        require_dir(stage)
    if stage == server or stage in server.parents or server in stage.parents:
        raise HoldError("staging must be outside publication root")
    roots = {kind: server / subdir for kind, subdir in ROUTES.items()}
    for path in roots.values():
        if not allow_missing or present(path):
            require_dir(path)
    if any(
        p.stat().st_dev != server.stat().st_dev
        for p in (stage, *roots.values())
        if present(p)
    ):
        raise HoldError("publication and staging must share one filesystem")
    return roots


@contextlib.contextmanager
def locked(path):
    # Must be installed on a local persistent filesystem writable by the
    # completion UID, not under remote publication storage. All writers use it.
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o660)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HoldError("lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def rename_exclusive(source, target, serialized=False):
    """No-replace kernel rename when available, explicit single-writer fallback."""
    if present(target):
        raise HoldError(f"destination exists: {target}")
    libc = ctypes.CDLL(None, use_errno=True)
    call = getattr(libc, "renameat2", None)
    if call is not None:
        call.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        call.restype = ctypes.c_int
        if call(-100, os.fsencode(source), -100, os.fsencode(target), 1) == 0:
            return
        error = ctypes.get_errno()
    else:
        error = errno.ENOSYS
    if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        raise OSError(error, os.strerror(error), str(target))
    if not serialized:
        raise HoldError(
            "filesystem lacks RENAME_NOREPLACE; require reviewed single-writer fallback"
        )
    # NFS may not implement RENAME_NOREPLACE. The local lock + exclusive
    # publisher ownership is the safety boundary; not safe against other writers.
    if present(target):
        raise HoldError(f"destination exists: {target}")
    os.rename(source, target)


def source_for(directory, name, allowed):
    if not directory:
        return None
    directory = Path(directory)
    if not directory.is_absolute() or ".." in directory.parts:
        raise HoldError("invalid completion directory")
    if not any(directory == p or p in directory.parents for p in allowed):
        return None
    require_dir(directory)
    safe_name(name)
    source = directory / name
    # Symlink at the final component is refused by snapshot().
    if not present(source):
        raise HoldError(f"completed source absent: {source}")
    return source


def publish(source, roots, stage, serialized=False):
    before = snapshot(source)
    if source.stat().st_dev != stage.stat().st_dev:
        raise HoldError("source and publication are on different filesystems")
    decision = classify(source)
    if decision["route"] not in ROUTES:
        raise HoldError(decision["reason"])
    if snapshot(source) != before:
        raise HoldError("source changed during classification")
    if before["."][0] == "file":
        # Mirror original hook: a single file is wrapped in its stem directory.
        title = safe_name(source.name.rsplit(".", 1)[0] or source.name)
        wanted = {source.name: before["."]}
    else:
        title = safe_name(source.name)
        wanted = file_map(before)
    root = roots[decision["route"]]
    target = root / title
    other = (
        roots["stored" if decision["route"] == "compressed" else "compressed"] / title
    )
    if present(other):
        raise HoldError(f"release already exists in other route: {other}")
    if present(target):
        existing = snapshot(target)
        if existing["."][0] != "dir" or file_map(existing) != wanted:
            raise HoldError(f"collision or partial publication: {target}")
        return {
            "action": "unchanged",
            "route": decision["route"],
            "target": str(target),
        }

    pending = Path(tempfile.mkdtemp(prefix=".publish-", dir=stage))
    try:
        # Keep normal publication permissions and setgid inheritance. Temporary
        # directory lives outside both visible roots, so partial groups are hidden.
        pending.chmod(0o2775)
        for relative in wanted:
            original = source if before["."][0] == "file" else source / relative
            linked = pending / relative
            linked.parent.mkdir(parents=True, exist_ok=True)
            os.link(original, linked, follow_symlinks=False)
        if snapshot(source) != before or file_map(snapshot(pending)) != wanted:
            raise HoldError("source or staged hardlinks changed")
        if present(other):
            raise HoldError("other route appeared while staging")
        rename_exclusive(pending, target, serialized)
        if file_map(snapshot(target)) != wanted:
            raise HoldError("published identity verification failed; review target")
        return {
            "action": "published",
            "route": decision["route"],
            "target": str(target),
        }
    finally:
        if present(pending):
            # Only our mkdtemp tree is removed, never source or an existing target.
            shutil.rmtree(pending)


def make_plan(server, stage):
    roots = layout(server, stage, allow_missing=True)
    for root in roots.values():
        if present(root) and any(root.iterdir()):
            raise HoldError(f"publication root not empty: {root}")
    rows = []
    for item in sorted(server.iterdir()):
        if item.name in RESERVED:
            continue
        row = {"name": item.name, "route": "hold", "reason": "", "snapshot": None}
        try:
            before = snapshot(item)
            decision = classify(item)
            row.update(
                route=decision["route"], reason=decision["reason"], snapshot=before
            )
            if snapshot(item) != before:
                raise HoldError("source changed during plan")
            if any(present(root / item.name) for root in roots.values()):
                raise HoldError("existing destination or duplicate route")
        except (HoldError, OSError) as exc:
            row.update(route="hold", reason=str(exc))
        rows.append(row)
    return {"schema": 1, "server": str(server), "rows": rows}


def migrate(plan, server, stage, serialized=False, reverse=False):
    roots = layout(server, stage)
    if plan.get("schema") != 1 or plan.get("server") != str(server):
        raise HoldError("manifest root or version mismatch")
    rows = plan["rows"]
    names = [safe_name(row["name"]) for row in rows]
    if len(set(names)) != len(names) or RESERVED.intersection(names):
        raise HoldError("duplicate or reserved manifest path")
    if any(row["route"] not in ROUTES for row in rows):
        raise HoldError("manifest contains unresolved holds")
    # Preflight the entire manifest. A partially applied manifest is recoverable
    # by explicit rollback; no overwrite, no guessing, no automatic deletion.
    if not reverse and make_plan(server, stage) != plan:
        raise HoldError(
            "publication changed since plan; create and review a new manifest"
        )
    moves = []
    for row in rows:
        old = server / row["name"]
        new = roots[row["route"]] / row["name"]
        other = (
            roots["stored" if row["route"] == "compressed" else "compressed"]
            / row["name"]
        )
        if present(other) or present(old) == present(new):
            raise HoldError(f"ambiguous manifest entry: {row['name']}")
        existing = old if present(old) else new
        if snapshot(existing) != row["snapshot"]:
            raise HoldError(f"identity changed: {existing}")
        if reverse and existing == new:
            moves.append((new, old, row["snapshot"]))
        elif not reverse and existing == old:
            moves.append((old, new, row["snapshot"]))
    for source, target, expected in moves:
        if snapshot(source) != expected:
            raise HoldError(f"identity changed before rename: {source}")
        rename_exclusive(source, target, serialized)
        if snapshot(target) != expected:
            raise HoldError(f"post-rename identity changed: {target}")
        print(json.dumps({"moved": str(source), "to": str(target)}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, type=Path)
    parser.add_argument("--stage", required=True, type=Path)
    parser.add_argument("--lock", required=True, type=Path)
    parser.add_argument("--serialized-rename", action="store_true")
    parser.add_argument("--data-mount", type=Path)
    parser.add_argument("--data-type")
    parser.add_argument("--data-id")
    sub = parser.add_subparsers(dest="command", required=True)
    hook = sub.add_parser("hook")
    hook.add_argument("--allow", required=True, action="append", type=Path)
    hook.add_argument(
        "--completion-rpc", help="verify exact torrent file selection and completion"
    )
    sub.add_parser("plan")
    for command in ("migrate", "rollback"):
        sub.add_parser(command).add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "hook":
            source = source_for(
                os.environ.get("TR_TORRENT_DIR"),
                os.environ.get("TR_TORRENT_NAME"),
                args.allow,
            )
            if source is None:
                return 0
        with locked(args.lock):
            if any((args.data_mount, args.data_type, args.data_id)):
                if not all((args.data_mount, args.data_type, args.data_id)):
                    raise HoldError("all data mount identity options are required")
                entries = [
                    entry
                    for entry in mounts_at(args.data_mount)
                    if entry[0] != "autofs"
                ]
                if len(entries) != 1 or entries[0][:2] != (
                    args.data_type,
                    args.data_id,
                ):
                    raise HoldError(f"unexpected data mount: {entries}")
                root = require_dir(args.data_mount)
                paths = [args.server]
                if args.command == "hook":
                    paths.append(source)
                if any(
                    root not in path.parents or path.stat().st_dev != root.stat().st_dev
                    for path in paths
                ):
                    raise HoldError("publication/source outside expected filesystem")
            if args.command == "hook":
                roots = layout(args.server, args.stage)
                if args.completion_rpc:
                    from completion import confirm

                    before = snapshot(source)
                    confirm(source, before, args.completion_rpc)
                    if snapshot(source) != before:
                        raise HoldError("source changed during completion verification")
                print(
                    json.dumps(
                        publish(source, roots, args.stage, args.serialized_rename)
                    ),
                    flush=True,
                )
            elif args.command == "plan":
                value = make_plan(args.server, args.stage)
                print(json.dumps(value, indent=2))
                return 2 if any(row["route"] == "hold" for row in value["rows"]) else 0
            else:
                value = json.loads(args.manifest.read_text())
                migrate(
                    value,
                    args.server,
                    args.stage,
                    args.serialized_rename,
                    args.command == "rollback",
                )
        return 0
    except (HoldError, OSError, ValueError, KeyError) as error:
        print(f"publication held: {error}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
