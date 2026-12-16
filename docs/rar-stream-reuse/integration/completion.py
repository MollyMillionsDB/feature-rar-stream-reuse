"""Validate the exact completed torrent's files before the publication hook.

Uses only the local Transmission RPC endpoint. Selection or missing records
are a hold, not a reason to infer completion from file sizes.
"""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from route import HoldError


def query(url, torrent):
    headers = {"Content-Type": "application/json"}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def rpc(payload):
        for _ in range(3):
            request = urllib.request.Request(
                url, data=json.dumps(payload).encode(), headers=headers
            )
            try:
                with opener.open(request, timeout=15) as result:
                    return json.load(result)
            except urllib.error.HTTPError as error:
                if error.code == 409 and error.headers.get("X-Transmission-Session-Id"):
                    headers["X-Transmission-Session-Id"] = error.headers[
                        "X-Transmission-Session-Id"
                    ]
                    continue
                raise HoldError(f"completion RPC HTTP error {error.code}") from error
        raise HoldError("completion RPC session negotiation failed")

    old = rpc(
        {
            "method": "torrent-get",
            "arguments": {
                "ids": [torrent],
                "fields": ["id", "name", "downloadDir", "files", "fileStats"],
            },
        }
    )
    if old.get("result") == "success":
        return old["arguments"]["torrents"]
    new = rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "torrent_get",
            "params": {
                "ids": [torrent],
                "fields": ["id", "name", "download_dir", "files", "file_stats"],
            },
        }
    )
    if "error" in new:
        raise HoldError("completion RPC rejected torrent query")
    return new["result"]["torrents"]


def confirm_records(source, tree, torrents):
    if len(torrents) != 1:
        raise HoldError("exact completed torrent not found")
    torrent = torrents[0]
    directory = torrent.get("downloadDir", torrent.get("download_dir"))
    stats = torrent.get("fileStats", torrent.get("file_stats"))
    if not directory or stats is None or len(stats) != len(torrent["files"]):
        raise HoldError("incomplete RPC file list")
    if tree["."][0] == "file":
        actual = {source: tree["."][3]}
    else:
        actual = {
            source / name: data[3] for name, data in tree.items() if data[0] == "file"
        }
    expected = {}
    for item, info in zip(torrent["files"], stats):
        relative = Path(item["name"])
        if relative.is_absolute() or ".." in relative.parts:
            raise HoldError("invalid RPC file path")
        path = Path(directory) / relative
        length = item["length"]
        completed = item.get("bytesCompleted", item.get("bytes_completed"))
        if not info["wanted"] or completed != length:
            raise HoldError("torrent has unselected or incomplete files")
        if path in expected:
            raise HoldError("duplicate RPC file path")
        expected[path] = length
    if not actual or actual != expected:
        raise HoldError("on-disk source differs from exact completed torrent file list")


def confirm(source, tree, url):
    torrent = os.environ.get("TR_TORRENT_HASH")
    if not torrent:
        value = os.environ.get("TR_TORRENT_ID", "")
        if not value.isdigit():
            raise HoldError("completion event has no torrent identity")
        torrent = int(value)
    try:
        confirm_records(source, tree, query(url, torrent))
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise HoldError(f"completion verification failed: {error}") from error
