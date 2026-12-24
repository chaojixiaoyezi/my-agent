"""Tests for dispatch-cut 04: waiting_history_page verified read cache."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import recovery_pending_index, request_ready_index
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import readonly_sqlite, verified_read_cache
from agent_py_agent.agent.runtime_db.recovery_guard import request_runtime_db_recovery
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


def _write_request(inbox: Path, req_id: str, *, owner_id: str, channel: str, history_waiting: bool = False) -> Path:
    payload = {
        "schema_version": "gateway_request.v1",
        "id": req_id,
        "kind": "ask",
        "status": "pending",
        "created_at": time.time() - 5.0,
        "not_before_at": time.time() + 3600.0,
        "owner_id": owner_id,
        "conversation": {"channel": channel, "conversation_id": f"conv-{req_id}", "user_id": owner_id},
    }
    if history_waiting:
        payload["history_preparation_episode"] = {
            "schema_version": "gateway_history_preparation_episode.v1",
            "episode_id": f"ep-{req_id}",
            "thread_id": f"th-{req_id}",
            "status": "waiting",
        }
    path = inbox / f"{req_id}.json"
    path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    return path


def _make_ready_env(tmp_path: Path):
    gw_root = tmp_path / "gateway"
    gw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = gateway_paths_from_root(gw_root)
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_request(paths.inbox, "tui-1", owner_id="local/main", channel="tui", history_waiting=False)
    _write_request(paths.inbox, "feishu-1", owner_id="feishu-user-syn-01", channel="feishu", history_waiting=False)
    for _ in range(20):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    return paths


def _spy_ro_opens(monkeypatch):
    count = [0]
    real = recovery_pending_index.readonly_sqlite_connection

    @contextmanager
    def wrapped(*args, **kwargs):
        count[0] += 1
        with real(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(recovery_pending_index, "readonly_sqlite_connection", wrapped)
    return count


def test_waiting_history_equivalence_writes_renames_deletions_and_recovery_intent(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths = _make_ready_env(tmp_path)
    db_path = request_ready_index._database(paths.inbox)

    # Empty waiting history page matches full pass.
    assert request_ready_index.waiting_history_page(paths.inbox) == ((), "")
    assert request_ready_index.waiting_history_page(paths.inbox) == ((), "")

    # (1) Write a Feishu request with history_wait=1 and publish it -> cache invalidated, returned!
    w_path = _write_request(paths.inbox, "feishu-wait-1", owner_id="feishu-user-syn-01", channel="feishu", history_waiting=True)
    for _ in range(10):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    candidates, nxt = request_ready_index.waiting_history_page(paths.inbox)
    assert [p.stem for p, _ in candidates] == ["feishu-wait-1"]
    assert nxt == ""

    # (2) Rename underlying waiting file -> live _observe sees missing, returns () (never stale!).
    moved = paths.inbox / "tui-wait-moved.json"
    os.replace(w_path, moved)
    candidates2, _ = request_ready_index.waiting_history_page(paths.inbox)
    assert candidates2 == ()

    # (3) Deletion of DB -> returns ((), "") cleanly (FileNotFoundError handled).
    moved.unlink()
    for _ in range(10):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    assert request_ready_index.waiting_history_page(paths.inbox) == ((), "")

    # (4) Pending recovery intent on request-ready.sqlite3 invalidates cached empty page.
    request_runtime_db_recovery(db_path, reason="synthetic_test_intent")
    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError) as exc_info:
        request_ready_index.waiting_history_page(paths.inbox)
    assert exc_info.value.reason == "recovery_pending"


def test_waiting_history_regression_guard_steady_zero_opens(tmp_path, monkeypatch):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths = _make_ready_env(tmp_path)

    with sqlite_lane_read_scope():
        # Linux 上 SQLite 首次打开 WAL 可能改变 ctime，按常驻车道寿命预热物理连接并写入缓存。
        assert request_ready_index.waiting_history_page(paths.inbox) == ((), "")
        assert request_ready_index.waiting_history_page(paths.inbox) == ((), "")

        # Steady unchanged DB must perform 0 readonly SQLite opens.
        opens = _spy_ro_opens(monkeypatch)
        assert request_ready_index.waiting_history_page(paths.inbox) == ((), "")
        assert opens[0] == 0, f"expected 0 readonly SQLite opens on steady waiting_history_page, got {opens[0]}"
