"""Publication, routing and rollback with generated data only."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "docs/rar-stream-reuse/integration")
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/tests"))

import publish as p
from test_RarStreamReuseReal import real_archives, real_tools  # noqa: F401

from test_rar_stream_integration import linked_release


@pytest.fixture
def tree(tmp_path):
    base = tmp_path / "downloads"
    base.mkdir()
    games = base / "games"
    games.mkdir()
    server = base / "server"
    server.mkdir()
    for part in p.RESERVED:
        (server / part).mkdir()
    stage = base / "stage"
    stage.mkdir()
    return games, server, stage, p.layout(server, stage)


def test_single_file(tree):
    games, _, stage, roots = tree
    file = games / "release.bin"
    file.write_bytes(b"fixture")
    before = p.snapshot(file)
    result = p.publish(file, roots, stage)
    target = roots["stored"] / "release" / file.name
    assert target.exists()
    assert p.snapshot(target) == p.snapshot(file) == before
    assert result["action"] == "published"
    assert p.publish(file, roots, stage)["action"] == "unchanged"
    assert file.stat().st_nlink == 2
    assert not list(stage.iterdir())


@pytest.mark.parametrize(
    ("case", "route"),
    [
        ("rar4-solid-old-m1", "compressed"),
        ("rar5-multi-m2", "compressed"),
        ("rar4-stored-multi", "stored"),
        ("rar5-stored-multi", "stored"),
    ],
)
def test_real_routes(tree, real_archives, case, route):  # noqa: F811
    games, _, stage, roots = tree
    source = linked_release(real_archives, case, games / "release")
    (source / "ordinary.txt").write_text("extra")
    before = p.file_map(p.snapshot(source))
    assert p.publish(source, roots, stage)["route"] == route
    assert p.file_map(p.snapshot(roots[route] / "release")) == before
    assert p.publish(source, roots, stage)["action"] == "unchanged"
    assert not (
        roots["stored" if route == "compressed" else "compressed"] / "release"
    ).exists()


def test_hold_and_collision(tree):
    games, _, stage, roots = tree
    bad = games / "bad.rar"
    bad.write_bytes(b"not rar")
    with pytest.raises(p.HoldError):
        p.publish(bad, roots, stage)
    assert not list(roots["stored"].iterdir())
    assert not list(roots["compressed"].iterdir())
    source = games / "release"
    source.mkdir()
    file = source / "payload"
    file.write_bytes(b"source")
    wrong = roots["compressed"] / source.name
    wrong.mkdir()
    with pytest.raises(p.HoldError, match="other route"):
        p.publish(source, roots, stage)
    wrong.rmdir()
    existing = roots["stored"] / source.name
    existing.mkdir()
    (existing / "payload").write_bytes(b"unrelated")
    with pytest.raises(p.HoldError, match="collision"):
        p.publish(source, roots, stage)
    assert (existing / "payload").read_bytes() == b"unrelated"
    assert not list(stage.iterdir())


def test_failed_link_cleans_stage(tree):
    games, _, stage, roots = tree
    file = games / "payload"
    file.write_bytes(b"data")
    with (
        patch.object(p.os, "link", side_effect=OSError("test failure")),
        pytest.raises(OSError, match="test failure"),
    ):
        p.publish(file, roots, stage)
    assert file.read_bytes() == b"data"
    assert not list(stage.iterdir())
    assert not list(roots["stored"].iterdir())


def test_migration_and_rollback(tree, real_archives):  # noqa: F811
    games, server, stage, roots = tree
    release = linked_release(
        real_archives, "rar4-solid-old-m1", games / "compressed release"
    )
    legacy = server / release.name
    legacy.mkdir()
    for file in release.iterdir():
        os.link(file, legacy / file.name)
    before = p.snapshot(legacy)
    plain = server / "plain"
    plain.mkdir()
    (plain / "file").write_bytes(b"plain")
    plan = p.make_plan(server, stage)
    assert [row["route"] for row in plan["rows"]] == ["compressed", "stored"]
    p.migrate(plan, server, stage)
    assert p.snapshot(roots["compressed"] / release.name) == before
    assert not legacy.exists()
    assert (roots["stored"] / "plain").is_dir()
    assert p.file_map(p.snapshot(release)) == p.file_map(before)
    p.migrate(plan, server, stage, reverse=True)
    assert p.snapshot(legacy) == before
    assert (server / "plain").is_dir()
    p.migrate(plan, server, stage, reverse=True)


def test_changed_manifest_refuses_all_moves(tree):
    _, server, stage, roots = tree
    a = server / "a"
    a.write_bytes(b"a")
    b = server / "b"
    b.write_bytes(b"b")
    plan = p.make_plan(server, stage)
    b.write_bytes(b"changed")
    with pytest.raises(p.HoldError, match="changed since plan"):
        p.migrate(plan, server, stage)
    assert a.exists()
    assert not list(roots["stored"].iterdir())


def test_partial_move_recovery(tree):
    _, server, stage, roots = tree
    a = server / "a"
    a.write_bytes(b"a")
    b = server / "b"
    b.write_bytes(b"b")
    plan = p.make_plan(server, stage)
    p.rename_exclusive(a, roots["stored"] / a.name)
    p.migrate(plan, server, stage, reverse=True)
    assert a.exists()
    assert b.exists()


def test_source_filter_and_symlinks(tree):
    games, server, _, _ = tree
    assert p.source_for(str(server), "ignored", [games]) is None
    with pytest.raises(p.HoldError):
        p.source_for(str(games), "../escape", [games])
    symlink = games / "link"
    symlink.symlink_to(server)
    with pytest.raises(p.HoldError, match="symlink"):
        p.snapshot(symlink)
    (games / "payload").write_bytes(b"fixture")
    assert p.source_for(str(games), "payload", [games]) == games / "payload"


def test_exclusive_rename_refuses_existing(tree):
    games, _, stage, _ = tree
    source = games / "source"
    source.mkdir()
    target = stage / "destination"
    target.mkdir()
    with pytest.raises(p.HoldError, match="exists"):
        p.rename_exclusive(source, target, serialized=True)
    assert source.is_dir()
    assert target.is_dir()


def test_plan_before_publication_directories_exist(tmp_path):
    server = tmp_path / "server"
    server.mkdir()
    (server / "plain.bin").write_bytes(b"fixture")
    plan = p.make_plan(server, tmp_path / "staging")
    assert plan["rows"][0]["route"] == "stored"
    assert not (server / p.STORED).exists()
    assert not (tmp_path / "staging").exists()


def test_plan_does_not_skip_nonempty_reserved_directory(tree):
    _, server, stage, roots = tree
    (roots["stored"] / "old").write_bytes(b"unknown")
    with pytest.raises(p.HoldError, match="not empty"):
        p.make_plan(server, stage)
