#!/usr/bin/env python3
"""Root-owned, outbound-only Telegram notification transport for local service jobs."""

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile


class NotifyError(RuntimeError):
    """Safe diagnostic: never includes credentials, recipient IDs, or API responses."""


def private_dir(directory):
    st = directory.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise NotifyError("configuration directory must be private and owned by the caller")


def read_private(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                raise NotifyError("credential file must be a private regular file owned by the caller")
            raw = f.read(limit + 1)
        if len(raw) > limit:
            raise NotifyError("credential file too large")
        return raw.decode("ascii").strip()
    except (OSError, UnicodeError):
        raise NotifyError("could not load private credential file") from None


def load_token(directory):
    private_dir(directory)
    token = read_private(directory / "telegram.token", 256)
    if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,128}", token):
        raise NotifyError("bot token format invalid")
    return token


def load_chat(directory):
    private_dir(directory)
    value = read_private(directory / "telegram.chat-id", 32)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise NotifyError("paired private chat ID invalid")
    return int(value)


def request(token, method, params):
    # Fixed endpoint, TLS verification, no redirects/proxies, no secret-bearing CLI args.
    if method not in ("getUpdates", "sendMessage"):
        raise NotifyError("unsupported transport action")
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=8)
    try:
        payload = json.dumps(params).encode("utf-8")
        conn.request("POST", f"/bot{token}/{method}", body=payload,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise NotifyError(f"Telegram HTTP status {response.status}")
        raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise NotifyError("Telegram response exceeds limit")
        obj = json.loads(raw)
        if not isinstance(obj, dict) or obj.get("ok") is not True or "result" not in obj:
            raise NotifyError("Telegram rejected request or returned invalid data")
        return obj["result"]
    except (OSError, http.client.HTTPException, ValueError):
        raise NotifyError("Telegram request failed or response was invalid") from None
    finally:
        conn.close()


def send(token, chat, source, level, message):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", source):
        raise NotifyError("source label invalid")
    if level not in ("info", "warning", "error", "recovery"):
        raise NotifyError("severity invalid")
    if not isinstance(chat, int) or isinstance(chat, bool) or chat <= 0:
        raise NotifyError("paired private chat ID invalid")
    if not message.strip() or len(message) > 1200 or any(ord(c) < 32 and c != "\n" for c in message):
        raise NotifyError("notification text invalid or too long")
    text = f"{source} — {level.upper()}\n{message}"
    result = request(token, "sendMessage", {
        "chat_id": chat, "text": text,
        "link_preview_options": {"is_disabled": True},
    })
    if not isinstance(result, dict) or not isinstance(result.get("message_id"), int):
        raise NotifyError("Telegram did not confirm delivery")
    return True


def matching_chat(updates, challenge):
    matches = set()
    for update in updates:
        if not isinstance(update, dict):
            continue
        msg = update.get("message")
        if not isinstance(msg, dict) or msg.get("text") != challenge:
            continue
        chat = msg.get("chat")
        sender = msg.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            continue
        cid = chat.get("id")
        if (chat.get("type") == "private" and type(cid) is int and cid > 0
                and sender.get("id") == cid and not sender.get("is_bot", False)):
            matches.add(cid)
    if len(matches) > 1:
        raise NotifyError("pairing challenge matched multiple private recipients")
    return next(iter(matches), None)


def find_chat(token, challenge):
    # No listener or webhook: one short-lived enrollment, at most four short polls.
    offset = None
    for _ in range(4):
        args = {"limit": 100, "timeout": 3, "allowed_updates": ["message"]}
        if offset is not None:
            args["offset"] = offset
        updates = request(token, "getUpdates", args)
        if not isinstance(updates, list):
            raise NotifyError("invalid Telegram update list")
        cid = matching_chat(updates, challenge)
        if cid is not None:
            return cid
        if not updates:
            continue
        ids = [u.get("update_id") for u in updates if isinstance(u, dict)]
        if not ids or any(type(i) is not int for i in ids):
            raise NotifyError("invalid Telegram update identifiers")
        offset = max(ids) + 1
    raise NotifyError("pairing code not found in private bot conversation; rerun pairing")


def save_chat(directory, cid):
    # Atomic, no overwrite even if another enrollment races.
    path = directory / "telegram.chat-id"
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".pair-", dir=directory)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(str(cid) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp_name, path)
    except OSError:
        raise NotifyError("could not save recipient; existing recipient was not overwritten") from None
    finally:
        if tmp_name is not None:
            os.unlink(tmp_name)


def pair(directory, token, source):
    path = directory / "telegram.chat-id"
    if path.exists() or path.is_symlink():
        raise NotifyError("recipient already configured; refusing to overwrite")
    if not sys.stdin.isatty():
        raise NotifyError("pairing requires an interactive terminal")
    # Subscribe before generating the challenge: Telegram retains allowed_updates
    # from prior calls; changing it does not retroactively restore omitted events.
    request(token, "getUpdates", {"limit": 1, "timeout": 0, "allowed_updates": ["message"]})
    challenge = "PAIR-" + secrets.token_hex(8).upper()
    print("Send this exact code as a message in your private bot chat:", flush=True)
    print(challenge, flush=True)
    input("Press Enter after sending it: ")
    cid = find_chat(token, challenge)
    send(token, cid, source, "info", "Notification channel paired successfully.")
    save_chat(directory, cid)
    print("PAIRING PASS: test message accepted by Telegram; private recipient saved.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    p = commands.add_parser("pair", help="pair a dedicated, previously unconfigured bot")
    p.add_argument("--source", required=True)
    p = commands.add_parser("send", help="send to the paired private recipient")
    p.add_argument("--source", required=True)
    p.add_argument("--level", required=True, choices=["info", "warning", "error", "recovery"])
    p.add_argument("message")
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise NotifyError("run as root to access protected credentials")
        token = load_token(args.config_dir)
        if args.action == "pair":
            pair(args.config_dir, token, args.source)
        else:
            send(token, load_chat(args.config_dir), args.source, args.level, args.message)
            print("NOTIFICATION ACCEPTED")
    except (NotifyError, OSError, EOFError, KeyboardInterrupt) as e:
        print(f"NOTIFICATION HELD: {e if isinstance(e, NotifyError) else 'operation interrupted or failed'}",
              file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
