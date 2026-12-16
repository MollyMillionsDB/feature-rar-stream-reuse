import importlib.util
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration/audit-runtime.py"
if not script.is_file():
    script = Path(__file__).with_name("audit-runtime.py")
spec = importlib.util.spec_from_file_location("audit_runtime", script)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.table = [{"target": "/", "type": "ext4"}]

    def database(self):
        p = self.root / "sample.db"
        db = sqlite3.connect(p)
        db.executescript("""
            CREATE TABLE libraries(id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE files(library_id INTEGER, filepath TEXT, identified INTEGER,
                identification_error TEXT, identification_attempts INTEGER, last_attempt TEXT);
            INSERT INTO libraries VALUES (1,'/media'),(2,'/empty');
            INSERT INTO files VALUES (1,'/media/a.bin',1,NULL,0,'2026-01-01'),
                (1,'/media/b.bin',0,'[Errno 5] Input/output error',2,'2026-01-02'),
                (1,'/media/c.bin',NULL,'No content found in NCA containers.',1,'2026-01-03');
        """)
        db.commit()
        return p, db

    def test_database_without_changes(self):
        p, db = self.database()
        db.close()
        before = p.read_bytes()
        result = audit.inventory_db(p, self.table)
        self.assertEqual(result["libraries"][1]["identified"], 1)
        self.assertEqual(result["libraries"][1]["unidentified"], 2)
        self.assertEqual(result["libraries"][0]["records"], 0)
        self.assertEqual({row["category"] for row in result["unidentified_categories"]},
                         {"io-error", "no-nca-content"})
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [p])

    def test_wal_reads_committed_records(self):
        p, db = self.database()
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO files VALUES (1,'/media/d.bin',1,NULL,0,'2026-01-01')")
            db.commit()
            self.assertTrue(Path(str(p) + "-shm").is_file())
            before = p.read_bytes()
            result = audit.inventory_db(p, self.table)
            self.assertEqual(result["libraries"][1]["identified"], 2)
            self.assertEqual(before, p.read_bytes())
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError, "WAL mode"):
            audit.inventory_db(p, self.table)

    def test_schema_refusal(self):
        p = self.root / "other.db"
        with sqlite3.connect(p) as db:
            db.execute("CREATE TABLE unrelated(a INTEGER)")
        db.close()
        with self.assertRaisesRegex(ValueError, "schema differs"):
            audit.inventory_db(p, self.table)

    def test_prefs_filter_and_default(self):
        p = self.root / "Preferences.xml"
        for value, expected in [(' autoEmptyTrash="0"', "disabled"), (' autoEmptyTrash="1"', "enabled"),
                                ("", "not explicitly set")]:
            p.write_text('<Preferences PlexOnlineToken="private-token"' + value + '/>')
            result = audit.plex_preference(p, self.table)
            self.assertTrue(result.startswith(expected))
            self.assertNotIn("private-token", result)

    def test_refuse_symlink_and_network(self):
        p = self.root / "file"
        p.write_text("test")
        link = self.root / "link"
        link.symlink_to(p)
        with self.assertRaisesRegex(ValueError, "symlink"):
            audit.local_regular(link, self.table)
        table = self.table + [{"target": str(self.root), "type": "nfs4"}]
        with self.assertRaisesRegex(ValueError, "not a verified local"):
            audit.local_regular(p, table)

    def test_mountinfo_and_bind_matching(self):
        row = r"34 20 0:44 /games\040and\040media /views\040one ro shared:7 - fuse.rar2fs rar2fs rw,allow_other"
        m = audit.mounts(row)[0]
        self.assertEqual(m["target"], "/views one")
        self.assertEqual(m["root"], "/games and media")
        self.assertEqual(m["propagation"], ["shared:7"])
        self.assertEqual(m["super_options"], "rw,allow_other")
        c = {"Mounts": [
            {"Type": "bind", "Source": "/host", "Destination": "/app"},
            {"Type": "bind", "Source": "/config", "Destination": "/app/config"},
        ]}
        self.assertEqual(audit.bind_path(c, "/app/config/a.db"), Path("/config/a.db"))
        with self.assertRaises(ValueError):
            audit.bind_path(c, "/application/a.db")

    def test_repeated_systemd_directives(self):
        with patch.object(audit, "run", return_value=(
            "ExecStartPre=guard\nExecStartPre=compose\nRestart=always\nEnvironment=secret\n"
        )):
            self.assertEqual(audit.unit_report("fixture.service"),
                             {"ExecStartPre": ["guard", "compose"], "Restart": "always"})

    def test_log_categorization(self):
        from subprocess import CompletedProcess
        logs = "WARNING Error identifying file abc: No content found in NCA containers.\n"
        logs += "private-token unrelated\nERROR Could not identify file: [Errno 5] Input/output error"
        with patch.object(audit.subprocess, "run", return_value=CompletedProcess([], 0, logs)):
            result = audit.matching_logs("consumer")
        self.assertEqual(result["matching_error_lines"], 2)
        self.assertNotIn("private-token", str(result))
        self.assertEqual(result["categories"], {"no-nca-content": 1, "io-error": 1})


if __name__ == "__main__":
    unittest.main()
