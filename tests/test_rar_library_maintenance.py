import importlib.util
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
if not (HERE / "repair-library.py").is_file():
    HERE = HERE.parent / "docs" / "rar-stream-reuse" / "integration"
def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
repair = load("repair_library", "repair-library.py")
audit = repair.load_audit()
perms = load("normalize_permissions", "normalize-library-permissions.py")

class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.mount = Path(self.temp.name)
        self.root = self.mount / "switch"
        self.server = self.root / "server"
        for p in (self.root / "games", self.root / "updates", self.server / "compressed",
                  self.server / "uncompressed", self.root / ".server-staging"):
            p.mkdir(parents=True, exist_ok=True)
        self.scopes = [self.root / "games", self.root / "updates"]
        self.dev = self.root.stat().st_dev
    def file(self, relative, payload=b"test payload"):
        p = self.root / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
        return p
    def link(self, p, relative):
        q = self.root / relative
        q.parent.mkdir(parents=True, exist_ok=True)
        os.link(p, q)
        return q

class Repair(Fixture):
    def setUp(self):
        super().setUp()
        self.a = self.file("games/collection/A.xci/A.xci")
        self.b = self.file("games/collection/B.xci/B.xci")
        self.ancillary = self.file("games/collection/A.xci/extra.bin")
        self.partial = self.file("games/collection/partial.xci.part")
        self.legacy_a = self.link(self.a, "server/collection/A.xci/A.xci")
        self.legacy_b = self.link(self.b, "server/collection/B.xci/B.xci")
        self.link(self.ancillary, "server/collection/A.xci/extra.bin")
        self.link(self.partial, "server/collection/partial.xci.part")
        self.link(self.a, "server/uncompressed/curated-a/A.xci")
        self.dup = self.file("games/duplicate.xci")
        self.keep = self.link(self.dup, "server/uncompressed/keep/Base/duplicate.xci")
        self.drop = self.link(self.dup, "server/uncompressed/drop/duplicate.xci")
        self.records = {p: [audit.TorrentFile("collection", True, p.stat().st_size, p.stat().st_size)]
                        for p in (self.a, self.b)}
    def build(self, recovery=None):
        sources = {}
        for p in self.scopes:
            sources.update(audit.inventory(p, self.dev)[0])
        pubs = audit.inventory(self.server, self.dev)[0]
        return repair.plan(audit, sources, pubs, self.records, self.root,
                           ["collection"], [self.b] if recovery is None else recovery, "keep", "drop")
    def test_plan(self):
        rows, _ = self.build()
        self.assertEqual(len(rows), 5)
    def test_incomplete(self):
        self.records[self.b] = [audit.TorrentFile("collection", True, 0, self.b.stat().st_size)]
        with self.assertRaisesRegex(ValueError, "not uniquely"):
            self.build()
    def test_additional_missing(self):
        with self.assertRaisesRegex(ValueError, "additional missing"):
            self.build([])
    def test_unmatched_alias(self):
        self.legacy_b.unlink()
        self.legacy_b.write_bytes(b"not original")
        with self.assertRaisesRegex(ValueError, "no unique original"):
            self.build()
    def test_wrong_duplicate(self):
        self.drop.unlink()
        self.drop.write_bytes(b"unrelated")
        with self.assertRaisesRegex(ValueError, "duplicate not same inode"):
            self.build()
    def test_full_repair_and_retry(self):
        argv = ["repair", "--root", str(self.root), "--data-mount", str(self.mount),
                "--data-type", "nfs4", "--data-id", "dummy", "--publisher-dir", str(HERE),
                "--lock", str(self.mount / "lock"), "--legacy", "collection",
                "--recover", str(self.b), "--keep-duplicate", "keep", "--drop-duplicate", "drop", "--apply"]
        with patch.object(repair, "load_audit", return_value=audit), patch.object(audit, "verify_mount"), \
                patch.object(audit, "records_for", return_value=self.records), patch.object(sys, "argv", argv):
            repair.main()
            repair.main()
        self.assertFalse((self.server / "collection").exists())
        self.assertFalse(self.drop.exists())
        self.assertTrue(self.keep.samefile(self.dup))
        self.assertTrue((self.server / "uncompressed/B/B.xci").samefile(self.b))
        for p in (self.a, self.b, self.ancillary, self.partial, self.dup):
            self.assertTrue(p.exists())

class Permission(Fixture):
    def test_scope_and_hardlink_dedup(self):
        p = self.file("games/A/payload.xci")
        p.chmod(0o666)
        self.link(p, "server/uncompressed/A/payload.xci")
        extra = self.file("emulators/ignore.bin")
        edits, dirs, files = perms.make_plan(self.root, self.dev, os.getuid(), os.getgid(),
                                            lambda path: "default:user::rwx\ndefault:group::rwx\ndefault:other::rwx\n")
        self.assertEqual(len(files), 1)
        self.assertEqual(len([e for e in edits if stat.S_ISREG(e[1].st_mode)]), 1)
        self.assertNotIn(extra, [e[0] for e in edits])
        self.assertFalse(extra.parent in dirs)
    def test_external_alias_held(self):
        p = self.file("games/A.xci")
        p.chmod(0o666)
        os.link(p, self.mount / "external")
        with self.assertRaisesRegex(ValueError, "out-of-scope alias"):
            perms.gather(self.root, self.dev, os.getuid(), os.getgid())
    def test_symlink_held(self):
        (self.root / "games/link").symlink_to(self.mount)
        with self.assertRaisesRegex(ValueError, "symlink"):
            perms.gather(self.root, self.dev, os.getuid(), os.getgid())
    def test_default_acl(self):
        self.assertEqual(perms.default_change(""), "d:u::rwx,d:g::rwx,d:o::r-x")
        acl = "default:user::rwx\ndefault:group::rwx\ndefault:mask::rwx\ndefault:other::"
        self.assertEqual(perms.default_change(acl + "rwx\n"), "d:o::r-x")
        self.assertIsNone(perms.default_change(acl + "r-x\n"))
        with self.assertRaises(ValueError):
            perms.default_change(acl.replace("mask::rwx", "mask::r-x") + "rwx\n")

if __name__ == "__main__":
    unittest.main()
