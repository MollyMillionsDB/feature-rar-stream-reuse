import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

path = Path(__file__).with_name("telegram_notify.py")
if not path.exists():
    path = Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration/telegram_notify.py"
spec = importlib.util.spec_from_file_location("telegram_notify", path)
n = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n)
TOKEN = "123456:" + "a" * 32


def update(cid, code, kind="private", sender=None):
    return {"update_id": 1, "message": {"text": code,
            "chat": {"type": kind, "id": cid}, "from": {"id": cid if sender is None else sender}}}


class NotifyTests(unittest.TestCase):
    def test_exact_private_challenge(self):
        rows = [update(5, "old"), update(6, "code", "group"), update(7, "code", sender=8),
                update(9, "code")]
        self.assertEqual(n.matching_chat(rows, "code"), 9)

    def test_ambiguous_refused(self):
        with self.assertRaises(n.NotifyError):
            n.matching_chat([update(1, "code"), update(2, "code")], "code")

    def test_missing_refused(self):
        with patch.object(n, "request", return_value=[update(1, "wrong")]):
            with self.assertRaises(n.NotifyError):
                n.find_chat(TOKEN, "code")

    def test_delayed_update_and_explicit_subscription(self):
        with patch.object(n, "request", side_effect=[[], [update(9, "code")]]) as request:
            self.assertEqual(n.find_chat(TOKEN, "code"), 9)
            self.assertEqual(request.call_args.args[2]["allowed_updates"], ["message"])
            self.assertEqual(request.call_args.args[2]["timeout"], 3)

    def test_pair_subscribes_before_displaying_code(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            order = []
            with patch.object(n.sys.stdin, "isatty", return_value=True), \
                 patch.object(n, "request", side_effect=lambda *a: order.append("subscribe") or []), \
                 patch("builtins.input", side_effect=lambda *a: order.append("input")), \
                 patch.object(n, "find_chat", return_value=1234), \
                 patch.object(n, "send", return_value=True):
                n.pair(root, TOKEN, "test")
            self.assertEqual(order, ["subscribe", "input"])
            self.assertEqual(n.load_chat(root), 1234)

    def test_private_token_and_recipient(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            f = root / "telegram.token"
            f.write_text(TOKEN + "\n")
            f.chmod(0o600)
            self.assertEqual(n.load_token(root), TOKEN)
            n.save_chat(root, 1234)
            self.assertEqual(n.load_chat(root), 1234)
            with self.assertRaises(n.NotifyError):
                n.save_chat(root, 5678)
            self.assertEqual(n.load_chat(root), 1234)
            f.chmod(0o644)
            with self.assertRaises(n.NotifyError):
                n.load_token(root)

    def test_symlink_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            orig = root / "original"
            orig.write_text(TOKEN)
            orig.chmod(0o600)
            (root / "telegram.token").symlink_to(orig)
            with self.assertRaises(n.NotifyError):
                n.load_token(root)

    def test_message_uses_paired_recipient_and_plain_text(self):
        with patch.object(n, "request", return_value={"message_id": 3}) as request:
            self.assertTrue(n.send(TOKEN, 1234, "test", "warning", "synthetic alert"))
            args = request.call_args.args
            self.assertEqual(args[1], "sendMessage")
            self.assertEqual(args[2]["chat_id"], 1234)
            self.assertNotIn("parse_mode", args[2])

    def test_no_delivery_confirmation(self):
        with patch.object(n, "request", return_value={}):
            with self.assertRaises(n.NotifyError):
                n.send(TOKEN, 1234, "test", "info", "fixture")

    def test_http_status_redaction(self):
        conn = Mock()
        conn.getresponse.return_value.status = 302
        with patch.object(n.http.client, "HTTPSConnection", return_value=conn) as https:
            with self.assertRaisesRegex(n.NotifyError, "HTTP status 302") as error:
                n.request(TOKEN, "sendMessage", {})
            self.assertNotIn(TOKEN, str(error.exception))
            https.assert_called_once_with("api.telegram.org", timeout=8)

    def test_api_error_does_not_expose_response(self):
        conn = Mock()
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({"ok": False, "description": TOKEN}).encode()
        with patch.object(n.http.client, "HTTPSConnection", return_value=conn):
            with self.assertRaises(n.NotifyError) as error:
                n.request(TOKEN, "sendMessage", {})
            self.assertNotIn(TOKEN, str(error.exception))

if __name__ == "__main__":
    unittest.main()
