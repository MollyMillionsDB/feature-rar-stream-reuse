"""Generated archives, actual classifier/publisher/wrapper, simulated Transmission RPC."""
import base64
import hashlib
import http.server
import json
import os
import runpy
import shlex
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

INTEGRATION = Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration"
if not INTEGRATION.exists():
    INTEGRATION = Path(__file__).resolve().parent
sys.path.insert(0, str(INTEGRATION))
import mount
import route

probe = runpy.run_path(str(INTEGRATION / "validate-completion.py"))


def decode_bencode(data):
    def item(pos):
        token = data[pos:pos + 1]
        if token == b"i":
            end = data.index(b"e", pos)
            return int(data[pos + 1:end]), end + 1
        if token in (b"l", b"d"):
            values = []
            pos += 1
            while data[pos:pos + 1] != b"e":
                value, pos = item(pos)
                values.append(value)
            if token == b"d":
                values = dict(zip(values[::2], values[1::2]))
            return values, pos + 1
        end = data.index(b":", pos)
        size = int(data[pos:end])
        return data[end + 1:end + 1 + size], end + 1 + size

    result, end = item(0)
    assert end == len(data)
    return result


class FakeTransmission:
    def __init__(self, modern, auto, hook):
        self.modern, self.auto, self.hook = modern, auto, hook
        self.records, self.threads, self.errors = {}, [], []

    def respond(self, obj):
        modern = "jsonrpc" in obj
        if modern != self.modern:
            return {"result": "unsupported"}
        method = obj["method"].replace("_", "-")
        args = obj.get("arguments", obj.get("params", {}))
        result = {}
        if method == "session-get":
            if modern:
                result = {"script_torrent_done_enabled": True,
                          "script_torrent_done_filename": str(self.hook)}
            else:
                result = {"script-torrent-done-enabled": True,
                          "script-torrent-done-filename": str(self.hook)}
        elif method == "torrent-add":
            assert args["paused"] is True
            meta = decode_bencode(base64.b64decode(args["metainfo"]))
            assert meta[b"announce"] == b"http://127.0.0.1:1/announce"
            info = meta[b"info"]
            assert info[b"private"] == 1
            digest = hashlib.sha1(probe["bencode"](info)).hexdigest()
            assert digest not in self.records
            root = args.get("download-dir", args.get("download_dir"))
            name = info[b"name"].decode()
            payload = (Path(root) / name / "fixture.rar").read_bytes()
            # Verify actual pieces independently of RPC file length.
            block = info[b"piece length"]
            assert info[b"pieces"] == b"".join(
                hashlib.sha1(payload[i:i+block]).digest()
                for i in range(0, len(payload), block)
            )
            record = {"id": len(self.records) + 1, "name": name, "status": 0,
                      "downloadDir": root, "files": [
                          {"name": name + "/fixture.rar", "length": len(payload),
                           "bytesCompleted": 0}],
                      "fileStats": [{"wanted": True}]}
            self.records[digest] = record
            if modern:
                result = {"torrent_added": {"id": record["id"], "hash_string": digest}}
            else:
                result = {"torrent-added": {"id": record["id"], "hashString": digest}}
        else:
            assert len(args["ids"]) == 1
            digest = args["ids"][0]
            record = self.records.get(digest)
            if method == "torrent-get":
                if modern and record:
                    result = {"torrents": [{
                        "id": record["id"], "name": record["name"],
                        "status": record["status"], "download_dir": record["downloadDir"],
                        "files": [{"name": f["name"], "length": f["length"],
                                   "bytes_completed": f["bytesCompleted"]}
                                  for f in record["files"]],
                        "file_stats": record["fileStats"],
                    }]}
                else:
                    result = {"torrents": [record] if record else []}
            elif method == "torrent-verify":
                record["files"][0]["bytesCompleted"] = record["files"][0]["length"]
                if self.auto:
                    def invoke():
                        try:
                            probe["invoke_hook"](self.hook, Path(record["downloadDir"]),
                                                 record["name"], digest, record)
                        except Exception as e:
                            self.errors.append(e)
                    t = threading.Thread(target=invoke)
                    self.threads.append(t)
                    t.start()
            elif method == "torrent-stop":
                assert record["status"] == 0
            elif method == "torrent-remove":
                assert args.get("delete-local-data", args.get("delete_local_data")) is False
                del self.records[digest]
            else:
                raise AssertionError(method)
        return {"jsonrpc": "2.0", "id": 1, "result": result} if modern else {
            "result": "success", "arguments": result,
        }


class ProbeTest(unittest.TestCase):
    def fixture_environment(self, temp, modern=False, auto=False):
        root, server, stage, scripts = [temp / n for n in ("games", "server", "stage", "scripts")]
        for p in (root, server, stage, scripts, server / "compressed", server / "uncompressed"):
            p.mkdir()
        package = scripts / "rar-stream"
        package.mkdir()
        for name in ("publish.py", "completion.py", "route.py", "mount.py"):
            shutil.copyfile(INTEGRATION / name, package / name)
        # Import uses the same pinned runtime parser as the test interpreter.
        import rarfile
        shutil.copyfile(rarfile.__file__, package / "rarfile.py")
        hook = scripts / "hook.sh"
        shutil.copyfile(INTEGRATION / "completion-hook.sh.example", hook)
        hook.chmod(0o755)
        (scripts / "rar-stream.lock").touch()
        fake = FakeTransmission(modern, auto, hook)

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                if self.headers.get("X-Transmission-Session-Id") != "test":
                    self.send_response(409)
                    self.send_header("X-Transmission-Session-Id", "test")
                    self.end_headers()
                    return
                obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                try:
                    result = fake.respond(obj)
                except Exception as err:
                    fake.errors.append(err)
                    self.send_error(500)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_port}/transmission/rpc"
        target = next(p for p in (temp, *temp.parents) if mount.mounts_at(p))
        data_type, data_id, _ = mount.mounts_at(target)[0]
        cfg = {"scripts": str(scripts), "source": str(root), "server": str(server),
               "stage": str(stage), "data_mount": str(target), "data_type": data_type,
               "data_id": data_id, "uid": os.getuid(), "gid": os.getgid(),
               "hook": hook.name, "log": "hook.log", "rpc_url": url,
               "compressed": "".join((INTEGRATION / "smoke-fixture.rar.b64").read_text().split())}
        env = {
            "RAR_STREAM_HOOK_DIR": package, "PUBLICATION_ROOT": server,
            "STAGING_ROOT": stage, "LOCK_FILE": scripts / "rar-stream.lock",
            "HOOK_LOG": scripts / "hook.log", "DATA_MOUNT": target,
            "DATA_TYPE": data_type, "DATA_ID": data_id, "COMPLETED_ROOT_A": root,
            "COMPLETED_ROOT_B": root, "SERIALIZED_RENAME": 1, "COMPLETION_RPC": url,
        }
        (scripts / "rar-stream-hook.env").write_text(
            "".join(f"{key}={shlex.quote(str(value))}\n" for key, value in env.items())
        )
        return cfg, fake

    def exercise(self, modern, auto):
        with tempfile.TemporaryDirectory() as d:
            cfg, fake = self.fixture_environment(Path(d).resolve(), modern, auto)
            nonce = os.urandom(12).hex()
            # A real invocation of the generated installed-hook shell wrapper against
            # local filesystem and simulated Transmission, not a FUSE or daemon test.
            try:
                probe["worker"](cfg, nonce, "publish")
                for name, location, method, content, _, _ in probe["fixtures"](nonce, cfg["compressed"]):
                    actual = Path(cfg["server"]) / location / name
                    self.assertEqual(route.classify(actual)["archives"][0]["methods"], [method])
                    self.assertTrue(os.path.samefile(actual / "fixture.rar",
                                                    Path(cfg["source"]) / name / "fixture.rar"))
                self.assertEqual(len(fake.records), 2)
                self.assertFalse(fake.errors)
            finally:
                for t in fake.threads:
                    t.join(10)
                probe["worker"](cfg, nonce, "cleanup")
            self.assertFalse(fake.records)
            for path in (cfg["source"], cfg["stage"], Path(cfg["server"]) / "compressed",
                         Path(cfg["server"]) / "uncompressed"):
                self.assertFalse(list(Path(path).iterdir()))
            self.assertFalse(fake.errors)

    def test_legacy_replay(self):
        self.exercise(False, False)

    def test_modern_dispatch(self):
        self.exercise(True, True)

    def test_guard_unexpected_content(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "fixture.rar").write_bytes(b"synthetic")
            (p / "unrelated").write_bytes(b"keep me")
            with self.assertRaises(RuntimeError):
                probe["tree_matches"](p, b"synthetic")
            self.assertEqual((p / "unrelated").read_bytes(), b"keep me")


if __name__ == "__main__":
    unittest.main()
