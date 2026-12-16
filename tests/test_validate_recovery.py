import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

path = Path(__file__).with_name("validate-recovery.py")
if not path.exists():
    path = Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration/validate-recovery.py"
spec = importlib.util.spec_from_file_location("validate_recovery", path)
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def container(pid, running=True):
    return {"id": "id", "state": {"Running": running, "Pid": pid, "StartedAt": str(pid)}}


def recovery():
    return r.Recovery(SimpleNamespace(consumer=[("a.service", "a"), ("b.service", "b")],
                       expect=[], nfs=[], http=[], proxy_host=None,
                       producer="producer", producer_mount="/mnt/view"))


class RecoveryTests(unittest.TestCase):
    def test_mountinfo_escapes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "mountinfo"
            p.write_text("11 8 0:80 /a\\040b /view ro,nosuid - fuse.rar2fs rar2fs rw\n")
            rows = r.mount_table(p)
            self.assertEqual(rows[0]["root"], "/a b")
            self.assertEqual(rows[0]["dev"], "0:80")

    def test_stacked_mount_held(self):
        host = dict(target="/view", type="fuse.rar2fs", source="rar2fs")
        with self.assertRaises(r.Held):
            r.mount_exact([host, host], "/view", "fuse.rar2fs", "rar2fs")

    def test_bind_identity(self):
        host = dict(dev="0:80", type="fuse.rar2fs", source="rar2fs")
        view = dict(host, target="/media", root="/a", opts=["ro"])
        r.verify_binding(host, view, "/a")
        for overrides in ({"dev": "0:81"}, {"root": "/"}, {"opts": ["rw"]},
                          {"type": "ext4"}, {"source": "other"}):
            with self.assertRaises(r.Held):
                r.verify_binding(host, dict(view, **overrides), "/a")

    def test_external_exit_requires_restart_counter_and_identity(self):
        obj = recovery()
        obj.verify_consumer = Mock(side_effect=[container(1), container(1), container(2), container(2)])
        def wait(label, fn, seconds):
            self.assertIsNone(fn())
            self.assertIsNone(fn())
            return fn()
        with patch.object(r, "command") as cmd, patch.object(r, "wait_for", side_effect=wait), \
             patch.object(r, "unit", side_effect=["0", "0", "1"]):
            obj.external_exit("a")
        cmd.assert_called_once_with("docker", "kill", "--signal", "TERM", "a")

    def test_producer_restart_order(self):
        obj = recovery()
        obj.verify_sources = Mock()
        obj.refuse_unreviewed_consumers = Mock()
        obj.verify_producer = Mock(side_effect=[container(1), container(2)])
        obj.verify_consumer = Mock(return_value=container(3))
        with patch.object(r, "inspect", return_value=container(0, False)), \
             patch.object(r, "command") as cmd, patch.object(r, "wait_for", side_effect=lambda label, fn, seconds: fn()):
            obj.controlled_restart()
        self.assertEqual([x.args for x in cmd.call_args_list],
                         [("systemctl", "stop", "a.service", "b.service"),
                          ("docker", "restart", "--timeout", "30", "producer"),
                          ("systemctl", "start", "a.service", "b.service")])

    def test_producer_restart_blocked_if_consumer_running(self):
        obj = recovery()
        obj.verify_sources = Mock()
        obj.refuse_unreviewed_consumers = Mock()
        obj.verify_producer = Mock(return_value=container(1))
        with patch.object(r, "inspect", return_value=container(1)), patch.object(r, "command") as cmd:
            with self.assertRaises(r.Held):
                obj.controlled_restart()
        cmd.assert_called_once_with("systemctl", "stop", "a.service", "b.service", timeout=120)

    def test_unknown_consumer_overlap_held(self):
        obj = recovery()
        bind = {"Type":"bind", "Source":"/mnt/view/subpath"}
        with patch.object(r, "command", return_value="a\nb\nproducer\nother"), \
             patch.object(r, "inspect", return_value={"binds":[bind]}):
            with self.assertRaises(r.Held):
                obj.refuse_unreviewed_consumers()

if __name__ == "__main__":
    unittest.main()
