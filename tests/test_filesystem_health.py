import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

path = Path(__file__).with_name("filesystem_health.py")
if not path.exists():
    path = Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration/filesystem_health.py"
spec = importlib.util.spec_from_file_location("filesystem_health", path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

CONFIG = {
    "nfs": [["/srv", "host:/export"]],
    "fuse": [["/mnt/view", "fuse.rar2fs", "rar2fs"]],
    "containers": [["reader", None, "unless-stopped", True],
                   ["consumer", "consumer.service", "no", False]],
    "bindings": [["reader", "/output", "/mnt/view", "/", False, True],
                 ["consumer", "/media", "/mnt/view", "/library", True, False]],
    "failure_threshold": 2, "restart_window_seconds": 600,
    "restart_limit": 3, "retry_seconds": 300,
    "notify_command": ["notify"],
}
HOST = """10 1 0:20 / /srv rw - autofs systemd-1 rw
11 10 0:21 / /srv rw - nfs4 host:/export rw
12 1 0:80 / /mnt/view rw - fuse.rar2fs rar2fs rw
"""
PRODUCER = """20 1 8:2 /mnt/view /output rw - ext4 /dev/x rw
21 20 0:80 / /output rw - fuse.rar2fs rar2fs rw
"""
CONSUMER = "30 1 0:80 /library /media ro - fuse.rar2fs rar2fs rw\n"


def container(name):
    is_reader = name == "reader"
    return {"id": name, "state": {"Running": True, "Pid": 10 if is_reader else 20,
            "StartedAt": "1", "Health": {"Status": "healthy"}},
            "restarts": 0, "policy": "unless-stopped" if is_reader else "no"}


class MonitorTests(unittest.TestCase):
    def collect(self, consumer=CONSUMER, host=HOST):
        def read(p):
            location = str(p)
            if location == "/proc/self/mountinfo":
                return host
            return PRODUCER if location == "/proc/10/mountinfo" else consumer
        with patch.object(Path, "read_text", read), patch.object(m, "container", side_effect=container), \
             patch.object(m, "service", return_value={"LoadState": "loaded", "ActiveState": "active"}):
            return m.collect(CONFIG)

    def test_exact_good_topology(self):
        issues, starts, unknown = self.collect()
        self.assertEqual(issues, {})
        self.assertEqual(unknown, set())
        self.assertEqual(set(starts), {"reader", "consumer"})

    def test_running_consumer_stale(self):
        issues, _, _ = self.collect(CONSUMER.replace("0:80", "0:79"))
        self.assertEqual(issues, {"consumer /media": "stale or wrong mount identity"})

    def test_running_consumer_writable(self):
        issues, _, _ = self.collect(CONSUMER.replace(" ro ", " rw "))
        self.assertIn("not read-only", issues["consumer /media"])

    def test_missing_host_mount(self):
        issues, _, unknown = self.collect(host=HOST.splitlines()[0] + "\n")
        self.assertIn("NFS /srv", issues)
        self.assertIn("FUSE /mnt/view", issues)
        self.assertIn("consumer /media", unknown)

    def test_debounce_recovery_and_retry(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            send = Mock(side_effect=[False, True, True])
            def tick(t, issues, unknown=()):
                return m.run_once(CONFIG, p, issues, {}, t, "boot", send, unknown)
            tick(0, {})
            tick(60, {"bind": "stale"})
            send.assert_not_called()
            tick(120, {"bind": "stale"})
            self.assertEqual(send.call_count, 1)
            tick(180, {"bind": "stale"})
            self.assertEqual(send.call_count, 1)
            tick(420, {"bind": "stale"})
            self.assertEqual(send.call_count, 2)
            tick(480, {}, {"bind"})
            self.assertEqual(send.call_count, 2)
            state = tick(540, {})
            self.assertEqual(send.call_count, 3)
            self.assertEqual(send.call_args.args[0], "recovery")
            self.assertEqual(state["stable"], {})
            self.assertEqual(state["announced"], {})

    def test_transient_no_alert(self):
        s = {}
        m.transition(s, {"bind": "stale"}, 2)
        m.transition(s, {}, 2)
        self.assertEqual(s["stable"], {})
        self.assertIsNone(m.message(s["stable"], {}))

    def test_restart_counts_and_boot_reset(self):
        state = {}
        self.assertFalse(m.restart_issues(state, {"a": ["id", "1", 10]}, 0, "boot", 600, 3))
        self.assertFalse(m.restart_issues(state, {"a": ["id", "2", 12]}, 60, "boot", 600, 3))
        self.assertTrue(m.restart_issues(state, {"a": ["new", "3", 0]}, 120, "boot", 600, 3))
        self.assertFalse(m.restart_issues(state, {"a": ["id", "4", 15]}, 180, "newboot", 600, 3))

    def test_failure_overflow_bounded(self):
        msg = m.message({f"check{i}": "x"*80 for i in range(50)}, {})
        self.assertLessEqual(len(msg[1]), 1200)

    def test_dispatch_no_secret_dump(self):
        with patch.object(m.subprocess, "run", return_value=Mock(returncode=1)) as run:
            self.assertFalse(m.dispatch(CONFIG, "warning", "test"))
            self.assertEqual(run.call_args.args[0], ["notify", "--level", "warning", "test"])

    def test_live_transport_simulation_calls_two_events(self):
        with patch.object(m, "dispatch", return_value=True) as send, patch.object(m.time, "sleep"):
            m.test_notifications(CONFIG)
            self.assertEqual(send.call_count, 2)
            self.assertEqual([x.args[1] for x in send.call_args_list], ["warning", "recovery"])
            self.assertTrue(all("SYNTHETIC TEST" in x.args[2] for x in send.call_args_list))

    def test_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cfg.json"
            p.write_text(json.dumps(CONFIG))
            self.assertEqual(m.config_load(p), CONFIG)
            p.write_text(json.dumps(dict(CONFIG, failure_threshold=0)))
            with self.assertRaises(m.CheckError):
                m.config_load(p)

if __name__ == "__main__":
    unittest.main()
