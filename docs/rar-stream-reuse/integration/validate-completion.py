#!/usr/bin/env python3
"""Exercise the installed publisher with tiny private, pre-existing torrents.

No external download, application database changes, or production restart.
Only uniquely named generated fixtures and their own torrent records are removed.
"""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import runpy
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAYLOAD = b"synthetic ratarmount fixture\n" * 4096
PAYLOAD_HASH = hashlib.sha256(PAYLOAD).hexdigest()
FILENAME = "fixture.rar"
MEMBER = "payload.bin"
RPC_URL = "http://127.0.0.1:9091/transmission/rpc"
LIMIT = 16 * 1024
FIELDS = ["id", "name", "downloadDir", "files", "fileStats", "status"]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def bencode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(
            bencode(k) + bencode(value[k]) for k in sorted(value)
        ) + b"e"
    raise TypeError(type(value))


def metainfo(name, archive):
    info = {
        b"name": name.encode(),
        b"piece length": LIMIT,
        b"private": 1,
        b"pieces": b"".join(
            hashlib.sha1(archive[i : i + LIMIT]).digest()
            for i in range(0, len(archive), LIMIT)
        ),
        b"files": [{b"length": len(archive), b"path": [FILENAME.encode()]}],
    }
    # Paused torrents with no real tracker; even accidental start cannot
    # announce outside the local namespace via this announce URL.
    data = bencode({b"announce": b"http://127.0.0.1:1/announce", b"info": info})
    return base64.b64encode(data).decode(), hashlib.sha1(bencode(info)).hexdigest()


def stored_archive():
    # Minimal valid RAR4: non-solid main header, one m0 Unix regular member,
    # header CRC16 (low 16 bits of CRC32), payload CRC32, end header.
    def header(body):
        return struct.pack("<H", zlib.crc32(body) & 0xFFFF) + body

    name = MEMBER.encode()
    main = header(struct.pack("<BHHHI", 0x73, 0, 13, 0, 0))
    file = header(
        struct.pack(
            "<BHHIIBIIBBHI", 0x74, 0x8000, 32 + len(name),
            len(PAYLOAD), len(PAYLOAD), 3, zlib.crc32(PAYLOAD),
            0x50210000, 20, 0x30, len(name), 0o100644,
        ) + name
    )
    end = header(struct.pack("<BHH", 0x7B, 0x4000, 7))
    return b"Rar!\x1a\x07\x00" + main + file + PAYLOAD + end


def fixtures(nonce, compressed):
    require(re.fullmatch(r"[0-9a-f]{24}", nonce), "invalid probe ID")
    for route, method, content in (
        ("uncompressed", 0, stored_archive()),
        ("compressed", 1, base64.b64decode(compressed, validate=True)),
    ):
        name = f"rar-stream-probe-{nonce}-m{method}"
        meta, digest = metainfo(name, content)
        yield name, route, method, content, meta, digest


class RPC:
    """Transmission legacy and JSON-RPC 2.0 protocols; exact-hash actions only."""

    def __init__(self, url=RPC_URL):
        self.url = url
        self.headers = {"Content-Type": "application/json"}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        old = self.request({"method": "session-get", "arguments": {}})
        self.legacy = old.get("result") == "success"
        self.session = old["arguments"] if self.legacy else self.call("session-get")

    def request(self, data):
        for _ in range(3):
            request = urllib.request.Request(
                self.url, data=json.dumps(data).encode(), headers=self.headers
            )
            try:
                with self.opener.open(request, timeout=10) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code == 409 and error.headers.get("X-Transmission-Session-Id"):
                    self.headers["X-Transmission-Session-Id"] = error.headers[
                        "X-Transmission-Session-Id"
                    ]
                    continue
                raise RuntimeError(f"Transmission RPC HTTP {error.code}") from error
        raise RuntimeError("Transmission RPC session negotiation failed")

    def call(self, method, legacy=None, modern=None):
        legacy, modern = legacy or {}, modern or {}
        if self.legacy:
            response = self.request({"method": method, "arguments": legacy})
            require(response.get("result") == "success", f"RPC failed: {method}")
            return response.get("arguments", {})
        response = self.request(
            {"jsonrpc": "2.0", "id": 1, "method": method.replace("-", "_"), "params": modern}
        )
        require("error" not in response and "result" in response, f"RPC failed: {method}")
        return response["result"] or {}

    def get(self, digest):
        data = self.call(
            "torrent-get",
            {"ids": [digest], "fields": FIELDS},
            {"ids": [digest], "fields": [
                "id", "name", "download_dir", "files", "file_stats", "status"
            ]},
        )
        rows = data["torrents"]
        require(len(rows) <= 1, "ambiguous test torrent hash")
        return rows[0] if rows else None

    def add(self, meta, root, digest):
        require(self.get(digest) is None, "test torrent hash already exists")
        value = self.call(
            "torrent-add",
            {"metainfo": meta, "paused": True, "download-dir": str(root)},
            {"metainfo": meta, "paused": True, "download_dir": str(root)},
        )
        new = value.get("torrent-added", value.get("torrent_added"))
        require(new and new.get("hashString", new.get("hash_string", "")).lower() == digest,
                "test torrent add was not confirmed")

    def action(self, method, digest):
        require(re.fullmatch(r"[0-9a-f]{40}", digest), "invalid torrent hash")
        args = {"ids": [digest]}
        self.call(method, args, args)

    def remove(self, digest):
        self.call(
            "torrent-remove", {"ids": [digest], "delete-local-data": False},
            {"ids": [digest], "delete_local_data": False},
        )


def present(path):
    return os.path.lexists(path)


def tree_matches(path, content):
    """No recursion, no traversal of symlinks, no removal of unexpected files."""
    require(path.is_dir() and not path.is_symlink() and path.resolve() == path,
            f"unexpected probe directory: {path}")
    require({p.name for p in path.iterdir()} == {FILENAME},
            f"unexpected probe contents: {path}")
    file = path / FILENAME
    st = file.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_size == len(content)
            and file.read_bytes() == content, f"unexpected probe bytes: {file}")
    return file


def expected_record(record, root, name):
    require(record["name"] == name
            and record.get("downloadDir", record.get("download_dir")) == str(root),
            "test torrent record does not match expected path")


def invoke_hook(hook, root, name, digest, record):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TR_")}
    env.update(TR_TORRENT_DIR=str(root), TR_TORRENT_NAME=name,
               TR_TORRENT_HASH=digest, TR_TORRENT_ID=str(record["id"]))
    subprocess.run([str(hook)], env=env, check=True, timeout=30)


def log_actions(log, target):
    if not log.is_file():
        return []
    with log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - 256 * 1024))
        lines = stream.read().decode(errors="replace").splitlines()
    result = []
    for line in lines:
        try:
            event = json.loads(line)
            if event.get("target") == str(target):
                result.append(event.get("action"))
        except (ValueError, AttributeError):
            continue
    return result


def wait_complete(rpc, digest, root, name, source, publisher, confirm):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        record = rpc.get(digest)
        require(record is not None, "test torrent vanished")
        expected_record(record, root, name)
        require(record["status"] in (0, 1, 2), "paused test torrent unexpectedly active")
        if record["status"] == 0:
            try:
                confirm(source, publisher.snapshot(source), [record])
                return record
            except publisher.HoldError:
                pass
        time.sleep(1)
    raise RuntimeError("Transmission did not verify all pre-existing fixture bytes")


def worker(cfg, nonce, action):
    require(re.fullmatch(r"[0-9a-f]{24}", nonce), "invalid probe ID")
    # Recoverable, per-probe lock; cleanup cannot race an interrupted worker.
    path = Path("/tmp") / f"rar-stream-probe-{nonce}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as guard:
        require(stat.S_ISREG(os.fstat(guard.fileno()).st_mode)
                and os.fstat(guard.fileno()).st_uid == os.getuid(),
                "unexpected probe lock owner or type")
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_worker(cfg, nonce, action)
        if action == "cleanup":
            path.unlink()


def run_worker(cfg, nonce, action):
    scripts = Path(cfg["scripts"])
    package = scripts / "rar-stream"
    sys.path[:0] = [str(package), str(package / "rarfile-4.5-py3-none-any.whl")]
    import publish
    import completion
    import route
    import mount

    require(os.getuid() == cfg["uid"] and os.getgid() == cfg["gid"],
            "incorrect publisher runtime identity")
    host = Path(cfg["data_mount"])
    root, server, stage = map(Path, (cfg["source"], cfg["server"], cfg["stage"]))
    entries = [e for e in mount.mounts_at(host) if e[0] != "autofs"]
    require(len(entries) == 1 and entries[0][:2] == (cfg["data_type"], cfg["data_id"])
            and "rw" in entries[0][2], "unexpected publisher data mount")
    for p in (root, server, stage):
        require(host in p.parents and p.resolve(strict=True) == p
                and p.stat().st_dev == host.stat().st_dev, f"unexpected probe path: {p}")
    publish.layout(server, stage)
    rpc = RPC(cfg["rpc_url"])
    hook = scripts / cfg["hook"]
    log = scripts / cfg["log"]
    tests = list(fixtures(nonce, cfg["compressed"]))
    lock = scripts / "rar-stream.lock"
    require(lock.is_file() and not lock.is_symlink(), "publisher lock not ready")

    if action == "cleanup":
        for name, location, _, content, _, digest in tests:
            source = root / name
            dest = server / location / name
            other = server / ("compressed" if location == "uncompressed" else "uncompressed") / name
            record = rpc.get(digest)
            if record:
                expected_record(record, root, name)
                rpc.action("torrent-stop", digest)
                rpc.remove(digest)
                require(rpc.get(digest) is None, "test torrent remains")
            with publish.locked(lock):
                require(not present(other), f"unexpected other route: {other}")
                original = tree_matches(source, content) if present(source) else None
                if present(dest):
                    linked = tree_matches(dest, content)
                    require(original is not None and os.path.samefile(original, linked),
                            "unexpected probe publication identity")
                    linked.unlink()
                    dest.rmdir()
                if original is not None:
                    original.unlink()
                    source.rmdir()
            print(f"CLEANED: {name}", flush=True)
        return

    require(
        rpc.session.get("script-torrent-done-enabled",
                        rpc.session.get("script_torrent_done_enabled")) is True
        and rpc.session.get("script-torrent-done-filename",
                            rpc.session.get("script_torrent_done_filename")) == str(hook),
        "live Transmission completion hook differs from installed hook",
    )
    for name, location, method, content, meta, digest in tests:
        source, target = root / name, server / location / name
        other = server / ("compressed" if location == "uncompressed" else "uncompressed") / name
        require(not any(present(p) for p in (source, target, other)),
                "test path already exists")
        require(rpc.get(digest) is None, "test torrent already exists")
    for name, location, method, content, meta, digest in tests:
        source, target = root / name, server / location / name
        other = server / ("compressed" if location == "uncompressed" else "uncompressed") / name
        source.mkdir(mode=0o775)
        archive = source / FILENAME
        with archive.open("xb") as stream:
            stream.write(content)
        classification = route.classify(source)
        expected = "stored" if method == 0 else "compressed"
        require(classification["route"] == expected
                and [a["methods"] for a in classification["archives"]] == [[method]],
                "fixture did not have expected RAR compression")
        rpc.add(meta, root, digest)
        rpc.action("torrent-verify", digest)
        record = wait_complete(rpc, digest, root, name, source, publish,
                               completion.confirm_records)
        print(f"PASS: Transmission verified {name} (RAR m{method})", flush=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if present(target) and "published" in log_actions(log, target):
                break
            time.sleep(0.25)
        if present(target):
            require("published" in log_actions(log, target), "automatic publication log missing")
            print(f"PASS: automatic hook dispatched for {name}", flush=True)
        else:
            print(f"NOTE: recheck did not dispatch hook; invoking exact installed hook for {name}",
                  flush=True)
            invoke_hook(hook, root, name, digest, record)
        linked = tree_matches(target, content)
        require(os.path.samefile(archive, linked) and not present(other)
                and "published" in log_actions(log, target),
                "publication, route, or inode check failed")
        before = linked.stat()
        invoke_hook(hook, root, name, digest, record)
        after = tree_matches(target, content).stat()
        require((before.st_dev, before.st_ino, before.st_nlink)
                == (after.st_dev, after.st_ino, after.st_nlink)
                and log_actions(log, target)[-1] == "unchanged",
                "duplicate hook invocation changed publication")
        print(f"PASS: m{method} -> {location}; hardlink and idempotency", flush=True)


def run_host(deployment, nonce, cleanup_only):
    # Reuse the installed host guard; keep production values out of the repo.
    require(os.geteuid() == 0, "run as root on deployment host")
    m = runpy.run_path(str(deployment / "cutover.py"))
    i = m["Installation"](m["load"](deployment / "config.json"))
    require(i.d == deployment, "deployment directory mismatch")
    state = m["load"](i.state)
    require(state.get("phase") == "applied", "expected applied, not accepted deployment")
    i.host_data()
    i.image_check(i.new_tag)
    i.check_consumer()
    require(i.inspect(i.publisher)["State"]["Running"], "publisher not running")
    require(i.hook.read_bytes() == (i.d / "hook.sh").read_bytes()
            and i.hook_env.read_bytes() == (i.d / "hook.env").read_bytes(),
            "installed hook or environment changed")
    cfg = {
        "scripts": str(i.remote_scripts), "source": str(i.sources[0]),
        "server": str(i.remote), "stage": str(i.stage),
        "data_mount": str(i.container_downloads), "data_type": i.c["data_type"],
        "data_id": i.c["container_data_id"], "uid": i.uid, "gid": i.gid,
        "hook": i.hook.name, "log": i.hook_log, "rpc_url": RPC_URL,
        "compressed": "".join((HERE / "smoke-fixture.rar.b64").read_text().split()),
    }
    code = Path(__file__).read_text()
    ident = f"{i.uid}:{i.gid}"

    def remote(action):
        subprocess.run(
            ["docker", "exec", "-i", "--user", ident, i.publisher,
             "python3", "-B", "-", "worker", json.dumps(cfg), nonce, action],
            input=code, text=True, check=True,
        )

    print(f"PROBE ID: {nonce}", flush=True)
    with (deployment / "installer.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if cleanup_only:
            remote("cleanup")
            return
        try:
            remote("publish")
            for name, location, _, _, _, _ in fixtures(nonce, cfg["compressed"]):
                target = str(Path(i.target) / location / name)
                # Search only this unique test release, never the existing library.
                output = subprocess.check_output(
                    ["docker", "exec", "--user", ident, i.consumer,
                     "sh", "-c",
                     'set -e; f=$(find "$1" -type f -name payload.bin); '
                     'test -n "$f"; test "$(printf "%s\\n" "$f" | wc -l)" -eq 1; '
                     'sha256sum "$f"', "sh", target],
                    text=True, timeout=30,
                )
                require(output.split()[0] == PAYLOAD_HASH, f"virtual payload hash mismatch: {target}")
                print(f"PASS: current consumer bind sees correct new payload: {location}", flush=True)
        except KeyboardInterrupt:
            # An interrupted docker exec could still be active. Do not race
            # cleanup against a possible writer; retain the exact probe ID.
            print(f"INTERRUPTED. Inspect probe {nonce} before cleanup.", file=sys.stderr)
            raise
        except Exception:
            remote("cleanup")
            raise
        else:
            remote("cleanup")
        print("COMPLETION VALIDATION PASSED (see automatic-dispatch notes above)", flush=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        worker(json.loads(sys.argv[2]), sys.argv[3], sys.argv[4])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--cleanup-probe", help="clean an exact prior probe after inspecting it")
    args = parser.parse_args()
    nonce = args.cleanup_probe or uuid.uuid4().hex[:24]
    require(re.fullmatch(r"[0-9a-f]{24}", nonce), "invalid probe ID")
    run_host(args.deployment, nonce, bool(args.cleanup_probe))


if __name__ == "__main__":
    main()
