"""Recovery and rollback use generated fixtures only."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/tests"))

import publish as p
import reconcile as r
from test_RarStreamReuseReal import real_archives, real_tools  # noqa: F401

from test_rar_stream_integration import linked_release


@pytest.fixture
def environment(tmp_path, real_archives):  # noqa: F811
    games = tmp_path / "games"
    games.mkdir()
    updates = tmp_path / "updates"
    updates.mkdir()
    server = tmp_path / "server"
    server.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    for part in p.RESERVED:
        (server / part).mkdir()
    legacy = server / "existing"
    legacy.mkdir()
    (legacy / "payload.bin").write_bytes(b"legacy payload")
    source = linked_release(real_archives, "rar4-solid-old-m1", games / "recovery")
    (source / "notes.nfo").write_text("synthetic metadata")
    (server / "recovery" / "nested").mkdir(parents=True)
    return server, stage, [games, updates], source


def test_recover_complete_archive_and_finalize(environment, real_tools):  # noqa: F811
    server, stage, sources, source = environment
    manifest = r.plan(server, stage, sources)
    assert [row["kind"] for row in manifest["rows"]] == ["existing", "recover"]
    assert [row["route"] for row in manifest["rows"]] == ["stored", "compressed"]
    # real_tools configures the test's native executable; match installer invocation.
    import subprocess

    original = subprocess.run
    native = os.environ.get("RAR_STREAM_REAL_UNRAR", "unrar")
    with patch.object(r.subprocess, "run", side_effect=lambda cmd, **kw: original([native, *cmd[1:]], **kw)):
        verified = r.verify(manifest, server, stage, sources)
    r.apply(verified, server, stage, sources, False)
    assert p.file_map(p.snapshot(server / "compressed" / source.name)) == p.file_map(p.snapshot(source))
    assert (server / "recovery" / "nested").is_dir()
    r.finalize(verified, server, stage, sources)
    assert not (server / "recovery").exists()
    assert (server / "uncompressed" / "existing").is_dir()
    assert source.is_dir()


def test_rollback_preserves_recovered_links(environment):
    server, stage, sources, source = environment
    manifest = dict(r.plan(server, stage, sources), verified=True)
    before = p.snapshot(source)
    r.apply(manifest, server, stage, sources, False)
    r.rollback(manifest, server, stage, sources, False)
    assert (server / "existing").is_dir()
    assert (server / "recovery" / "nested").is_dir()
    assert p.file_map(p.snapshot(stage / "rollback-recovered" / source.name)) == p.file_map(before)
    assert p.snapshot(source) == before
    r.rollback(manifest, server, stage, sources, False)


def test_refuse_unverified_or_changed_source(environment):
    server, stage, sources, source = environment
    manifest = r.plan(server, stage, sources)
    with pytest.raises(p.HoldError, match="verified manifest"):
        r.apply(manifest, server, stage, sources, False)
    (source / "late.txt").write_text("changed")
    with pytest.raises(p.HoldError, match="identity changed"):
        r.apply(dict(manifest, verified=True), server, stage, sources, False)
    assert (server / "existing").exists()


def test_refuse_plain_unverified_payload(environment):
    server, stage, sources, source = environment
    (source / "unverified.bin").write_bytes(b"unknown")
    manifest = r.plan(server, stage, sources)
    with pytest.raises(p.HoldError, match="independent integrity proof"):
        r.verify(manifest, server, stage, sources)


def test_rollback_refuses_new_publications(environment):
    server, stage, sources, _ = environment
    manifest = dict(r.plan(server, stage, sources), verified=True)
    r.apply(manifest, server, stage, sources, False)
    (server / "uncompressed" / "late").mkdir()
    with pytest.raises(p.HoldError, match="new/unreviewed"):
        r.rollback(manifest, server, stage, sources, False)


def test_explicit_legacy_exclusions_preserved(tmp_path):
    server, stage, games, updates = [tmp_path / name for name in ("server", "stage", "games", "updates")]
    for path in (server, stage, games, updates):
        path.mkdir()
    for part in p.RESERVED:
        (server / part).mkdir()
    collection = server / "partial collection"
    collection.mkdir()
    incomplete = collection / "payload.bin.part"
    incomplete.write_bytes(b"partial")
    ready = server / "ready"
    ready.mkdir()
    (ready / "payload.bin").write_bytes(b"complete")
    sources = [games, updates]
    original = r.plan(server, stage, sources)
    assert any(row["route"] == "hold" for row in original["rows"])
    manifest = r.plan(server, stage, sources, [collection.name])
    assert manifest["excluded"] == [collection.name]
    assert [row["name"] for row in manifest["rows"]] == ["ready"]
    # Changes inside the excluded group cannot invalidate the in-scope plan.
    incomplete.write_bytes(b"still partial")
    untouched = p.snapshot(collection)
    verified = r.verify(manifest, server, stage, sources)
    r.apply(verified, server, stage, sources, False)
    assert p.snapshot(collection) == untouched
    r.rollback(verified, server, stage, sources, False)
    assert p.snapshot(collection) == untouched
    r.apply(verified, server, stage, sources, False)
    r.finalize(verified, server, stage, sources)
    assert p.snapshot(collection) == untouched
    assert (server / "uncompressed" / "ready" / "payload.bin").read_bytes() == b"complete"


@pytest.mark.parametrize("names", [["../outside"], ["compressed"], ["duplicate", "duplicate"], ["missing"]])
def test_exclusion_rejects_bad_names(tmp_path, names):
    server = tmp_path / "server"
    server.mkdir()
    with pytest.raises((p.HoldError, OSError, RuntimeError)):
        r.plan(server, tmp_path / "stage", [], names)


def test_verified_identity_check_does_not_reopen_archives(environment):
    server, stage, sources, source = environment
    manifest = dict(r.plan(server, stage, sources), verified=True)
    with patch.object(r, "classify", side_effect=AssertionError("archive reopened")):
        r.unchanged(manifest, server, stage, sources)
        (source / "late.txt").write_text("changed")
        with pytest.raises(p.HoldError, match="identity changed"):
            r.unchanged(manifest, server, stage, sources)


def test_verified_identity_check_rejects_ambiguous_recovery_source(tmp_path):
    server, stage, games, updates = [tmp_path / name for name in ("server", "stage", "games", "updates")]
    for path in (server, stage, games, updates):
        path.mkdir()
    (server / "recovery").mkdir()
    (games / "recovery").mkdir()
    (games / "recovery" / "payload.bin").write_bytes(b"fixture")
    manifest = dict(r.plan(server, stage, [games, updates]), verified=True)
    (updates / "recovery").mkdir()
    with pytest.raises(p.HoldError, match="source identity changed"):
        r.unchanged(manifest, server, stage, [games, updates])
