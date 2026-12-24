"""Tests for dispatch-cut 01: request_ready_index settled cache and row_lookup coalescing."""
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


def _write_pending(inbox: Path, req_id: str, *, owner_id: str, channel: str, not_before: float) -> Path:
    path = inbox / f"{req_id}.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_request.v1",
                "id": req_id,
                "kind": "ask",
                "status": "pending",
                "created_at": time.time() - 5.0,
                "not_before_at": not_before,
                "owner_id": owner_id,
                "conversation": {
                    "channel": channel,
                    "conversation_id": f"conv-{req_id}",
                    "user_id": owner_id,
                },
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return path


def _make_settled_inbox(tmp_path: Path):
    gw_root = tmp_path / "gateway"
    gw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = gateway_paths_from_root(gw_root)
    for folder in (paths.inbox, paths.processing, paths.terminal, paths.done, paths.failed, paths.responses):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    # Both local/main TUI and a Feishu user owner request in inbox.
    _write_pending(paths.inbox, "tui-req-1", owner_id="local/main", channel="tui", not_before=now + 3600.0)
    _write_pending(paths.inbox, "feishu-req-1", owner_id="feishu-user-syn-01", channel="feishu", not_before=now + 3600.0)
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


def test_ready_index_equivalence_after_writes_renames_deletions_and_recovery_intent(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths = _make_settled_inbox(tmp_path)
    db_path = request_ready_index._database(paths.inbox)

    # Steady-state settled pass returns False and invokes on_settled.
    settled_times: list[float] = []
    assert request_ready_index.reconcile_ready_slice(paths.inbox, on_settled=settled_times.append) is False
    assert len(settled_times) == 1
    first_next_at = settled_times[0]

    # Second pass returns identical result.
    settled_times.clear()
    assert request_ready_index.reconcile_ready_slice(paths.inbox, on_settled=settled_times.append) is False
    assert settled_times == [first_next_at]

    # (1) Write: new Feishu request in inbox invalidates via inbox stamp -> discovered into ready index.
    now = time.time()
    added = _write_pending(paths.inbox, "feishu-req-2", owner_id="feishu-user-syn-02", channel="feishu", not_before=now - 1.0)
    for _ in range(10):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    sel = request_ready_index.select_ready_requests(paths.inbox, now=time.time())
    assert {p.stem for p, _ in sel.candidates} == {"feishu-req-2"}

    # (2) Rename inside inbox: rename feishu-req-2 -> tui-req-2 must not return stale answer.
    renamed = paths.inbox / "tui-req-2.json"
    os.replace(added, renamed)
    # Re-write id inside renamed file to match leaf stem.
    _write_pending(paths.inbox, "tui-req-2", owner_id="local/main", channel="tui", not_before=now - 1.0)
    for _ in range(10):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    sel2 = request_ready_index.select_ready_requests(paths.inbox, now=time.time())
    assert {p.stem for p, _ in sel2.candidates} == {"tui-req-2"}

    # (3) Deletion: removing tui-req-2 drops it from ready index.
    renamed.unlink()
    for _ in range(10):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break
    sel3 = request_ready_index.select_ready_requests(paths.inbox, now=time.time())
    assert sel3.candidates == ()

    # Prime steady cache again, then plant a pending recovery intent on request-ready.sqlite3.
    assert request_ready_index.reconcile_ready_slice(paths.inbox) is False
    request_runtime_db_recovery(db_path, reason="synthetic_test_intent")
    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError) as exc_info:
        request_ready_index.reconcile_ready_slice(paths.inbox)
    assert exc_info.value.reason == "recovery_pending"


def test_ready_index_no_stale_answer_after_db_rewrite(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths = _make_settled_inbox(tmp_path)
    db_path = request_ready_index._database(paths.inbox)

    # Warm steady cache.
    assert request_ready_index.reconcile_ready_slice(paths.inbox) is False

    # Mutate DB directly via writer (mark a row dirty) without changing inbox dir stamp.
    with recovery_pending_index.private_projection_connection(db_path, blocking=True) as db:
        db.execute("UPDATE requests SET dirty=1 WHERE name='tui-req-1.json'")

    # Next pass MUST see dirty=1 (not serve stale settled=True) and clear dirty.
    settled: list[float] = []
    request_ready_index.reconcile_ready_slice(paths.inbox, on_settled=settled.append)
    assert settled == []
    with recovery_pending_index.private_projection_connection(db_path, blocking=True, read_only=True) as db:
        assert db.execute("SELECT dirty FROM requests WHERE name='tui-req-1.json'").fetchone() == (0,)


def test_ready_index_regression_guard_steady_zero_opens_and_hot_single_open(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths = _make_settled_inbox(tmp_path)

    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    # Linux 上 SQLite 首次打开 WAL 可能改变 ctime，这次观测不能写入缓存。
    # 按常驻车道的实际寿命预热物理连接，再以稳定的文件戳验证零读及提示合并。
    with sqlite_lane_read_scope():
        assert request_ready_index.reconcile_ready_slice(paths.inbox) is False
        assert request_ready_index.reconcile_ready_slice(paths.inbox) is False

        # Steady-state cut: second unchanged pass must open 0 read-only SQLite connections.
        opens = _spy_ro_opens(monkeypatch)
        assert request_ready_index.reconcile_ready_slice(paths.inbox) is False
        assert opens[0] == 0, f"expected 0 readonly SQLite opens on steady hit, got {opens[0]}"

        # Hot-path cut: dirty hint on unchanged inbox coalesces snapshot + row_lookup into 1 readonly open (not 2).
        opens[0] = 0
        request_ready_index.enqueue_coalesced_ready_names(paths.inbox, ("tui-req-1.json",), wake=False)
        request_ready_index.reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 5.0)
        assert opens[0] == 1, f"expected 1 readonly SQLite open for snapshot+row_lookup, got {opens[0]}"


@pytest.mark.parametrize("owner,channel", [("local/main", "tui"), ("providers/feishu/users/ou_sample", "feishu")])
@pytest.mark.parametrize("phase", ["initial", "rescan", "hint"])
def test_ready_prefetch_shares_page_read_transaction(tmp_path, monkeypatch, owner, channel, phase):
    """同一连接上的独立 SELECT 不等于同一快照；页和预取都必须在原只读事务内。"""
    ready = request_ready_index
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir(mode=0o700)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(mode=0o700, parents=True)

    def settle():
        for _ in range(20):
            if not ready.reconcile_ready_slice(paths.inbox):
                return
        pytest.fail("ready index did not settle")

    if phase == "rescan":
        settle()
    leaf = _write_pending(paths.inbox, "sample", owner_id=owner, channel=channel, not_before=0.0)
    if phase == "hint":
        settle()

    observed = []

    def watch(name):
        original = getattr(ready, name)

        def read(db, *args):
            value = original(db, *args)
            observed.append((name, db, db.in_transaction))
            return value

        monkeypatch.setattr(ready, name, read)

    prefetch = "_query_ready_rows" if phase == "hint" else "_managed_directory_chains"
    watch("_ready_page_rows")
    watch(prefetch)
    ready._read_ready_page_open(
        ready._database(paths.inbox), ready._ReadyDeadline(None), ready._inbox_stamp(paths.inbox),
        time.time(), (leaf.name,) if phase == "hint" else (), 16,
    )
    assert [name for name, _, _ in observed] == ["_ready_page_rows", prefetch]
    assert observed[0][1] is observed[1][1]
    assert [active for _, _, active in observed] == [True, True]
