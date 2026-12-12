"""Tests for fs-cut2: projection directory verify skip, readonly verify dedup, lock birth via parent_fd, ready prefetch."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import request_ready_index, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard


def _owner_root(tmp_path: Path, kind: str) -> Path:
    base = tmp_path / "d1" / "d2" / "d3" / "home"
    if kind == "local":
        root = base / "owners" / "local" / "main"
    else:
        root = base / "owners" / "providers" / "feishu" / "users" / "ou_synth_cut2"
    root.mkdir(parents=True, exist_ok=True)
    current = tmp_path
    for part in root.relative_to(tmp_path).parts:
        current = current / part
        current.chmod(0o700)
    return root


def _seed_projection_db(db_path: Path, value: int = 41) -> None:
    with private_projection_connection(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS items(v INTEGER)")
        conn.execute("DELETE FROM items")
        conn.execute("INSERT INTO items(v) VALUES (?)", (value,))
        conn.commit()


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_same_answers_projection_and_ready_reconcile(tmp_path: Path, owner_kind: str) -> None:
    owner_dir = _owner_root(tmp_path, owner_kind)
    db_path = owner_dir / "proj" / "state.sqlite3"
    _seed_projection_db(db_path, value=73)

    lock_file = db_path.with_name(db_path.name + ".lock")
    assert lock_file.exists()
    assert (lock_file.stat().st_mode & 0o077) == 0

    with readonly_sqlite_connection(db_path, blocking=False) as ro:
        assert ro.execute("SELECT v FROM items").fetchone() == (73,)

    # Refused when projection parent directory is group/world readable and require_private_directory=True.
    db_path.parent.chmod(0o755)
    try:
        with pytest.raises(ProjectionReadUnavailableError) as refused:
            with readonly_sqlite_connection(db_path, blocking=False, require_private_directory=True) as ro:
                ro.execute("SELECT v FROM items").fetchone()
        assert refused.value.reason == "projection_permission_repair_required"
    finally:
        db_path.parent.chmod(0o700)

    # Ready index enqueue, select, update, reconcile.
    gw_paths = gateway_paths_from_root(owner_dir / "gateway")
    request_worker.ensure_gateway_folders(gw_paths)
    user_id = "local/main" if owner_kind == "local" else "providers/feishu/users/ou_synth_cut2"
    rec = {
        "id": "req_cut2_1",
        "kind": "ask",
        "status": "pending",
        "user_id": user_id,
        "created_at": 10.0,
        "goal": "initial",
    }
    leaf = gateway_io.write_gateway_request(gw_paths, rec)
    sel1 = request_ready_index.select_ready_requests(gw_paths.inbox)
    assert sel1.candidates == ((leaf, rec),)

    updated = dict(rec, goal="updated")
    staged = leaf.with_suffix(".staged")
    staged.write_text(json.dumps(updated), encoding="utf-8")
    staged.replace(leaf)
    request_ready_index.reconcile_ready_slice(gw_paths.inbox, stale_names=(leaf.name,))
    sel2 = request_ready_index.select_ready_requests(gw_paths.inbox)
    assert sel2.candidates == ((leaf, updated),)


def test_no_stale_answers_when_directory_replaced_by_symlink_or_new_inode(tmp_path: Path) -> None:
    owner_dir = _owner_root(tmp_path, "feishu")
    proj_dir = owner_dir / "proj_a"
    db_path = proj_dir / "index.sqlite3"
    _seed_projection_db(db_path, value=101)

    with readonly_sqlite_connection(db_path, blocking=False) as ro:
        assert ro.execute("SELECT v FROM items").fetchone() == (101,)

    # Rename directory and create a new directory + DB with a new inode in its place.
    proj_old = owner_dir / "proj_old"
    proj_dir.rename(proj_old)
    proj_dir.mkdir(mode=0o700)
    assert proj_dir.stat().st_ino != proj_old.stat().st_ino
    _seed_projection_db(db_path, value=202)

    with readonly_sqlite_connection(db_path, blocking=False) as ro:
        assert ro.execute("SELECT v FROM items").fetchone() == (202,)

    # Replace directory with a symlink to proj_old -> must refuse, never return 101 or 202.
    proj_v2 = owner_dir / "proj_v2"
    proj_dir.rename(proj_v2)
    proj_dir.symlink_to(proj_old)
    with pytest.raises(ProjectionReadUnavailableError):
        with readonly_sqlite_connection(db_path, blocking=False) as ro:
            ro.execute("SELECT v FROM items").fetchone()
    with pytest.raises((ProjectionReadUnavailableError, OSError, ValueError)):
        with private_projection_connection(db_path) as rw:
            rw.execute("SELECT 1").fetchone()


def test_no_stale_answers_when_files_have_second_hard_link_or_non_regular(tmp_path: Path) -> None:
    owner_dir = _owner_root(tmp_path, "local")
    db_path = owner_dir / "hardlink_proj" / "data.sqlite3"
    _seed_projection_db(db_path, value=55)

    # 1) DB file given a second hard link (st_nlink == 2).
    extra_db_link = db_path.with_name("extra_db.link")
    os.link(db_path, extra_db_link)
    try:
        with pytest.raises(ProjectionReadUnavailableError):
            with readonly_sqlite_connection(db_path, blocking=False) as ro:
                ro.execute("SELECT v FROM items").fetchone()
    finally:
        extra_db_link.unlink()

    # 2) Lock file given a second hard link (st_nlink == 2).
    lock_file = db_path.with_name(db_path.name + ".lock")
    extra_lock = db_path.with_name("extra_lock.link")
    os.link(lock_file, extra_lock)
    try:
        with pytest.raises((NoFollowPathError, ProjectionReadUnavailableError, OSError)):
            with private_projection_connection(db_path) as rw:
                rw.execute("SELECT v FROM items").fetchone()
    finally:
        extra_lock.unlink()

    # 3) Lock file replaced by a FIFO (non-regular file).
    saved_lock = db_path.with_name("saved.lock")
    lock_file.rename(saved_lock)
    os.mkfifo(lock_file)
    try:
        with pytest.raises((NoFollowPathError, ProjectionReadUnavailableError, OSError)):
            with private_projection_connection(db_path) as rw:
                rw.execute("SELECT v FROM items").fetchone()
    finally:
        lock_file.unlink()
        saved_lock.rename(lock_file)

    # 4) DB file replaced by a FIFO (non-regular file).
    saved_db = db_path.with_name("saved.sqlite3")
    db_path.rename(saved_db)
    os.mkfifo(db_path)
    try:
        with pytest.raises(ProjectionReadUnavailableError):
            with readonly_sqlite_connection(db_path, blocking=False) as ro:
                ro.execute("SELECT v FROM items").fetchone()
    finally:
        db_path.unlink()
        saved_db.rename(db_path)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX uid check")
def test_no_stale_answers_when_uid_changes(tmp_path: Path, monkeypatch) -> None:
    owner_dir = _owner_root(tmp_path, "feishu")
    db_path = owner_dir / "uid_proj" / "data.sqlite3"
    _seed_projection_db(db_path, value=88)

    with readonly_sqlite_connection(db_path, blocking=False) as ro:
        assert ro.execute("SELECT v FROM items").fetchone() == (88,)

    other_uid = os.geteuid() + 1000
    monkeypatch.setattr(os, "getuid", lambda: other_uid)
    monkeypatch.setattr(os, "geteuid", lambda: other_uid)

    with pytest.raises(ProjectionReadUnavailableError):
        with readonly_sqlite_connection(db_path, blocking=False) as ro:
            ro.execute("SELECT v FROM items").fetchone()
    with pytest.raises((ProjectionReadUnavailableError, PermissionError)):
        with private_projection_connection(db_path) as rw:
            rw.execute("SELECT v FROM items").fetchone()


def test_regression_guard_projection_and_ready_reconcile_syscalls(tmp_path: Path, monkeypatch) -> None:
    owner_dir = _owner_root(tmp_path, "feishu")
    db_path = owner_dir / "perf_proj" / "sub" / "state.sqlite3"
    _seed_projection_db(db_path, value=9)
    depth = len(db_path.parent.parts)
    assert depth >= 11

    orig_open = os.open
    orig_stat = os.stat
    counts = {"open": 0, "fstatat": 0}

    def spy_open(path, flags, mode=0o777, *, dir_fd=None):
        counts["open"] += 1
        return orig_open(path, flags, mode, dir_fd=dir_fd)

    def spy_stat(path, *args, dir_fd=None, follow_symlinks=True, **kwargs):
        if dir_fd is not None and not isinstance(path, int):
            counts["fstatat"] += 1
        return orig_stat(path, *args, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "stat", spy_stat)

    # 1) private_projection_connection write open:
    # Without cut2, _projection_directory runs initial verify() (+depth fstatats) AND locked_json_path re-opens parent.
    counts["open"] = counts["fstatat"] = 0
    with private_projection_connection(db_path) as conn:
        conn.execute("SELECT v FROM items").fetchone()
    # Post-lock verify() = (depth - 1) fstatats; initial verify() skipped saves (depth - 1), and parent_fd lock birth saves depth opens.
    assert counts["fstatat"] <= depth + 2 and counts["open"] <= depth + 6, (
        f"expected initial verify() skip + parent_fd lock birth, got {counts} for depth={depth}"
    )

    # 2) Reused readonly_sqlite_connection inside sqlite_connection_scope (with generation sidecar):
    # Second borrow skips duplicate back-to-back pre-yield verify_read() when connection is already pooled.
    with runtime_db_generation_guard(db_path):
        pass
    with sqlite_connection_scope(enabled=True):
        with readonly_sqlite_connection(db_path) as ro1:
            assert ro1.execute("SELECT v FROM items").fetchone() == (9,)
        counts["fstatat"] = 0
        with readonly_sqlite_connection(db_path) as ro2:
            assert ro2.execute("SELECT v FROM items").fetchone() == (9,)
        reused_fstatats = counts["fstatat"]
    # Without cut2: initial _projection_directory verify() + entry verify_read() + post-borrow verify_read() + exit verify_read()
    # = 4 * (depth - 1) fstatats; with cut2 both initial verify() and post-borrow verify_read() are skipped -> 2 * (depth - 1).
    assert reused_fstatats <= 2 * depth, (
        f"expected <= {2 * depth} fstatats on pooled projection read, got {reused_fstatats}"
    )

    # 3) Ready reconcile with stale hint reuses prefetched rows from initial _read_ready_page snapshot.
    monkeypatch.undo()
    gw_paths = gateway_paths_from_root(owner_dir / "gw_perf")
    request_worker.ensure_gateway_folders(gw_paths)
    rec = {
        "id": "req_perf_1",
        "kind": "ask",
        "status": "pending",
        "user_id": "providers/feishu/users/ou_synth_cut2",
        "created_at": 1.0,
        "goal": "v1",
    }
    leaf = gateway_io.write_gateway_request(gw_paths, rec)
    request_ready_index.select_ready_requests(gw_paths.inbox)

    staged = leaf.with_suffix(".staged")
    staged.write_text(json.dumps(dict(rec, goal="v2")), encoding="utf-8")
    staged.replace(leaf)

    ro_connects = [0]
    orig_ppc = request_ready_index.private_projection_connection

    def spy_ppc(target_db, *args, **kwargs):
        if kwargs.get("read_only"):
            ro_connects[0] += 1
        return orig_ppc(target_db, *args, **kwargs)

    monkeypatch.setattr(request_ready_index, "private_projection_connection", spy_ppc)
    # 3a) Directory stamp changed (atomic replace): cut2 reuses prefetched chains in _ready_scan_start (3 -> 2 ro opens).
    while request_ready_index.reconcile_ready_slice(gw_paths.inbox):
        pass
    staged = leaf.with_suffix(".staged")
    staged.write_text(json.dumps(dict(rec, goal="v2b")), encoding="utf-8")
    staged.replace(leaf)
    ro_connects[0] = 0
    request_ready_index.reconcile_ready_slice(gw_paths.inbox, stale_names=(leaf.name,))
    assert ro_connects[0] == 2, f"expected 2 read_only projection opens on stamp rescan, got {ro_connects[0]}"
    while request_ready_index.reconcile_ready_slice(gw_paths.inbox):
        pass

    # 3b) Directory stamp unchanged (settled complete=1 + in-place leaf update + stale hint): prefetched_rows (2 -> 1 ro open).
    leaf.write_text(json.dumps(dict(rec, goal="v3")), encoding="utf-8")
    ro_connects[0] = 0
    request_ready_index.reconcile_ready_slice(gw_paths.inbox, stale_names=(leaf.name,))
    assert ro_connects[0] == 1, f"expected 1 read_only projection open on stable-dir reconcile, got {ro_connects[0]}"


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_ready_prefetch_upgrades_v3_without_managed_coverage(tmp_path, owner_kind):
    """旧版 v3 已有 backoff_v2，但尚未引入受管目录覆盖表。"""
    paths = gateway_paths_from_root(_owner_root(tmp_path, owner_kind) / "gateway")
    request_worker.ensure_gateway_folders(paths)
    db_path = request_ready_index._database(paths.inbox)
    with private_projection_connection(db_path) as db:
        request_ready_index._initialize(db)
        db.execute("DROP TABLE ready_managed_coverage")
    user = "local/main" if owner_kind == "local" else "providers/feishu/users/ou_synth_cut2"
    request = {"id": "sample", "kind": "ask", "status": "pending", "user_id": user, "created_at": 1.0}
    leaf = paths.inbox / "sample.json"
    leaf.write_text(json.dumps(request), encoding="utf-8")

    for _ in range(20):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    else:
        pytest.fail("legacy ready index did not settle")
    assert request_ready_index.select_ready_requests(paths.inbox).candidates == ((leaf, request),)
    with private_projection_connection(db_path, read_only=True) as db:
        assert request_ready_index._managed_directory_chains(db) == ()
