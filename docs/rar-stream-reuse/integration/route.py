#!/usr/bin/env python3
"""Read-only release classifier and bridge inventory. Never writes or extracts data.

Run with the pinned rarfile environment. An input is one already-complete release
directory (or a single ordinary file). Completion is a caller precondition, not
inferred from file sizes or RAR metadata.
"""

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

import rarfile

PART = re.compile(r"\.part([0-9]+)\.rar$", re.IGNORECASE)
OLD_VOLUME = re.compile(r"\.[r-z][0-9]{2}$", re.IGNORECASE)
NUMERIC_VOLUME = re.compile(r"\.[0-9]{3,}$")
# Match ordinary .rar and first new-style volume only, with the same supported
# numbering width as classify(). Do not attempt to mount every continuation.
RECURSIVE_EXTENSIONS = ".rar,.part[0-9]*.rar/-," + ",".join(".part" + "0" * zeros + "1.rar" for zeros in range(6))


class HoldError(Exception):
    """Manual review required; never fall back to the stored route."""


def identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise HoldError(f"not a regular file: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def walk_release(path):
    """Do not follow symlinks or accept special files."""
    mode = path.lstat().st_mode
    if stat.S_ISREG(mode):
        yield path
    elif stat.S_ISDIR(mode):
        for item in sorted(path.iterdir()):
            yield from walk_release(item)
    else:
        raise HoldError(f"symlink or special file: {path}")


def is_rar_volume(path):
    return path.suffix.lower() == ".rar" or OLD_VOLUME.search(path.name)


def first_volume(path):
    if path.suffix.lower() != ".rar":
        return False
    part = PART.search(path.name)
    return not part or (len(part[1]) <= 6 and int(part[1]) == 1)


def inspect_archive(first, files):
    max_end = {}
    terminal = set()

    def header(info):
        # Header parser may silently stop at EOF (even with errors='strict').
        # Require a terminator for each volume and ensure advertised spans fit.
        volume = Path(info.volume_file)
        if volume not in files:
            raise HoldError(f"volume outside release: {volume}")
        max_end[volume] = max(max_end.get(volume, 0), info.data_offset + info.add_size)
        if info.type == rarfile.RAR_BLOCK_ENDARC:
            terminal.add(volume)

    with rarfile.RarFile(first, errors="strict", info_callback=header) as archive:
        if archive.strerror() or archive.needs_password():
            raise HoldError(f"unreadable or encrypted archive: {first.name}")
        volumes = {Path(p) for p in archive.volumelist()}
        if not volumes or terminal != volumes or not volumes <= files.keys():
            raise HoldError(f"incomplete, unsupported or out-of-release volume set: {first.name}")
        for vol in volumes:
            if max_end.get(vol, 0) > files[vol][2] or files[vol] != identity(vol):
                raise HoldError(f"truncated or changed volume: {vol.name}")

        methods = set()
        names = set()
        for member in archive.infolist():
            # Check directories as well as payloads. Normalized names must be
            # unique so the virtual backend cannot silently shadow a member.
            name = member.filename.replace("\\", "/")
            parts = name.strip("/").split("/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name) or any(part in ("", ".", "..") for part in parts):
                raise HoldError(f"unsafe member name: {member.filename}")
            normalized = "/".join(parts)
            if normalized in names:
                raise HoldError(f"duplicate member name: {member.filename}")
            names.add(normalized)
            if member.is_symlink() or member.file_redir or member.needs_password():
                raise HoldError(f"unsupported member type or encryption: {member.filename}")
            if member.is_dir():
                continue
            if not member.is_file():
                raise HoldError(f"unsupported member type: {member.filename}")
            method = member.compress_type - rarfile.RAR_M0
            if method not in range(6):
                raise HoldError(f"unknown compression method: {member.compress_type}")
            methods.add(method)
        if not methods:
            raise HoldError(f"no regular archive members: {first.name}")
        return volumes, sorted(methods)


def classify(path):
    """Return a machine-readable decision; no content verification or extraction."""
    path = Path(os.path.abspath(path))
    report = {"path": str(path), "route": "hold", "archives": [], "reason": ""}
    try:
        # lstat rejects a symlink at the release root; trusted parents are a
        # caller precondition. Do not follow symlinks within the release.
        files = {f: identity(f) for f in walk_release(path)}
        if not files:
            raise HoldError("empty release")
        if any(f.suffix.lower() == ".part" for f in files):
            raise HoldError("partial download marker")
        if any(NUMERIC_VOLUME.search(f.name) for f in files):
            raise HoldError("numeric split archives are not supported by this classifier")
        candidates = {f for f in files if is_rar_volume(f)}
        seen = set()
        compressed = False
        for first in sorted(f for f in candidates if first_volume(f)):
            if first in seen:
                continue
            volumes, methods = inspect_archive(first, files)
            if volumes & seen:
                raise HoldError(f"overlapping volume sets: {first.name}")
            if not volumes <= candidates or any(first_volume(v) for v in volumes - {first}):
                raise HoldError(f"unsupported volume naming: {first.name}")
            seen.update(volumes)
            compressed |= any(method > 0 for method in methods)
            report["archives"].append({"first": str(first), "volumes": len(volumes), "methods": methods})
        if candidates != seen:
            raise HoldError(
                "orphaned or unsupported continuation volume(s): "
                + ", ".join(str(v.relative_to(path.parent)) for v in sorted(candidates - seen))
            )
        # Detect changes during classification including additions/removals.
        if files != {f: identity(f) for f in walk_release(path)}:
            raise HoldError("release changed during classification")
        report["route"] = "compressed" if compressed else "stored"
        report["reason"] = "at least one compressed member" if compressed else "plain or store-only"
    except (HoldError, OSError, rarfile.Error, ValueError, EOFError) as error:
        report["reason"] = str(error)
    return report


def inventory(stored, compressed, reserved):
    """Compare immediate release names, flag collisions/misrouting; do not reconcile."""
    roots = {"stored": Path(stored), "compressed": Path(compressed)}
    # Reject symlinked/equal/nested roots (source root must not be a child of
    # either publication root). Only the empty reserved sentinel may be skipped.
    for root in roots.values():
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise HoldError(f"not a real directory: {root}")
    a, b = [root.resolve() for root in roots.values()]
    if a == b or a in b.parents or b in a.parents:
        raise HoldError("publication roots must be disjoint")
    if not reserved or Path(reserved).name != reserved or reserved in (".", ".."):
        raise HoldError("reserved must be a single safe directory name")
    entries = {}
    for location, root in roots.items():
        for item in sorted(root.iterdir()):
            if location == "stored" and item.name == reserved:
                if item.is_symlink() or not item.is_dir() or any(item.iterdir()):
                    raise HoldError(f"reserved mount sentinel is not an empty directory: {item}")
                continue
            entries.setdefault(item.name, []).append((location, item))
    results = []
    for name, items in sorted(entries.items()):
        for location, item in items:
            report = classify(item)
            report.update(name=name, location=location)
            report["action"] = (
                "review-collision"
                if len(items) != 1
                else (
                    "review-hold"
                    if report["route"] == "hold"
                    else "review-move" if report["route"] != location else "keep"
                )
            )
            results.append(report)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("classify")
    one.add_argument("release", type=Path)
    one.add_argument("--route-only", action="store_true", help="print route on stdout; diagnostic JSON on stderr")
    audit = sub.add_parser("inventory")
    audit.add_argument("stored", type=Path)
    audit.add_argument("compressed", type=Path)
    audit.add_argument("--reserved", default="compressed")
    sub.add_parser("recursive-extensions")
    args = parser.parse_args()
    if args.command == "recursive-extensions":
        print(RECURSIVE_EXTENSIONS)
        return 0
    if args.command == "classify":
        result = classify(args.release)
        ok = result["route"] != "hold"
        if args.route_only:
            print(result["route"])
            print(json.dumps(result, ensure_ascii=True), file=sys.stderr)
            return 0 if ok else 2
    else:
        try:
            result = inventory(args.stored, args.compressed, args.reserved)
            ok = all(row["action"] == "keep" for row in result)
        except (HoldError, OSError) as error:
            result, ok = {"error": str(error)}, False
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
