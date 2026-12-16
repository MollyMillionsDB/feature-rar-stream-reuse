#!/usr/bin/env python3
"""Review, independently test and reconcile legacy release groups.

No source removal or extraction. Run in one stable container mount namespace
with the same UID/GID and local publisher lock as the completion hook.
"""

import argparse
import json
import re
import zlib
import subprocess
import sys
from pathlib import Path

import rarfile

from mount import check_source
from publish import (
    ROUTES,
    RESERVED,
    file_map,
    layout,
    locked,
    present,
    publish,
    rename_exclusive,
    require_dir,
    safe_name,
    snapshot,
)
from route import HoldError, classify

SIDECARS = {".nfo", ".sfv", ".txt", ".diz", ".jpg", ".jpeg", ".png", ".bmp"}


def normalize_exclusions(excluded):
    if not isinstance(excluded, (list, tuple)) or not all(
        isinstance(name, str) for name in excluded
    ):
        raise HoldError("exclusions must be exact release names")
    names = [safe_name(name) for name in excluded]
    if len(set(names)) != len(names) or RESERVED.intersection(names):
        raise HoldError("duplicate or reserved exclusion")
    return sorted(names)


def validate_inputs(server, stage, sources, excluded):
    for name in excluded:
        # Keep the whole named legacy directory in place; do not inspect or
        # fingerprint its contents. It is not part of either published view.
        require_dir(server / name)
    roots = layout(server, stage, allow_missing=True)
    for root in roots.values():
        if present(root) and any(root.iterdir()):
            raise HoldError(f"publication root not empty: {root}")
    for source_root in sources:
        require_dir(source_root)
        if source_root.stat().st_dev != server.stat().st_dev:
            raise HoldError(
                f"source root is not on publication filesystem: {source_root}"
            )
        if (
            server == source_root
            or server in source_root.parents
            or source_root in server.parents
        ):
            raise HoldError("completion root and publication must be disjoint")
    return roots


def plan(server, stage, sources, excluded=()):
    excluded = normalize_exclusions(excluded)
    validate_inputs(server, stage, sources, excluded)
    rows = []
    for item in sorted(server.iterdir()):
        if item.name in RESERVED or item.name in excluded:
            continue
        old = snapshot(item)
        row = {"name": safe_name(item.name), "old": old, "kind": "existing"}
        if old["."][0] != "dir":
            raise HoldError(f"expected a legacy release directory: {item}")
        if not file_map(old):
            matches = [
                root / item.name for root in sources if present(root / item.name)
            ]
            row.update(kind="recover", source=None, source_snapshot=None)
            if len(matches) != 1:
                row.update(route="hold", reason="missing or ambiguous recovery source")
                rows.append(row)
                continue
            candidate = require_dir(matches[0])
            before = snapshot(candidate)
            row.update(source=str(candidate), source_snapshot=before)
        else:
            candidate, before = item, old
        result = classify(candidate)
        if any(Path(name).suffix.lower() == ".part" for name in file_map(before)):
            result.update(route="hold", reason="partial download marker")
        if snapshot(candidate) != before:
            raise HoldError(f"source changed while planning: {candidate}")
        row.update(
            route=result["route"], reason=result["reason"], archives=result["archives"]
        )
        rows.append(row)
    return {
        "schema": 1,
        "server": str(server),
        "sources": [str(p) for p in sources],
        "rows": rows,
        "excluded": excluded,
        "verified": False,
    }


def unchanged(value, server, stage, sources):
    """Revalidate the exact verified inputs without reopening archive headers.

    Classification is already recorded in the trusted, hash-bound manifest.
    The same complete tree identity (device, inode, size, mode, mtime) must
    remain unchanged, including the exclusive recovery-source choice.
    """
    check_manifest(dict(value, verified=True), server, sources)
    excluded = normalize_exclusions(value.get("excluded", []))
    validate_inputs(server, stage, sources, excluded)
    names = {row["name"] for row in value["rows"]}
    actual = {
        p.name
        for p in server.iterdir()
        if p.name not in RESERVED and p.name not in excluded
    }
    if names != actual:
        raise HoldError("manifest or input identity changed; review a fresh plan")
    for number, row in enumerate(value["rows"], 1):
        name = row["name"]
        print(
            f"[{number}/{len(value['rows'])}] Checking identity: {name}",
            file=sys.stderr,
            flush=True,
        )
        if snapshot(server / name) != row["old"]:
            raise HoldError(f"legacy identity changed: {name}; review a fresh plan")
        if row["kind"] == "recover":
            matches = [root / name for root in sources if present(root / name)]
            if matches != [Path(row["source"])]:
                raise HoldError(
                    f"recovery source identity changed: {name}; review a fresh plan"
                )
            if snapshot(require_dir(matches[0])) != row["source_snapshot"]:
                raise HoldError(
                    f"recovery input identity changed: {name}; review a fresh plan"
                )


def verify_plain_payloads(source, names, covered):
    """Check non-RAR payloads against a supplied SFV, never file size alone."""
    raw = {
        name for name in names - covered if Path(name).suffix.lower() not in SIDECARS
    }
    if not covered and not raw:
        raise HoldError(f"no payload integrity proof: {source}")
    if not raw:
        return
    checksums = {}
    for sfv in sorted(name for name in names if Path(name).suffix.lower() == ".sfv"):
        with (source / sfv).open("rb") as stream:
            content = stream.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise HoldError(f"oversized SFV: {sfv}")
        for line in content.decode("utf-8-sig", errors="replace").splitlines():
            if not line.strip() or line.lstrip().startswith(";"):
                continue
            match = re.fullmatch(r"(.+?)\s+([0-9a-fA-F]{8})\s*", line)
            if not match:
                raise HoldError(f"unrecognized SFV record: {sfv}")
            name = Path(match[1].strip().strip('"').replace("\\", "/"))
            if name.is_absolute() or ".." in name.parts:
                raise HoldError(f"unsafe SFV file reference: {sfv}")
            relative = str(Path(sfv).parent / name)
            expected = int(match[2], 16)
            if relative in checksums and checksums[relative] != expected:
                raise HoldError(f"conflicting SFV checksums: {relative}")
            checksums[relative] = expected
    if not raw <= checksums.keys():
        raise HoldError(f"no independent integrity proof for all payloads: {source}")
    for name in sorted(raw):
        print(f"Testing SFV: {source / name}", file=sys.stderr, flush=True)
        crc = 0
        with (source / name).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                crc = zlib.crc32(chunk, crc)
        if crc != checksums[name]:
            raise HoldError(f"SFV checksum mismatch: {source / name}")


def verify(value, server, stage, sources):
    unchanged(value, server, stage, sources)
    for row in value["rows"]:
        if row["kind"] != "recover":
            continue
        source = Path(row["source"])
        covered = set()
        for archive in row["archives"]:
            first = Path(archive["first"])
            with rarfile.RarFile(first, errors="strict") as reader:
                covered.update(
                    str(Path(v).relative_to(source)) for v in reader.volumelist()
                )
        verify_plain_payloads(source, set(file_map(row["source_snapshot"])), covered)
        for archive in row["archives"]:
            print(f"Testing archive: {archive['first']}", file=sys.stderr, flush=True)
            result = subprocess.run(
                ["unrar", "t", "-idq", "-p-", archive["first"]],
                stdin=subprocess.DEVNULL,
                timeout=3600,
                check=False,
                stdout=sys.stderr,
                stderr=sys.stderr,
            )
            if result.returncode:
                raise HoldError(f"archive integrity test failed: {archive['first']}")
        if snapshot(source) != row["source_snapshot"]:
            raise HoldError(f"source changed during integrity test: {source}")
    unchanged(value, server, stage, sources)
    return dict(value, verified=True)


def check_manifest(value, server, sources):
    if (value.get("schema"), value.get("server"), value.get("sources")) != (
        1,
        str(server),
        [str(p) for p in sources],
    ) or not value.get("verified"):
        raise HoldError("expected verified manifest for this exact configuration")
    names = [safe_name(row["name"]) for row in value["rows"]]
    excluded = normalize_exclusions(value.get("excluded", []))
    if (
        len(set(names)) != len(names)
        or RESERVED.intersection(names)
        or set(excluded).intersection(names)
    ):
        raise HoldError("duplicate or reserved release")
    for row in value["rows"]:
        if row["route"] not in ROUTES or row["kind"] not in ("existing", "recover"):
            raise HoldError("unresolved or invalid manifest row")
        if row["kind"] == "recover":
            if Path(row["source"]) not in [p / row["name"] for p in sources]:
                raise HoldError("recovery source outside reviewed roots")
            if file_map(row["old"]) or not file_map(row["source_snapshot"]):
                raise HoldError("not a recoverable empty placeholder")


def apply(value, server, stage, sources, serialized):
    check_manifest(value, server, sources)
    roots = layout(server, stage)
    unchanged(value, server, stage, sources)
    for number, row in enumerate(value["rows"], 1):
        print(
            f"[{number}/{len(value['rows'])}] Publishing: {row['name']}",
            file=sys.stderr,
            flush=True,
        )
        old = server / row["name"]
        new = roots[row["route"]] / row["name"]
        if row["kind"] == "existing":
            if snapshot(old) != row["old"]:
                raise HoldError(f"legacy identity changed: {old}")
            rename_exclusive(old, new, serialized)
            if snapshot(new) != row["old"]:
                raise HoldError(f"post-rename identity changed: {new}")
        else:
            source = Path(row["source"])
            if (
                snapshot(source) != row["source_snapshot"]
                or snapshot(old) != row["old"]
            ):
                raise HoldError(f"recovery input changed: {source}")
            decision = publish(source, roots, stage, serialized)
            if decision["action"] != "published" or decision["route"] != row["route"]:
                raise HoldError(f"unexpected recovery publication: {decision}")
            if file_map(snapshot(new)) != file_map(row["source_snapshot"]):
                raise HoldError(f"recovery output identity changed: {new}")
        print(json.dumps({"action": row["kind"], "target": str(new)}), flush=True)


def rollback(value, server, stage, sources, serialized):
    check_manifest(value, server, sources)
    roots = layout(server, stage)
    planned = {(row["route"], row["name"]) for row in value["rows"]}
    actual = {(route, p.name) for route, root in roots.items() for p in root.iterdir()}
    if actual - planned:
        raise HoldError(
            "new/unreviewed publication exists; automatic rollback prohibited"
        )
    moves = []
    recovery = stage / "rollback-recovered"
    if present(recovery):
        require_dir(recovery)
    for row in value["rows"]:
        old, new = server / row["name"], roots[row["route"]] / row["name"]
        if row["kind"] == "existing":
            if present(old) == present(new):
                raise HoldError(f"ambiguous legacy location: {row['name']}")
            location = old if present(old) else new
            if snapshot(location) != row["old"]:
                raise HoldError(f"legacy identity changed: {location}")
            if location == new:
                moves.append((new, old, row["old"]))
        else:
            if snapshot(old) != row["old"]:
                raise HoldError(f"original placeholder changed: {old}")
            if not present(new):
                continue
            source = Path(row["source"])
            if snapshot(source) != row["source_snapshot"]:
                raise HoldError(f"recovery source changed: {source}")
            found = snapshot(new)
            if found["."][0] != "dir" or file_map(found) != file_map(
                row["source_snapshot"]
            ):
                raise HoldError(f"unexpected recovery output: {new}")
            target = recovery / row["name"]
            if present(target):
                raise HoldError(f"rollback destination exists: {target}")
            moves.append((new, target, found))
    if any(recovery in target.parents for _, target, _ in moves):
        recovery.mkdir(exist_ok=True)
    for source, target, expected in moves:
        if snapshot(source) != expected:
            raise HoldError(f"identity changed during rollback: {source}")
        rename_exclusive(source, target, serialized)
        if snapshot(target) != expected:
            raise HoldError(f"identity changed after rollback: {target}")
        print(json.dumps({"rolled_back": str(source), "to": str(target)}), flush=True)


def finalize(value, server, stage, sources):
    check_manifest(value, server, sources)
    roots = layout(server, stage)
    placeholders = []
    for row in value["rows"]:
        old, new = server / row["name"], roots[row["route"]] / row["name"]
        if row["kind"] == "existing":
            if present(old) or snapshot(new) != row["old"]:
                raise HoldError(f"legacy migration not verified: {row['name']}")
        else:
            if snapshot(Path(row["source"])) != row["source_snapshot"]:
                raise HoldError("recovery source changed")
            if file_map(snapshot(new)) != file_map(row["source_snapshot"]):
                raise HoldError(f"recovery output changed: {new}")
            if present(old):
                if snapshot(old) != row["old"]:
                    raise HoldError(f"unexpected placeholder contents: {old}")
                placeholders.append((old, row["old"]))
    # Only verified empty directories, bottom-up; never unlink source files.
    for old, expected in placeholders:
        if snapshot(old) != expected:
            raise HoldError(f"placeholder changed: {old}")
        for name in sorted(expected, key=lambda p: (p.count("/"), p), reverse=True):
            if name != ".":
                (old / name).rmdir()
        old.rmdir()
        print(f"Removed empty placeholder: {old}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, type=Path)
    parser.add_argument("--stage", required=True, type=Path)
    parser.add_argument("--source", required=True, action="append", type=Path)
    parser.add_argument("--exclude-legacy", action="append", default=[])
    parser.add_argument("--lock", required=True, type=Path)
    parser.add_argument("--data-mount", required=True, type=Path)
    parser.add_argument("--data-type", required=True)
    parser.add_argument("--data-id", required=True)
    parser.add_argument("--serialized-rename", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan")
    for name in ("verify", "check", "apply", "rollback", "finalize"):
        sub.add_parser(name).add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        # Keep the read-only plan and long verification outside the writer
        # lock. Snapshot revalidation at apply protects against changed inputs.
        for path in [args.server, *args.source]:
            check_source(path, args.data_mount, [args.data_type], args.data_id)
        if args.command == "plan":
            value = plan(args.server, args.stage, args.source, args.exclude_legacy)
            print(json.dumps(value, indent=2))
            return 2 if any(r["route"] == "hold" for r in value["rows"]) else 0
        value = json.loads(args.manifest.read_text())
        if value.get("excluded", []) != normalize_exclusions(args.exclude_legacy):
            raise HoldError("manifest exclusions differ from configured exclusions")
        if args.command == "verify":
            print(
                json.dumps(
                    verify(value, args.server, args.stage, args.source), indent=2
                )
            )
        elif args.command == "check":
            check_manifest(value, args.server, args.source)
            unchanged(value, args.server, args.stage, args.source)
            print("Verified manifest unchanged", flush=True)
        else:
            with locked(args.lock):
                if args.command == "finalize":
                    finalize(value, args.server, args.stage, args.source)
                else:
                    action = apply if args.command == "apply" else rollback
                    action(
                        value,
                        args.server,
                        args.stage,
                        args.source,
                        args.serialized_rename,
                    )
        return 0
    except (
        HoldError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        print(f"reconciliation held: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
