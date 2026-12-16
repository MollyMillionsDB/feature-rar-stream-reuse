"""Standard-library regressions for the read-only library audit."""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "audit-library.py"
if not SCRIPT.is_file():
    SCRIPT = HERE.parent / "docs" / "rar-stream-reuse" / "integration" / "audit-library.py"
spec = importlib.util.spec_from_file_location("audit_library", SCRIPT)
audit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = audit
spec.loader.exec_module(audit)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.src = self.root / "source"
        self.server = self.root / "server"
        self.seed = self.root / "seed"
        for path in [self.src, self.server / "uncompressed", self.server / "compressed"]:
            path.mkdir(parents=True)
        self.dev = self.root.stat().st_dev

    def write(self, path, data=b"abc"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def link(self, source, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(source, target)

    def report(self, records):
        f, g, _ = audit.inventory(self.src, self.dev)
        p, h, _ = audit.inventory(self.server, self.dev)
        h.update((self.server / "uncompressed").iterdir())
        h.update((self.server / "compressed").iterdir())
        return audit.reconcile(f, g, p, h, records, [self.src], [self.seed], self.server)

    def test_selected_subset_and_partial_files(self):
        a = self.write(self.src / "bundle" / "complete.img")
        b = self.write(self.src / "bundle" / "partial.img.part")
        c = self.write(self.src / "bundle" / "unselected.img")
        self.link(a, self.server / "bundle" / a.name)
        self.link(b, self.server / "bundle" / b.name)
        records = {
            a: [audit.TorrentFile("bundle", True, 3, 3)],
            b.with_suffix(""): [audit.TorrentFile("bundle", True, 1, 3)],
            c: [audit.TorrentFile("bundle", False, 3, 3)],
            self.src / "bundle" / "never.img": [audit.TorrentFile("bundle", False, 0, 3)],
            self.seed / "a" / "seed.img": [audit.TorrentFile("seed", True, 3, 3)],
        }
        report = self.report(records)
        counts = report["sources"][str(a.parent)]
        self.assertEqual(counts["selected_complete_not_visible"], 1)
        self.assertEqual(counts["partial_marker"], 1)
        self.assertEqual(counts["unselected_complete"], 1)
        self.assertEqual(counts["missing_unselected_incomplete"], 1)
        self.assertEqual(len(report["files"]), 4)  # partial path not double counted
        self.assertEqual(report["seed_rpc_only"][0]["state"], "selected_complete")
        self.assertFalse(self.seed.exists())  # never traversed or created
        self.assertEqual(a.stat().st_nlink, 2)

    def test_inode_not_filename_and_manual_items(self):
        a = self.write(self.src / "a" / "game.img")
        self.link(a, self.server / "compressed" / "other-name" / a.name)
        self.link(a, self.server / "uncompressed" / "a" / a.name)
        self.write(self.server / "uncompressed" / "manual" / "game.img")
        self.write(self.server / "compressed" / "a" / "game.img")  # same name, different inode
        report = self.report({a: [audit.TorrentFile("a", True, 3, 3)]})
        self.assertEqual(report["files"][0]["publication"], "multiple_visible")
        self.assertEqual(report["publication"][str(self.server / "uncompressed" / "manual")]["no_source_inode"], 1)
        self.assertEqual(report["publication"][str(self.server / "compressed" / "a")]["no_source_inode"], 1)
        self.assertEqual(len(report["same_name_publications"]), 1)

    def test_mismatch_and_conflicting_records(self):
        a = self.write(self.src / "a" / "one")
        b = self.write(self.src / "a" / "two")
        missing = self.src / "a" / "three"
        report = self.report({
            a: [audit.TorrentFile("a", True, 4, 4)],
            b: [audit.TorrentFile("a", True, 3, 3), audit.TorrentFile("b", False, 0, 3)],
            missing: [audit.TorrentFile("a", True, 4, 4)],
        })
        counts = report["sources"][str(a.parent)]
        self.assertEqual(counts["size_mismatch_selected_complete"], 1)
        self.assertEqual(counts["ambiguous_rpc"], 1)
        self.assertEqual(counts["missing_selected_complete"], 1)
        self.assertNotIn("selected_complete_not_visible", counts)

    def test_symlink_rejected(self):
        (self.src / "link").symlink_to(self.server)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.report({})

    def test_mount_identity(self):
        f = self.root / "mountinfo"
        f.write_text("1 0 0:42 / /data rw - nfs4 example:/root rw\n")
        audit.verify_mount(Path("/data"), "nfs4", "example:/root", mountinfo=f)
        with self.assertRaisesRegex(ValueError, "unexpected data mount"):
            audit.verify_mount(Path("/data"), "nfs4", "example:/wrong", mountinfo=f)

    def test_rpc_protocols_and_filter(self):
        for modern in (False, True):
            with self.subTest(modern=modern):
                calls = []
                base = str(self.root)
                source = self.src
                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, *_):
                        pass

                    def do_POST(self):
                        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                        if self.headers.get("X-Transmission-Session-Id") != "test":
                            self.send_response(409)
                            self.send_header("X-Transmission-Session-Id", "test")
                            self.end_headers()
                            return
                        calls.append(payload)
                        current = payload["method"] == "torrent_get"
                        if current != modern:
                            result = {"result": "unsupported"}
                        else:
                            args = payload.get("arguments", payload.get("params"))
                            dk = "download_dir" if current else "downloadDir"
                            sk = "file_stats" if current else "fileStats"
                            bk = "bytes_completed" if current else "bytesCompleted"
                            rows = [{"id": 1, "name": "bundle", dk: base},
                                    {"id": 2, "name": "other", dk: "/different"}]
                            if "ids" in args:
                                rows = [rows[0]]
                                rows[0]["files"] = [{"name": source.name + "/bundle/complete", "length": 3, bk: 3},
                                                    {"name": source.name + "/bundle/skip", "length": 5, bk: 0}]
                                rows[0][sk] = [{"wanted": 1, bk: 3}, {"wanted": 0, bk: 0}]
                            result = {"result": {"torrents": rows}} if modern else {
                                "result": "success", "arguments": {"torrents": rows}
                            }
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(json.dumps(result).encode())
                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    rpc = audit.RPC(f"http://127.0.0.1:{server.server_port}/transmission/rpc")
                    records = audit.records_for(rpc, [self.src], [self.seed])
                    self.assertEqual(records[source / "bundle" / "complete"][0].state, "selected_complete")
                    self.assertEqual(records[source / "bundle" / "skip"][0].state, "unselected_incomplete")
                    details = calls[-1].get("arguments", calls[-1].get("params"))
                    self.assertEqual(details["ids"], [1])
                    self.assertTrue(all(c["method"] in ("torrent-get", "torrent_get") for c in calls))
                finally:
                    server.shutdown()
                    thread.join()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
