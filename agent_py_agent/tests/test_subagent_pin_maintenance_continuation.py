"""通过 owner 调度与原维护标记验证引用不可用时的保全及续扫。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace

from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.storage_lanes import LANE_PROJECTION_BINDINGS
from agent_py_agent.tests.test_issues_w8_subagent_retention import _home, _projection


def _setup(tmp_path):
    home, _, now = _home(tmp_path)
    expired = _projection(home, tmp_path, now, run_id="expired", days=40)
    active = _projection(home, tmp_path, now, run_id="active", days=40, status="RUNNING")
    cursor = {"phase": "projections", "directory": {}, "cycle_generation": 7}
    marker = maintenance._maintenance_state_path(home.owner_home_dir)
    marker.parent.mkdir(parents=True, exist_ok=True)
    # 从只剩子代理通道的一轮中段续作，避免无关投影改变本例的推进与退避判据。
    maintenance.write_json_file_atomic_unlocked(marker, {
        "storage_maintenance": {
            "continuation_pending": True,
            "retention_deletion_safe": True,
            "pass_started_at": now,
            "pending_kinds": ["subagents"],
            "next_kind": "subagents",
            "cursors": {"subagents": cursor},
            "projection_source_revisions": {
                kind: {"supported": False} for kind in LANE_PROJECTION_BINDINGS
            },
        },
    })
    return home, now, marker, cursor, expired, active


def _step(home, now, marker):
    # 保留计划已经完成；引用可能在该计划完成与子代理通道开跑之间变得不可用。
    retention = SimpleNamespace(applied=True, legal_hold=False, load_errors=[], actions=(), isolated_errors=(),
                                policy_fingerprint=retention_scan.file_fingerprint(home.owner_retention_json))
    config = SimpleNamespace(retention_scan_slice_ms=1000)
    with maintenance.locked_json_path(marker):
        previous = maintenance.read_json_object_report(marker, context="test.subagent_maintenance").payload
        state = maintenance.run_owner_storage_maintenance_slice(
            home, previous, retention, now=now, state_locked=True, config=config,
        )
        maintenance._write_maintenance_result(marker, retention, previous, now, {"storage_maintenance": state})
    return state, state["lane_reports"]["subagents"]


def _read_marker(marker):
    return maintenance.read_json_object_report(marker, context="test.subagent_maintenance").payload


def _continue(home, now, marker):
    result = maintenance.run_owner_retention_if_due(
        home, now=now, include_global_indexes=False, config=SimpleNamespace(retention_scan_slice_ms=1000),
    )
    assert result.ran and result.carried, result
    state = _read_marker(marker)["storage_maintenance"]
    return state, state["lane_reports"]["subagents"]


def _assert_backoff(home, marker, attempted_at):
    retry_at = attempted_at + maintenance._OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS
    before = _read_marker(marker)
    skipped = maintenance.run_owner_retention_if_due(home, now=retry_at - 1, include_global_indexes=False)
    assert not skipped.ran and _read_marker(marker) == before
    assert maintenance._retention_maintenance_due(home.owner_home_dir, now=retry_at)
    return retry_at



def _assert_deferred(state, lane, cursor):
    assert lane["deferred_reason"] == "pins_incomplete"
    assert lane["deleted_items"] == lane["freed_bytes"] == 0
    assert state["cursors"]["subagents"] == cursor
    assert lane["cycle_generation"] == cursor["cycle_generation"]
    assert lane["complete"] is False
    assert "subagents" in state["pending_kinds"]
    assert "subagents" not in state["completed"]
    assert state["continuation_pending"] is True


def test_subagent_owner_maintenance_resumes_after_real_pin_guard_release(tmp_path):
    home, now, marker, cursor, expired, active = _setup(tmp_path)
    stamp = datetime.fromtimestamp(now, timezone.utc)
    errors = []
    for _ in range(32):
        pins, complete = retention_scan.current_retention_pins(home, (), errors, now=stamp)
        if complete and pins.complete:
            break
    else:
        raise AssertionError(f"引用快照未完成：{errors}")
    with retention_scan._PIN_BUILDS_LOCK:
        snapshot = retention_scan._CURRENT_PIN_BUILDS[home.owner_home_dir]

    held, release = Event(), Event()

    def hold_guard():
        with snapshot.lock:
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(hold_guard)
        try:
            assert held.wait(5)
            for tick in range(8):
                attempted_at = now + tick
                state, lane = (_step if tick == 0 else _continue)(home, attempted_at, marker)
                assert expired.is_dir() and active.is_dir()
                assert lane["errors"] == []
                _assert_deferred(state, lane, cursor)
                assert lane["skipped"].get("pin_lock_busy") == 1

                if _read_marker(marker)["maintenance_partial_stalled"]:
                    break
            else:
                raise AssertionError("持续引用快照锁占用未进入有界退避")
            retry_at = _assert_backoff(home, marker, attempted_at)
        finally:
            release.set()
        worker.result(timeout=5)

    deleted = 0
    for tick in range(1, 33):
        state, lane = _continue(home, retry_at + tick - 1, marker)
        deleted += lane["deleted_items"]
        if lane["complete"]:
            break
    else:
        raise AssertionError(f"持久维护标记未自然续扫完成：{state}")
    assert "subagents" not in state["pending_kinds"]
    assert lane["cycle_generation"] == cursor["cycle_generation"] + 1
    # 归档一项并移除一个旧投影是回执中的两个已执行操作。
    assert deleted == 2 and not expired.exists() and active.is_dir(), (deleted, lane)


def test_subagent_owner_maintenance_keeps_unreadable_pins_pending_with_backoff(tmp_path):
    home, now, marker, cursor, expired, active = _setup(tmp_path)
    bad_source = home.owner_memory_candidates_jsonl
    bad_source.parent.mkdir(parents=True, exist_ok=True)
    bad_source.write_text("{broken\n", encoding="utf-8")

    for tick in range(8):
        attempted_at = now + tick
        state, lane = (_step if tick == 0 else _continue)(home, attempted_at, marker)
        assert expired.is_dir() and active.is_dir()
        _assert_deferred(state, lane, cursor)
        assert len(lane["errors"]) == 1
        error = lane["errors"][0]
        assert error["code"] == "MEMORY_RETENTION_CANDIDATES_UNREADABLE"
        assert error["path"] == str(bad_source.relative_to(home.owner_home_dir))
        assert error["message"]
        decision = _read_marker(marker)
        if decision["maintenance_partial_stalled"]:
            break
        assert maintenance._retention_maintenance_due(home.owner_home_dir, now=attempted_at + 0.5)
    else:
        raise AssertionError("同一份不可读来源未进入有界退避")
    retry_at = _assert_backoff(home, marker, attempted_at)
    state, lane = _continue(home, retry_at, marker)
    _assert_backoff(home, marker, retry_at)
    _assert_deferred(state, lane, cursor)
    assert lane["errors"] == [error]
    assert expired.is_dir() and active.is_dir()


def test_subagent_owner_maintenance_honors_legal_hold_from_current_policy(tmp_path):
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy

    home, now, marker, cursor, expired, active = _setup(tmp_path)
    maintenance.write_json_file_atomic_unlocked(
        home.owner_retention_json, MemoryRetentionPolicy(legal_hold=True).to_dict(),
    )
    state, lane = _step(home, now, marker)
    assert lane["deferred_reason"] == "legal_hold"
    assert lane["complete"] is True
    assert lane["deleted_items"] == lane["freed_bytes"] == 0
    assert lane["cycle_generation"] == cursor["cycle_generation"]
    assert state["cursors"]["subagents"] == cursor
    assert "subagents" not in state["pending_kinds"]
    assert expired.is_dir() and active.is_dir()
