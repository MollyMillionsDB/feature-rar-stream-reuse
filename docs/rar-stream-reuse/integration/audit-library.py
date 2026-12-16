#!/usr/bin/env python3
"""Read-only publication reconciliation. Metadata only; never verifies payload CRC."""

import argparse
import collections
import dataclasses
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


ROUTES = {"uncompressed", "compressed"}
MAX_ENTRIES = 100_000
MAX_RPC_RESPONSE = 32 * 1024 * 1024


def progress(message):
    print(message, file=sys.stderr, flush=True)


def inside(path, root):
    return path == root or root in path.parents


def canonical_name(value, allow_root=False):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or (path == Path("/") and not allow_root):
        raise ValueError(f"unsafe absolute path: {value!r}")
    return path


def scope_match(path, roots):
    return any(inside(path, root) or inside(root, path) for root in roots)


class RPC:
    """Same read-only torrent-get fields and session negotiation as completion.py."""

    def __init__(self, url, timeout=15):
        self.url = url
        self.timeout = timeout
        self.headers = {"Content-Type": "application/json"}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.modern = False

    def request(self, payload):
        for attempt in range(2):
            try:
                for _ in range(3):
                    request = urllib.request.Request(
                        self.url, data=json.dumps(payload).encode(), headers=self.headers
                    )
                    try:
                        with self.opener.open(request, timeout=self.timeout * (attempt + 1)) as response:
                            data = response.read(MAX_RPC_RESPONSE + 1)
                            if len(data) > MAX_RPC_RESPONSE:
                                raise ValueError("RPC response exceeds audit bound")
                            return json.loads(data)
                    except urllib.error.HTTPError as error:
                        with error:
                            session = error.headers.get("X-Transmission-Session-Id")
                            if error.code == 409 and session:
                                self.headers["X-Transmission-Session-Id"] = session
                                continue
                            raise RuntimeError(f"RPC HTTP {error.code}") from error
                raise RuntimeError("RPC session negotiation failed")
            except TimeoutError:
                if attempt:
                    raise
                progress("RPC timed out; retrying read-only request once.")
        raise RuntimeError("RPC failed")

    def get(self, ids=None, detail=False):
        fields = ["id", "name", "downloadDir"] + (["files", "fileStats"] if detail else [])
        if not self.modern:
            args = {"fields": fields}
            if ids is not None:
                args["ids"] = ids
            old = self.request({"method": "torrent-get", "arguments": args})
            if old.get("result") == "success":
                return old["arguments"]["torrents"]
            self.modern = True
        args = {"fields": [{"downloadDir": "download_dir", "fileStats": "file_stats"}.get(f, f) for f in fields]}
        if ids is not None:
            args["ids"] = ids
        new = self.request({"jsonrpc": "2.0", "id": 1, "method": "torrent_get", "params": args})
        if "error" in new:
            raise RuntimeError("RPC rejected read-only torrent query")
        return new["result"]["torrents"]


@dataclasses.dataclass(frozen=True)
class TorrentFile:
    torrent: str
    wanted: bool
    completed: int
    length: int

    @property
    def state(self):
        return ("selected" if self.wanted else "unselected") + (
            "_complete" if self.completed == self.length else "_incomplete"
        )


def records_for(rpc, source_roots, seed_roots):
    roots = [*source_roots, *seed_roots]
    start = time.monotonic()
    initial = rpc.get()
    candidates = [t for t in initial if scope_match(
        canonical_name(t.get("downloadDir", t.get("download_dir")), allow_root=True), roots
    )]
    progress(f"RPC: {len(initial)} torrents; {len(candidates)} possible matches ({time.monotonic() - start:.2f}s)")
    records = collections.defaultdict(list)
    for begin in range(0, len(candidates), 10):
        ids = [t["id"] for t in candidates[begin : begin + 10]]
        details = rpc.get(ids, detail=True)
        if sorted(t["id"] for t in details) != sorted(ids):
            raise ValueError("torrent set changed during RPC inventory; rerun")
        by_id = {t["id"]: t for t in candidates[begin : begin + 10]}
        for torrent in details:
            directory = canonical_name(torrent.get("downloadDir", torrent.get("download_dir")), allow_root=True)
            original = by_id[torrent["id"]]
            if directory != canonical_name(original.get("downloadDir", original.get("download_dir")), allow_root=True):
                raise ValueError("torrent location changed during RPC inventory; rerun")
            files = torrent["files"]
            stats = torrent.get("fileStats", torrent.get("file_stats"))
            if stats is None or len(files) != len(stats):
                raise ValueError("incomplete RPC file stats")
            seen = set()
            for item, info in zip(files, stats):
                relative = Path(item["name"])
                if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
                    raise ValueError("unsafe RPC relative path")
                path = directory / relative
                if path in seen:
                    raise ValueError("duplicate RPC file path within one torrent")
                seen.add(path)
                if not any(inside(path, root) for root in roots):
                    continue
                length = item["length"]
                completed = item.get("bytesCompleted", item.get("bytes_completed"))
                wanted = info["wanted"]
                repeated = info.get("bytesCompleted", info.get("bytes_completed", completed))
                if (type(length) is not int or type(completed) is not int or
                        not 0 <= completed <= length or wanted not in (True, False) or repeated != completed):
                    raise ValueError("inconsistent RPC file stats; rerun")
                records[path].append(TorrentFile(str(torrent["name"]), bool(wanted), completed, length))
        progress(f"RPC detail: {min(begin + 10, len(candidates))}/{len(candidates)}")
    if len(records) > MAX_ENTRIES:
        raise ValueError("RPC file count exceeds audit bound")
    progress(f"RPC finished: {len(records)} scoped paths ({time.monotonic() - start:.2f}s)")
    return records


def verify_mount(path, fs_type, source, mountinfo="/proc/self/mountinfo"):
    def decode(value):
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)
    entries = []
    with open(mountinfo, encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            left, sep, right = line.partition(" - ")
            if sep and decode(left.split()[4]) == str(path):
                fields = right.split()
                if fields[0] != "autofs":
                    entries.append((fields[0], decode(fields[1])))
    if entries != [(fs_type, source)]:
        raise ValueError(f"unexpected data mount: {entries}")


@dataclasses.dataclass(frozen=True)
class File:
    dev: int
    ino: int
    size: int
    uid: int
    gid: int
    mode: int
    links: int

    @property
    def identity(self):
        return self.dev, self.ino


def inventory(root, dev):
    """Use only directory enumeration/lstat; refuse submounts/symlinks and special files."""
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError(f"expected a real canonical directory: {root}")
    files = {}
    groups = set()
    permissions = collections.Counter()
    count = 0

    def visit(path):
        nonlocal count
        count += 1
        if count % 1000 == 0:
            progress(f"Scanned {root}: {count} entries")
        if count > MAX_ENTRIES:
            raise ValueError("filesystem inventory exceeds audit bound")
        st = path.lstat()
        mode = stat.S_IMODE(st.st_mode)
        if st.st_dev != dev:
            raise ValueError(f"unexpected nested filesystem: {path}")
        if stat.S_ISDIR(st.st_mode):
            permissions["dir", st.st_uid, st.st_gid, mode] += 1
            for child in sorted(path.iterdir()):
                visit(child)
        elif stat.S_ISREG(st.st_mode):
            permissions["file", st.st_uid, st.st_gid, mode] += 1
            files[path] = File(st.st_dev, st.st_ino, st.st_size, st.st_uid, st.st_gid, mode, st.st_nlink)
        else:
            raise ValueError(f"refusing special file or symlink: {path}")

    for child in sorted(root.iterdir()):
        groups.add(child)
        visit(child)
        if len(groups) % 10 == 0:
            progress(f"Scanned {root}: {len(groups)} groups")
    st = root.lstat()
    permissions["dir", st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)] += 1
    progress(f"Scanned {root}: {len(groups)} groups, {len(files)} regular files")
    return files, groups, permissions


def group_of(path, roots):
    matches = [root for root in roots if inside(path, root) and path != root]
    if len(matches) != 1:
        raise ValueError(f"ambiguous scoped path: {path}")
    root = matches[0]
    return root / path.relative_to(root).parts[0]


def published_location(path, server):
    relative = path.relative_to(server)
    if relative.parts[0] in ROUTES:
        return relative.parts[0]
    return "legacy"


def file_record(path, local, records):
    partial_name = path.name.lower().endswith(".part")
    matches = records.get(path, [])
    if partial_name and not matches:
        matches = records.get(path.with_name(path.name[:-5]), [])
    if partial_name:
        return "partial_marker", matches
    if len(matches) > 1:
        return "ambiguous_rpc", matches
    if not matches:
        return "no_rpc", matches
    item = matches[0]
    if local is None:
        return "missing_" + item.state, matches
    if local.size != item.length:
        return "size_mismatch_" + item.state, matches
    return item.state, matches


def reconcile(sources, source_groups, publications, publication_groups, records, source_roots, seed_roots, server):
    live_by_inode = collections.defaultdict(list)
    source_by_inode = collections.defaultdict(list)
    for path, info in publications.items():
        live_by_inode[info.identity].append(path)
    for path, info in sources.items():
        source_by_inode[info.identity].append(path)
    groups = {path: collections.Counter() for path in source_groups}
    rows = []
    for path in sorted(set(sources) | {p for p in records if any(inside(p, r) for r in source_roots)}):
        local = sources.get(path)
        # A partial marker on disk explains a missing canonical RPC pathname;
        # never treat the marker as a complete candidate.
        if local is None and path.with_name(path.name + ".part") in sources:
            continue
        group = group_of(path, source_roots)
        state, matches = file_record(path, local, records)
        links = sorted(live_by_inode.get(local.identity, [])) if local else []
        visible = [p for p in links if published_location(p, server) in ROUTES]
        publication = ("multiple_visible" if len(visible) > 1 else "visible") if visible else (
            "legacy_only" if links else "unlinked" if local else "absent"
        )
        counters = groups.setdefault(group, collections.Counter())
        counters[state] += 1
        counters["pub_" + publication] += 1
        if state == "selected_complete" and publication in ("legacy_only", "unlinked"):
            counters["selected_complete_not_visible"] += 1
        if state != "selected_complete" and visible and matches:
            counters["visible_not_selected_complete"] += 1
        rows.append({
            "group": str(group), "path": str(path), "state": state,
            "publication": publication, "links": [str(p) for p in links],
            "local": dataclasses.asdict(local) if local else None,
            "rpc": [dataclasses.asdict(m) for m in matches],
        })
    pub_groups = {}
    for path in publication_groups:
        # Scoped route roots are containers rather than release names.
        if path not in {server / route for route in ROUTES}:
            pub_groups[path] = collections.Counter()
    for path, info in sorted(publications.items()):
        rel = path.relative_to(server)
        depth = 2 if rel.parts[0] in ROUTES else 1
        group = server.joinpath(*rel.parts[:depth])
        counters = pub_groups.setdefault(group, collections.Counter())
        counters["files"] += 1
        if info.identity in source_by_inode:
            counters["matched_source_inode"] += 1
        else:
            counters["no_source_inode"] += 1
        if path.name.lower().endswith(".part"):
            counters["partial_marker"] += 1
        visible_links = [p for p in live_by_inode[info.identity] if published_location(p, server) in ROUTES]
        if len(visible_links) > 1:
            counters["multiple_visible"] += 1
    # Compare release labels only as a review hint, never as identity proof.
    names = collections.defaultdict(list)
    for group in pub_groups:
        names[group.name].append(str(group))
    seed = collections.Counter()
    seed_files = []
    for path, matches in records.items():
        if any(inside(path, r) for r in seed_roots):
            seed[str(group_of(path, seed_roots)), matches[0].state if len(matches) == 1 else "ambiguous_rpc"] += 1
            seed_files.append({"path": str(path), "rpc": [dataclasses.asdict(m) for m in matches]})
    return {
        "sources": {str(k): dict(v) for k, v in sorted(groups.items())},
        "publication": {str(k): dict(v) for k, v in sorted(pub_groups.items())},
        "same_name_publications": [v for v in names.values() if len(v) > 1],
        "seed_rpc_only": [{"group": k[0], "state": k[1], "files": n} for k, n in sorted(seed.items())],
        "files": rows,
        "seed_files": seed_files,
        "publication_files": [
            {"path": str(path), "local": dataclasses.asdict(info),
             "source_paths": [str(p) for p in source_by_inode[info.identity]]}
            for path, info in sorted(publications.items())
        ],
    }


def render(report):
    print("=== Source groups (per-file RPC state and publication) ===")
    if "runtime" in report:
        print(f"Audit identity: {report['runtime']['uid']}:{report['runtime']['gid']}")
    for group, counts in report["sources"].items():
        print(group, json.dumps(counts, sort_keys=True))
    print("=== Publication groups (inode matches; unmatched may be intentional) ===")
    for group, counts in report["publication"].items():
        print(group, json.dumps(counts, sort_keys=True))
    print("=== Same-name publication groups, review only ===")
    for matches in report["same_name_publications"]:
        print(" | ".join(matches))
    print("=== Selected complete, physically present, not yet visible (up to 8 per group) ===")
    examples = collections.Counter()
    for row in report["files"]:
        if row["state"] == "selected_complete" and row["publication"] in ("legacy_only", "unlinked"):
            examples[row["group"]] += 1
            if examples[row["group"]] <= 8:
                print(row["publication"], row["path"])
    for group, count in sorted(examples.items()):
        if count > 8:
            print(f"{group}: {count - 8} more (use --json)")
    print("=== Seed storage (RPC records only; no filesystem traversal) ===")
    for item in report["seed_rpc_only"]:
        print(json.dumps(item, ensure_ascii=False))
    print("=== Ownership/modes (unique path counts, includes hardlink aliases) ===")
    for root, counts in report["permissions"].items():
        print(root)
        for row in counts:
            print(f"  {row['kind']} {row['uid']}:{row['gid']} {row['mode']:04o} {row['count']}")
    print("AUDIT COMPLETE: read-only metadata; no CRC, route classification or repair performed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=canonical_name, required=True, action="append")
    parser.add_argument("--server", type=canonical_name, required=True)
    parser.add_argument("--seed-root", type=canonical_name, default=[], action="append")
    parser.add_argument("--data-mount", type=canonical_name, required=True)
    parser.add_argument("--data-type", required=True)
    parser.add_argument("--data-id", required=True)
    parser.add_argument("--rpc", default="http://127.0.0.1:9091/transmission/rpc")
    parser.add_argument("--json", action="store_true", help="full per-file private report to stdout")
    args = parser.parse_args()
    roots = [*args.source, args.server]
    if any(not inside(p, args.data_mount) or p == args.data_mount for p in roots):
        raise ValueError("source/publication must be beneath data mount")
    scopes = [*roots, *args.seed_root]
    for i, path in enumerate(scopes):
        if any(inside(path, other) or inside(other, path) for other in scopes[i + 1 :]):
            raise ValueError("audit roots must be disjoint")
    verify_mount(args.data_mount, args.data_type, args.data_id)
    dev = args.data_mount.stat().st_dev
    for route in sorted(ROUTES):
        path = args.server / route
        if path.resolve(strict=True) != path or not path.is_dir() or path.stat().st_dev != dev:
            raise ValueError(f"unavailable scoped publication: {path}")
    records = records_for(RPC(args.rpc), args.source, args.seed_root)
    files = {}
    groups = set()
    permissions = {}

    def scan(path):
        f, g, p = inventory(path, dev)
        permissions[str(path)] = [
            {"kind": k[0], "uid": k[1], "gid": k[2], "mode": k[3], "count": n}
            for k, n in sorted(p.items())
        ]
        return f, g

    for root in args.source:
        f, g = scan(root)
        files.update(f)
        groups.update(g)
    pubs, pub_groups = scan(args.server)
    for route in ROUTES:
        # Include empty scoped releases without walking any tree a second time.
        pub_groups.update((args.server / route).iterdir())
    verify_mount(args.data_mount, args.data_type, args.data_id)
    report = reconcile(files, groups, pubs, pub_groups, records, args.source, args.seed_root, args.server)
    report["permissions"] = permissions
    report["runtime"] = {"uid": os.geteuid(), "gid": os.getegid(), "time": time.time()}
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        render(report)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"AUDIT HELD: {error}", file=sys.stderr)
        sys.exit(2)
