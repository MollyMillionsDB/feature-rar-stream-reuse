#!/usr/bin/env python3
"""Read-only, bounded host/application inventory; never traverse media mounts."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import subprocess
import time
import xml.etree.ElementTree as ET


LOCAL_FS = {"ext4", "ext3", "ext2", "xfs", "btrfs", "zfs", "tmpfs", "overlay"}
UNIT_PROPERTIES = (
    "LoadState", "ActiveState", "SubState", "UnitFileState", "Result",
    "FragmentPath", "DropInPaths", "Requires", "Wants", "After", "Before",
    "BindsTo", "PartOf", "RequiresMountsFor", "Restart", "RestartUSec",
    "NRestarts", "TimeoutStartUSec", "TimeoutStopUSec", "ExecStartPre",
    "ExecStart", "ExecStop", "ExecStopPost", "What", "Where", "Type",
    "TimeoutIdleUSec",
)


def emit(label, obj):
    print(label + ": " + json.dumps(obj, ensure_ascii=False), flush=True)


def run(*args, timeout=8):
    result = subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, text=True, errors="replace", check=False,
    )
    if result.returncode:
        # Never dump raw command output: inspect/logs can contain secrets.
        raise RuntimeError(f"{args[0]} {args[1]} exited {result.returncode}")
    return result.stdout


def unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def mounts(content):
    result = []
    for line in content.splitlines():
        left, right = line.split(" - ", 1)
        a, b = left.split(), right.split()
        result.append({
            "device": a[2], "root": unescape(a[3]), "target": unescape(a[4]),
            "options": a[5], "propagation": a[6:], "type": b[0],
            "source": unescape(b[1]),
            **({"super_options": b[2]} if b[0].startswith(("nfs", "fuse")) else {}),
        })
    return result


def within(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def covering_mount(path, table):
    candidates = [m for m in table if within(str(path), m["target"])]
    if not candidates:
        raise ValueError("no covering mount")
    # Stacked same-target mounts are ambiguous; fail closed for local files.
    longest = max(len(m["target"]) for m in candidates)
    best = [m for m in candidates if len(m["target"]) == longest]
    if len(best) != 1:
        raise ValueError("ambiguous covering mount")
    return best[0]


def local_regular(path, table):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("requires absolute canonical path")
    # Check mountinfo and each component without following symlinks or
    # crossing an autofs, NFS, FUSE or unknown filesystem.
    for p in list(path.parents)[::-1] + [path]:
        if covering_mount(p, table)["type"] not in LOCAL_FS:
            raise ValueError("not a verified local filesystem")
        s = p.lstat()
        if stat.S_ISLNK(s.st_mode):
            raise ValueError("symlink refused")
    if not stat.S_ISREG(s.st_mode):
        raise ValueError("not a regular file")
    return path


def bind_path(container, path):
    p = PurePosixPath(path)
    if not p.is_absolute() or ".." in p.parts:
        raise ValueError("noncanonical container path")
    matches = [
        m for m in container.get("Mounts", [])
        if m["Type"] == "bind" and within(str(p), m["Destination"])
    ]
    if not matches:
        raise ValueError("no matching host bind")
    bind = max(matches, key=lambda x: len(x["Destination"]))
    return Path(bind["Source"]) / p.relative_to(bind["Destination"])


def error_category(error):
    s = str(error or "").lower()
    for patterns, label in [
        (("input/output error", "errno 5"), "io-error"),
        (("no content found in nca",), "no-nca-content"),
        (("invalid hfs0", "invalid pfs0", "invalid magic"), "invalid-container-magic"),
        (("permission denied", "errno 13"), "permission"),
        (("not bound to a session", "detachedinstance"), "detached-session"),
        (("key", "decrypt"), "key-or-decryption"),
        (("not found", "no such file"), "missing"),
    ]:
        if any(p in s for p in patterns):
            return label
    return "other" if s else "no-error-recorded"


def inventory_db(path, table):
    p = local_regular(path, table)
    # A read-only WAL connection requires existing sidecars. Do not create
    # a shared-memory file or ignore a live WAL via immutable=1.
    with p.open("rb") as f:
        header = f.read(100)
    if header[:16] != b"SQLite format 3\x00":
        raise ValueError("not a SQLite database")
    wal = Path(str(p) + "-wal")
    shm = Path(str(p) + "-shm")
    for sidecar in (wal, shm):
        try:
            local_regular(sidecar, table)
        except FileNotFoundError:
            if 2 in header[18:20]:
                raise ValueError("WAL mode without both sidecars; query held")
    uri = p.as_uri() + "?mode=ro"
    deadline = time.monotonic() + 4
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
        db.execute("PRAGMA query_only=ON")
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        # One snapshot, no wildcard data extraction or app initialization.
        db.execute("BEGIN")
        required = {
            "libraries": {"id", "path"},
            "files": {"library_id", "filepath", "identified", "identification_error",
                      "identification_attempts", "last_attempt"},
        }
        for name, columns in required.items():
            present = {row[1] for row in db.execute(f"PRAGMA table_info({name})")}
            if not columns <= present:
                raise ValueError(f"{name} schema differs from inspected upstream; held")
        libraries = db.execute(
            "SELECT l.path, count(f.library_id), "
            "sum(CASE WHEN f.identified=1 THEN 1 ELSE 0 END), "
            "sum(CASE WHEN f.library_id IS NOT NULL AND "
            "(f.identified IS NULL OR f.identified<>1) THEN 1 ELSE 0 END) "
            "FROM libraries l LEFT JOIN files f ON l.id=f.library_id GROUP BY l.id,l.path "
            "ORDER BY l.path LIMIT 50"
        ).fetchall()
        counts = Counter()
        for lib, error, count in db.execute(
            "SELECT l.path, f.identification_error, count(*) FROM files f "
            "JOIN libraries l ON f.library_id=l.id "
            "WHERE f.identified IS NULL OR f.identified<>1 "
            "GROUP BY l.path,f.identification_error"
        ):
            counts[(lib, error_category(error))] += count
        examples = [
            {"library": lib, "file": name, "category": error_category(error),
             "attempts": attempts, "last_attempt": last}
            for lib, name, error, attempts, last in db.execute(
                "SELECT l.path,f.filepath,f.identification_error,f.identification_attempts,"
                "f.last_attempt FROM files f JOIN libraries l ON f.library_id=l.id "
                "WHERE f.identified IS NULL OR f.identified<>1 "
                "ORDER BY f.last_attempt DESC LIMIT 25"
            )
        ]
        db.rollback()
    return {
        "libraries": [{"path": lib, "records": total, "identified": yes,
                       "unidentified": no} for lib, total, yes, no in libraries],
        "unidentified_categories": [{"library": lib, "category": cat, "count": n}
                                    for (lib, cat), n in sorted(counts.items())],
        "examples_limit_25": examples,
        "scope": "existing database records only; no scan or payload access",
    }


def aerofoil_db(container, table):
    cfg = container.get("Config", {})
    env = dict(s.split("=", 1) for s in cfg.get("Env", []) if "=" in s)
    configured = env.get("AEROFOIL_DB_FILE") or env.get("OWNFOIL_DB_FILE")
    if configured:
        path = bind_path(container, configured)
    else:
        path = bind_path(container, "/app/config/aerofoil.db")
        try:
            local_regular(path, table)
        except FileNotFoundError:
            path = bind_path(container, "/app/config/ownfoil.db")
    emit("Aerofoil database file", path.name)
    emit("Aerofoil database review", inventory_db(path, table))


def plex_preference(path, table):
    p = local_regular(path, table)
    with p.open("rb") as f:
        data = f.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("preferences file exceeds 1 MiB")
    v = ET.fromstring(data).get("autoEmptyTrash")
    if v in ("0", "false", "False"):
        return "disabled (explicit)"
    if v in ("1", "true", "True"):
        return "enabled (explicit)"
    if v is None:
        return "not explicitly set; verify in Plex GUI (do not assume disabled)"
    return "unknown explicit value; verify in Plex GUI"


def unit_report(name):
    fields = run("systemctl", "show", "--no-pager", name,
                 *[f"--property={p}" for p in UNIT_PROPERTIES])
    # Output only the selected service properties; not Environment.
    props = {}
    for line in fields.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key not in UNIT_PROPERTIES or not value:
            continue
        if key not in props:
            props[key] = value
        elif isinstance(props[key], list):
            props[key].append(value)
        else:
            props[key] = [props[key], value]
    return props


def container_report(name):
    c = json.loads(run("docker", "inspect", "--type", "container", name))[0]
    state = c.get("State", {})
    pid = state.get("Pid", 0)
    # /proc data is local kernel metadata; no docker exec, stat or read of FUSE.
    namespace = mounts(Path(f"/proc/{pid}/mountinfo").read_text()) if pid else []
    binds = c.get("Mounts", [])
    compose = c.get("Config", {}).get("Labels") or {}
    emit("Container " + name, {
        "status": state.get("Status"), "health": (state.get("Health") or {}).get("Status"),
        "pid": pid, "started": state.get("StartedAt"), "restarts": c.get("RestartCount"),
        "restart_policy": c.get("HostConfig", {}).get("RestartPolicy"),
        "image": c.get("Config", {}).get("Image"), "image_id": c.get("Image"),
        "compose_files": compose.get("com.docker.compose.project.config_files"),
        "compose_service": compose.get("com.docker.compose.service"),
        "binds": [{k: m.get(k) for k in ("Type", "Source", "Destination", "RW", "Propagation")}
                  for m in binds],
        "namespace_mounts": [m for m in namespace
                             if any(within(m["target"], b["Destination"]) for b in binds)],
    })
    return c


def matching_logs(name):
    # Bounded container-log tail, classified only (no raw lines/tokens).
    result = subprocess.run(
        ["docker", "logs", "--since", "24h", "--tail", "3000", name],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
        text=True, errors="replace", check=False,
    )
    if result.returncode:
        raise RuntimeError("docker logs unavailable")
    lines = result.stdout.splitlines()
    matched = [s for s in lines if re.search(
        r"could not identify file|error identifying file|error during library identification",
        s, re.I)]
    return {"tail_lines": len(lines), "matching_error_lines": len(matched),
            "categories": dict(Counter(error_category(s) for s in matched)),
            "scope": "last 24h, max 3000 lines; log lines, not unique files"}


def attempt(label, func):
    try:
        return func()
    except (OSError, ValueError, RuntimeError, sqlite3.Error, ET.ParseError,
            subprocess.TimeoutExpired, KeyError, IndexError) as e:
        # No raw exception messages from app files or XML; those may contain secrets.
        emit(label + " HELD", type(e).__name__ +
             (": " + str(e) if isinstance(e, ValueError) and
              not isinstance(e, json.JSONDecodeError) else ""))
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", action="append", default=[])
    parser.add_argument("--unit", action="append", default=[])
    parser.add_argument("--container", action="append", default=[])
    parser.add_argument("--aerofoil")
    parser.add_argument("--plex")
    args = parser.parse_args()
    table = mounts(Path("/proc/self/mountinfo").read_text())
    for path in args.mount:
        emit("Host mount " + path, [m for m in table if m["target"] == path])
    # Only requested NFS fstab entries; no CIFS credential fields or raw fstab dump.
    for line in Path("/etc/fstab").read_text().splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[1] in args.mount and fields[2] in ("nfs", "nfs4"):
            emit("NFS fstab", fields[:4])
    for unit in args.unit:
        attempt(unit, lambda: emit("Unit " + unit, unit_report(unit)))
    seen = {}
    for name in dict.fromkeys(args.container + [x for x in (args.aerofoil, args.plex) if x]):
        seen[name] = attempt(name, lambda: container_report(name))
    if args.aerofoil and seen.get(args.aerofoil):
        attempt("Aerofoil DB", lambda: aerofoil_db(seen[args.aerofoil], table))
        attempt("Aerofoil log review", lambda: emit("Aerofoil log review", matching_logs(args.aerofoil)))
    if args.plex and seen.get(args.plex):
        attempt("Plex trash preference", lambda: emit(
            "Plex autoEmptyTrash", plex_preference(bind_path(
                seen[args.plex], "/config/Library/Application Support/Plex Media Server/Preferences.xml"
            ), table)))
    print("AUDIT FINISHED: no media traversal, service changes, rescans or repairs.", flush=True)


if __name__ == "__main__":
    main()
