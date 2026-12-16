#!/usr/bin/env python3
"""Explicit repairs of reviewed plain-file publications; no source removal."""
import argparse
import importlib.util
import os
import stat
import sys
from pathlib import Path

PAYLOADS = {".xci", ".nsp", ".xcz", ".nsz"}

def require(condition, message):
    if not condition:
        raise ValueError(message)

def load_audit():
    spec = importlib.util.spec_from_file_location("library_audit", Path(__file__).with_name("audit-library.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

def key(info):
    return info.dev, info.ino, info.size

def current(path, expected):
    s = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISREG(s.st_mode)
            and (s.st_dev, s.st_ino, s.st_size) == key(expected), f"identity changed: {path}")
    return s

def safe_name(name):
    require(name not in ("", ".", "..", "compressed", "uncompressed") and "/" not in name, "unsafe group name")
    return name

def plan(audit, sources, pubs, records, root, legacy, recover, keep, drop):
    server = root / "server"
    routes = (server / "uncompressed", server / "compressed")
    groups = [server / safe_name(n) for n in legacy]
    def visible(info, excluded=None):
        return [p for p, s in pubs.items() if key(s) == key(info)
                and any(r in p.parents for r in routes)
                and (excluded is None or excluded not in p.parents)]
    def selected(path, info):
        state, _ = audit.file_record(path, info, records)
        return state == "selected_complete"
    require(len(set(recover)) == len(recover) and len({p.stem for p in recover}) == len(recover),
            "duplicate recovery targets")
    for p in recover:
        require(p in sources and p.suffix.lower() in PAYLOADS and selected(p, sources[p]),
                f"not uniquely selected, complete and present: {p}")
        require(any(root / "games" / g.name in p.parents or root / "updates" / g.name in p.parents
                    for g in groups), f"recovery not in reviewed collections: {p}")
        target = routes[0] / p.stem / p.name
        links = visible(sources[p])
        require(not links or links == [target], f"already visible differently: {p}")
        require(not any((routes[1] / p.stem) == q or (routes[1] / p.stem) in q.parents for q in pubs),
                f"other route conflict: {p}")
    # No selected complete payload in these groups may be silently left unpublished.
    for p, info in sources.items():
        if p.suffix.lower() in PAYLOADS and selected(p, info) and any(
                root / category / g.name in p.parents for category in ("games", "updates") for g in groups):
            require(visible(info) or p in recover, f"additional missing selected payload: {p}")
    remove = []
    for group in groups:
        for p, info in pubs.items():
            if group not in p.parents:
                continue
            relative = p.relative_to(group)
            matches = [root / category / group.name / relative for category in ("games", "updates")]
            matches = [q for q in matches if q in sources and key(sources[q]) == key(info)]
            require(len(matches) == 1, f"no unique original collection alias: {p}")
            remove.append((p, matches[0], info))
    keep = routes[0] / safe_name(keep)
    drop = routes[0] / safe_name(drop)
    require(keep != drop, "duplicate keep/drop must differ")
    kept = [(p, s) for p, s in pubs.items() if keep in p.parents]
    dropped = [(p, s) for p, s in pubs.items() if drop in p.parents]
    require(len(kept) == 1 and kept[0][0].suffix.lower() in PAYLOADS,
            "kept duplicate must contain precisely one payload")
    require(len(dropped) <= 1, "duplicate drop contains additional data")
    if dropped:
        p, info = dropped[0]
        require(p.suffix.lower() in PAYLOADS and key(info) == key(kept[0][1]),
                "duplicate not same inode")
        require(any(key(s) == key(info) for s in sources.values()), "duplicate has no original source alias")
        remove.append((p, kept[0][0], info))
    return remove, [*groups, drop]

def prune_empty(group):
    if not group.exists():
        return
    require(group.resolve(strict=True) == group and group.is_dir(), f"unsafe directory: {group}")
    for directory, dirs, files in os.walk(group, topdown=False, followlinks=False):
        require(not files, f"unexpected remaining files: {directory}")
        Path(directory).rmdir()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--data-mount", type=Path, required=True)
    parser.add_argument("--data-type", required=True)
    parser.add_argument("--data-id", required=True)
    parser.add_argument("--publisher-dir", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--rpc", default="http://127.0.0.1:9091/transmission/rpc")
    parser.add_argument("--legacy", action="append", required=True)
    parser.add_argument("--recover", type=Path, action="append", required=True)
    parser.add_argument("--keep-duplicate", required=True)
    parser.add_argument("--drop-duplicate", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    require(os.geteuid() > 0, "run as completion publisher, not root")
    audit = load_audit()
    sys.path[:0] = [str(args.publisher_dir), str(args.publisher_dir / "rarfile-4.5-py3-none-any.whl")]
    from publish import locked, layout, publish, snapshot
    root = args.root
    server = root / "server"
    stage = root / ".server-staging"
    scopes = [root / "games", root / "updates"]
    def mount_check():
        audit.verify_mount(args.data_mount, args.data_type, args.data_id)
        require(args.data_mount in root.parents and root.resolve(strict=True) == root, "invalid root")
        return args.data_mount.stat().st_dev
    with locked(args.lock):
        dev = mount_check()
        routes = layout(server, stage)
        require(all(p.stat().st_dev == dev for p in [server, stage, *routes.values()]), "wrong publication device")
        rpc = audit.RPC(args.rpc)
        records = audit.records_for(rpc, scopes, [])
        sources = {}
        for p in scopes:
            sources.update(audit.inventory(p, dev)[0])
        pubs = audit.inventory(server, dev)[0]
        removals, groups = plan(audit, sources, pubs, records, root, args.legacy, args.recover,
                                args.keep_duplicate, args.drop_duplicate)
        # Revalidate all recorded removals before any mutation.
        for p, q, info in removals:
            require(current(p, info).st_nlink >= 2, f"no surviving link: {p}")
            current(q, info)
            require(os.access(p.parent, os.W_OK | os.X_OK), f"cannot remove alias: {p}")
        print(f"PLAN: {len(args.recover)} reviewed payloads; {len(removals)} obsolete hardlink aliases", flush=True)
        for p in args.recover:
            print("RECOVER:", p, flush=True)
        for p in groups:
            print("CLEAN:", p, flush=True)
        if not args.apply:
            return
        for p in args.recover:
            before = snapshot(p)
            current(p, sources[p])
            live = audit.records_for(rpc, scopes, [])
            state, _ = audit.file_record(p, sources[p], live)
            require(state == "selected_complete" and snapshot(p) == before, f"completion changed: {p}")
            result = publish(p, routes, stage, serialized=True)
            require(result["route"] == "stored", f"unexpected route: {p}")
            current(Path(result["target"]) / p.name, sources[p])
            print(result, flush=True)
        mount_check()
        # Verify all wanted payloads still have visible identities before removing ANY old alias.
        newpubs = audit.inventory(server, dev)[0]
        records = audit.records_for(rpc, scopes, [])
        newplan, _ = plan(audit, sources, newpubs, records, root, args.legacy, args.recover,
                          args.keep_duplicate, args.drop_duplicate)
        require([(p,q,key(i)) for p,q,i in newplan] == [(p,q,key(i)) for p,q,i in removals], "cleanup plan changed; rerun")
        visible_keys = {key(s) for p, s in newpubs.items()
                        if (server / "uncompressed" in p.parents or server / "compressed" in p.parents)
                        and (server / "uncompressed" / args.drop_duplicate not in p.parents)}
        for p in args.recover:
            require(key(sources[p]) in visible_keys, f"missing recovery: {p}")
        for p, q, info in removals:
            current(q, info)
            require(current(p, info).st_nlink >= 2, f"no surviving link: {p}")
            p.unlink()
            current(q, info)
        for p in groups:
            prune_empty(p)
        print(f"REPAIR PASS: {len(removals)} aliases removed; all checked source links retained.", flush=True)

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"REPAIR HELD: {error}", file=sys.stderr)
        sys.exit(2)
