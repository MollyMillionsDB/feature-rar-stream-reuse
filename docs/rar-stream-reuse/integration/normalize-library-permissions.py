#!/usr/bin/env python3
"""Normalize reviewed Switch data paths on the local storage server."""
import argparse
import collections
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

def require(condition, message):
    if not condition:
        raise ValueError(message)

def identity(s):
    return s.st_dev, s.st_ino

def gather(root, dev, uid, gid):
    """Deduplicate regular files. Never descend into sibling library trees."""
    parents = {root, *(root / x for x in ("games", "updates", "server"))}
    dirs, files = {}, collections.defaultdict(list)
    def visit(path, recurse=True):
        s = path.lstat()
        require(s.st_dev == dev and path.resolve(strict=True) == path, f"foreign device/symlink: {path}")
        require(s.st_uid in (0, uid) and s.st_gid == gid, f"unreviewed ownership: {path}")
        if stat.S_ISDIR(s.st_mode):
            dirs[path] = s
            if recurse:
                for p in sorted(path.iterdir()):
                    visit(p)
        elif stat.S_ISREG(s.st_mode) and path not in parents:
            files[identity(s)].append((path, s))
        else:
            raise ValueError(f"unexpected file type: {path}")
    visit(root, False)
    for p in sorted(parents - {root}):
        require(p.is_dir(), f"missing scope: {p}")
        visit(p)
    stage = root / ".server-staging"
    if os.path.lexists(stage):
        require(stage.is_dir(), "staging not directory")
        visit(stage)
        require(not any(stage.iterdir()), "staging is not empty")
    for route in ("compressed", "uncompressed"):
        require(root / "server" / route in dirs, f"missing route: {route}")
    for aliases in files.values():
        p, s = aliases[0]
        if (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) != (uid, gid, 0o664):
            require(s.st_nlink == len(aliases),
                    f"out-of-scope alias(es): {p}; known {len(aliases)}, total {s.st_nlink}")
    return parents, dirs, files

def run(*args):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE).stdout

def get_acl(path):
    return run("getfacl", "-p", "-n", "--", str(path))

def default_change(acl):
    entries = {}
    for line in acl.splitlines():
        if line.startswith("default:"):
            value = line.split()[0]
            key, perms = value.rsplit(":", 1)
            entries[key] = perms
    if not entries:
        return "d:u::rwx,d:g::rwx,d:o::r-x"
    require(entries.get("default:user:") == "rwx" and entries.get("default:group:") == "rwx",
            "unexpected default owner/group ACL")
    require(entries.get("default:mask:", "rwx") == "rwx", "unexpected default ACL mask")
    require(entries.get("default:other:") in ("rwx", "r-x"), "unexpected default other ACL")
    return "d:o::r-x" if entries["default:other:"] != "r-x" else None

def make_plan(root, dev, uid, gid, acl_reader=get_acl):
    parents, dirs, files = gather(root, dev, uid, gid)
    edits = []
    for path, s in sorted(dirs.items()):
        owner = 0 if path in parents else uid
        acl = acl_reader(path)
        default = default_change(acl)
        if default or (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) != (owner, gid, 0o2775):
            edits.append((path, s, owner, 0o2775, default, acl))
    for aliases in files.values():
        path, s = aliases[0]
        if (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) != (uid, gid, 0o664):
            edits.append((path, s, uid, 0o664, None, acl_reader(path)))
    return edits, dirs, files

def verify_path(path, old):
    s = path.lstat()
    require(path.resolve(strict=True) == path and identity(s) == identity(old)
            and stat.S_IFMT(s.st_mode) == stat.S_IFMT(old.st_mode)
            and (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode), s.st_nlink)
            == (old.st_uid, old.st_gid, stat.S_IMODE(old.st_mode), old.st_nlink),
            f"metadata changed: {path}")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--gid", type=int, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    require(os.geteuid() == 0 and args.uid > 0 and args.gid > 0, "root on storage host required")
    require(args.root.resolve(strict=True) == args.root and args.mount in args.root.parents, "invalid root")
    def check_mount():
        require(run("findmnt", "-rn", "-M", str(args.mount), "-o", "SOURCE,FSTYPE").strip()
                == f"{args.device} ext4", "unexpected local filesystem")
        return args.mount.stat().st_dev
    for cmd in ("getfacl", "setfacl"):
        require(shutil.which(cmd), f"missing {cmd}")
    dev = check_mount()
    edits, dirs, files = make_plan(args.root, dev, args.uid, args.gid)
    print(f"PLAN: {len(dirs)} directories, {len(files)} distinct file inodes, {len(edits)} changes", flush=True)
    owners = collections.Counter()
    for path, old, owner, mode, default, acl in edits:
        owners[(old.st_uid, owner, stat.S_IMODE(old.st_mode), mode)] += 1
        verify_path(path, old)
    for (old_uid, uid, old_mode, mode), count in sorted(owners.items()):
        print(f"  {count}: UID {old_uid}->{uid}; mode {old_mode:04o}->{mode:04o}", flush=True)
    if not args.apply or not edits:
        print("No changes applied." if not args.apply else "PERMISSIONS PASS: already normalized.", flush=True)
        return
    check_mount()
    # Numeric ownership and flags included; absolute path names. Keep on local disk.
    fd, backup = tempfile.mkstemp(prefix="switch-acl-before-", suffix=".txt", dir="/var/tmp")
    with os.fdopen(fd, "w") as stream:
        for *_, acl in edits:
            stream.write(acl.rstrip("\n") + "\n\n")
        stream.flush()
        os.fsync(stream.fileno())
    print(f"ACL/ownership recovery file: {backup}", flush=True)
    # No automatic restore on a partial failure: retain state for review instead
    # of overwriting unexpected concurrent changes.
    for index, (path, old, owner, mode, default, _) in enumerate(edits, 1):
        verify_path(path, old)
        if (old.st_uid, old.st_gid) != (owner, args.gid):
            os.chown(path, owner, args.gid, follow_symlinks=False)
        if stat.S_IMODE(path.lstat().st_mode) != mode:
            os.chmod(path, mode)
        if default:
            run("setfacl", "-n", "-m", default, "--", str(path))
        observed = path.lstat()
        require(identity(observed) == identity(old) and
                (observed.st_uid, observed.st_gid, stat.S_IMODE(observed.st_mode)) == (owner, args.gid, mode),
                f"post-change mode/owner mismatch: {path}")
        if index % 100 == 0:
            print(f"Applied {index}/{len(edits)}", flush=True)
    check_mount()
    remaining, _, _ = make_plan(args.root, dev, args.uid, args.gid)
    require(not remaining, "post-change verification found remaining edits")
    print("PERMISSIONS PASS: metadata/ACL verified; recovery file retained.", flush=True)

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"PERMISSIONS HELD: {error}", file=sys.stderr)
        sys.exit(2)
