import importlib.util
import io
from pathlib import Path
import struct
import tempfile
import unittest

script = Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration/probe-stored-nsp.py"
if not script.is_file():
    script = Path(__file__).with_name("probe-stored-nsp.py")
spec = importlib.util.spec_from_file_location("probe_stored_nsp", script)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def fixture():
    names = b"a.cnmt.nca\x00b.nca\x00c.tik\x00"
    members = [(0, 100, 0), (100, 50, 11), (150, 7, 17)]
    header = struct.pack("<4sIII", b"PFS0", len(members), len(names), 0)
    header += b"".join(struct.pack("<QQII", offset, size, name, 0) for offset, size, name in members)
    return header + names + b"A" * 100 + b"B" * 50 + b"T" * 7


class ProbeTests(unittest.TestCase):
    def test_equal_comparison(self):
        blob = fixture()
        r = probe.inspect_samples(io.BytesIO(blob), io.BytesIO(blob), len(blob))
        self.assertEqual(r["structure"], "valid bounded PFS0 table")
        self.assertEqual((r["nca"], r["cnmt_named"], r["ticket_entries"]), (2, 1, 1))
        self.assertFalse(r["mismatches"])
        self.assertEqual(r["samples"], 4)

    def test_member_mismatch(self):
        blob = fixture()
        altered = bytearray(blob)
        altered[-8] = 0xff
        r = probe.inspect_samples(io.BytesIO(blob), io.BytesIO(altered), len(blob))
        self.assertEqual(len(r["mismatches"]), 1)
        self.assertEqual(r["mismatches"][0]["kind"], "member-prefix")

    def test_bad_magic_and_limits(self):
        for blob in (b"BAD!" + b"\x00" * 12,
                     struct.pack("<4sIII", b"PFS0", 1000000, 0, 0)):
            r = probe.inspect_samples(io.BytesIO(blob), io.BytesIO(blob), len(blob))
            self.assertNotEqual(r["structure"], "valid bounded PFS0 table")
            self.assertFalse(r["mismatches"])

    def test_real_direct_reader_stored_fixture(self):
        import zlib
        blob = fixture()
        name = b"fixture.nsp"
        def header(kind, flags, body):
            data = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
            return struct.pack("<H", zlib.crc32(data) & 0xFFFF) + data

        archive = b"Rar!\x1a\x07\x00" + header(0x73, 0, bytes(6))
        body = struct.pack("<LLBLLBBHL", len(blob), len(blob), 3,
                           zlib.crc32(blob), 0x50210000, 20, 0x30,
                           len(name), 0o100644) + name
        archive += header(0x74, 0x8000, body) + blob
        archive += header(0x7b, 0, b"")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            raw = root / "raw/rel"
            view = root / "view/rel"
            raw.mkdir(parents=True)
            view.mkdir(parents=True)
            (raw / "fixture.rar").write_bytes(archive)
            (view / "fixture.nsp").write_bytes(blob)
            result = probe.check(raw.parent, view.parent, "rel/fixture.nsp")
            self.assertEqual(result["structure"], "valid bounded PFS0 table")
            self.assertFalse(result["mismatches"])

    def test_bounds_and_archive_choice(self):
        blob = bytearray(fixture())
        struct.pack_into("<Q", blob, 16, 999999)
        r = probe.inspect_samples(io.BytesIO(blob), io.BytesIO(blob), len(blob))
        self.assertIn("beyond file size", r["structure"])
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("fixture.part01.rar", "fixture.part02.rar"):
                (root / name).touch()
            self.assertEqual(probe.first_rar(root).name, "fixture.part01.rar")
            (root / "second.rar").touch()
            with self.assertRaises(ValueError):
                probe.first_rar(root)


if __name__ == "__main__":
    unittest.main()
