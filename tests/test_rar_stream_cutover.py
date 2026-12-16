"""Local installer unit tests; do not invoke host Docker/systemd or NFS."""

import copy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration"))

import completion
import cutover as c
from route import HoldError


def test_compose_replacement():
    baseline = """services:
  consumer:
    environment:
      - PRIVATE=retain
    volumes:
#      - /old:/library
      - type: bind
        source: /stored/server
        target: /library
        bind:
          create_host_path: false

      - type: bind
        source: /local/config
        target: /config
        bind:
          create_host_path: false
"""
    binds = [
        (Path("/stored/server/uncompressed"), "/library/uncompressed"),
        (Path("/views/switch-compressed"), "/library/compressed"),
    ]
    new = c.compose_block(baseline, Path("/stored/server"), "/library", binds)
    assert 'source: "/stored/server/uncompressed"' in new
    assert 'target: "/library/compressed"' in new
    assert new.count("read_only: true") == 2
    assert "PRIVATE=retain" in new
    assert "#      - /old:/library" in new
    assert "source: /local/config\n        target: /config" in new
    with pytest.raises(c.Held, match="unique"):
        c.compose_block(baseline, Path("/wrong"), "/library", binds)


def test_validate_compose_unrelated_changes():
    base = {
        "services": {
            "consumer": {
                "environment": {"a": "b"},
                "volumes": [
                    {"type": "bind", "source": "/stored/server", "target": "/library"},
                    {"type": "bind", "source": "/local/config", "target": "/config"},
                ],
            }
        }
    }
    after = copy.deepcopy(base)
    binds = [
        (Path("/stored/server/uncompressed"), "/library/uncompressed"),
        (Path("/views/switch-compressed"), "/library/compressed"),
    ]
    after["services"]["consumer"]["volumes"][0:1] = [
        {"type": "bind", "source": str(src), "target": dst, "read_only": True, "bind": {"create_host_path": False}}
        for src, dst in binds
    ]
    c.validate_compose(base, after, "consumer", Path("/stored/server"), "/library", binds)
    after["services"]["consumer"]["environment"]["a"] = "changed"
    with pytest.raises(c.Held, match="unrelated"):
        c.validate_compose(base, after, "consumer", Path("/stored/server"), "/library", binds)


def test_mountinfo_guard():
    info = "100 99 0:44 / /library/compressed ro,nosuid shared:8 - fuse rar-stream-reuse rw,user_id=1000\n"
    assert c.mount_entries("/library/compressed", info) == [("fuse", "rar-stream-reuse", ["ro", "nosuid"])]
    assert not c.mount_entries("/wrong", info)


def test_completion_exact_files():
    source = Path("/downloads/games/release")
    tree = {".": ["dir", 1, 2, 0o775], "fixture.rar": ["file", 1, 3, 200, 0, 0o644]}
    r = {
        "downloadDir": "/downloads/games",
        "files": [{"name": "release/fixture.rar", "length": 200, "bytesCompleted": 200}],
        "fileStats": [{"wanted": True}],
    }
    completion.confirm_records(source, tree, [r])
    r["fileStats"][0]["wanted"] = False
    with pytest.raises(HoldError, match="unselected"):
        completion.confirm_records(source, tree, [r])
    r["fileStats"][0]["wanted"] = True
    tree["extra.bin"] = ["file", 1, 4, 0, 0, 0o644]
    with pytest.raises(HoldError, match="differs"):
        completion.confirm_records(source, tree, [r])


def test_completion_single_file_and_modern_rpc():
    source = Path("/downloads/games/file.bin")
    tree = {".": ["file", 1, 1, 123, 0, 0o644]}
    record = {
        "download_dir": "/downloads/games",
        "files": [{"name": "file.bin", "length": 123, "bytes_completed": 123}],
        "file_stats": [{"wanted": True}],
    }
    completion.confirm_records(source, tree, [record])
    record["files"][0]["bytes_completed"] = 122
    with pytest.raises(HoldError, match="incomplete"):
        completion.confirm_records(source, tree, [record])


def test_config_drift_prevents_stop(tmp_path):
    obj = Mock()
    obj.compose = tmp_path / "compose"
    obj.hook = tmp_path / "hook"
    obj.manifest = tmp_path / "manifest"
    obj.state = tmp_path / "state.json"
    for p in (obj.compose, obj.hook, obj.manifest):
        p.write_text("test")
    c.write_json(
        obj.state, {"compose_hash": "wrong", "hook_hash": c.sha(obj.hook), "manifest_hash": c.sha(obj.manifest)}
    )
    with pytest.raises(c.Held, match="changed"):
        c.Installation.apply(obj)
    obj.stop_clients.assert_not_called()


def test_manifest_change_before_backup_invokes_rollback(tmp_path):
    obj = Mock()
    obj.compose = tmp_path / "compose"
    obj.hook = tmp_path / "hook"
    obj.manifest = tmp_path / "manifest"
    obj.state = tmp_path / "state.json"
    for p in (obj.compose, obj.hook, obj.manifest):
        p.write_text("test")
    c.write_json(
        obj.state,
        {"compose_hash": c.sha(obj.compose), "hook_hash": c.sha(obj.hook), "manifest_hash": c.sha(obj.manifest)},
    )
    obj.reconcile.side_effect = subprocess.CalledProcessError(2, ["test"])
    with pytest.raises(subprocess.CalledProcessError):
        c.Installation.apply(obj)
    obj.stop_clients.assert_called_once()
    obj.reconcile.assert_called_once_with("check", obj.manifest)
    obj.backup.assert_not_called()
    obj.create_hook.assert_not_called()
    obj.rollback.assert_called_once()


def test_plain_sfv(tmp_path):
    import zlib

    from reconcile import verify_plain_payloads

    payload = b"synthetic"
    (tmp_path / "plain.bin").write_bytes(payload)
    (tmp_path / "checksums.sfv").write_text(f"plain.bin {zlib.crc32(payload):08X}\n")
    verify_plain_payloads(tmp_path, {"plain.bin", "checksums.sfv"}, set())
    (tmp_path / "plain.bin").write_bytes(b"changed")
    with pytest.raises(HoldError, match="checksum mismatch"):
        verify_plain_payloads(tmp_path, {"plain.bin", "checksums.sfv"}, set())
