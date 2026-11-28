"""S2-2：保留闸门按通道声明依赖，pin 覆盖未完成不再连坐 runtime_history 与 local_events。

锁定：
- 声明表只含两条"本库自证"通道；它们的模块不读 pin，也不看 scan_partial。
- pin 覆盖未完成、非路径级错误或候选账本读不出时，这两条通道照常以删除入口运行；其余删除通道仍只跑投影。
- legal hold、策略缺失/无效/读不了、策略里有按任务的 legal hold、owner 身份与目录不符时，这两条通道也只跑投影（即不删）。
- 影子比对：同一份库，旧闸门放行（全局安全）与新闸门放行（全局否决、按声明放行）交给通道的请求相同，
  跑到完成后删除结果逐行相同。
"""
from __future__ import annotations

import inspect
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage import maintenance as local_maintenance
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

_DAY = 86400.0
_NOW = 2_000_000_000.0
_OWN = storage_lanes.LANE_OWN_STORE_PROOF_KINDS


def _retention(*, applied=True, legal_hold=False, scan_partial=False, errors=()):
    return SimpleNamespace(applied=applied, legal_hold=legal_hold, scan_partial=scan_partial, load_errors=list(errors))


def _policy(home, **overrides):
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(**overrides).to_dict()), encoding="utf-8")


def _run_slice(monkeypatch, home, retention, *, include_global_indexes=True):
    """真实调度器与回执校验；只把领域入口换成记录器，返回 {kind: (projection_only, request)}。"""
    calls = {}

    def resolve(kind, *, projection_only=False):
        def lane(request):
            calls[kind] = (projection_only, request)
            return {"cursor": {}, "complete": True, "items": 0, "bytes": 0}
        return lane

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve)
    with locked_json_path(home.owner_data_dir / 'maintenance.json'):
        maintenance.run_owner_storage_maintenance_slice(
            home, {}, retention, now=_NOW, state_locked=True, quota_max_entries=1,
            quota_max_ms=5000, include_global_indexes=include_global_indexes)
    return calls


def test_declared_lanes_never_read_pin_coverage():
    assert {"runtime_history", "local_events"} == _OWN
    for module in (history_retention, local_maintenance):
        source = inspect.getsource(module)
        for marker in ("current_retention_pins", "ReferencePinSnapshot", "scan_partial", "pin_snapshot"):
            assert marker not in source, (module.__name__, marker)


@pytest.mark.parametrize("include_global_indexes", [False, True])
@pytest.mark.parametrize("retention", [
    _retention(scan_partial=True),
    _retention(errors=["bad"]),
    _retention(applied=False, errors=[{"error_code": "MEMORY_RETENTION_CANDIDATES_UNREADABLE", "path": "x"}]),
], ids=["scan_partial", "unstructured_error", "candidates_unreadable"])
def test_pin_veto_no_longer_blocks_own_store_lanes(tmp_path, monkeypatch, retention, include_global_indexes):
    home = ensure_my_agent_home(tmp_path / "home")
    calls = _run_slice(monkeypatch, home, retention, include_global_indexes=include_global_indexes)
    deleting = {kind for kind, (projection_only, _request) in calls.items() if not projection_only}
    assert deleting == _OWN
    projections = set(storage_lanes.LANE_PROJECTION_BINDINGS)
    if not include_global_indexes:
        projections.discard("global_indexes")
    assert set(calls) == projections | _OWN
    assert all(request.legal_hold is False for _projection, request in calls.values())


@pytest.mark.parametrize("case", ["legal_hold", "policy_missing", "policy_invalid", "policy_unreadable",
                                  "task_hold", "policy_hold", "policy_deleted"])
def test_holds_and_unknown_policy_keep_own_store_lanes_closed(tmp_path, monkeypatch, case):
    home = ensure_my_agent_home(tmp_path / "home")
    errors = {"policy_missing": "MEMORY_RETENTION_POLICY_MISSING", "policy_invalid": "MEMORY_RETENTION_POLICY_INVALID",
              "policy_unreadable": "MEMORY_RETENTION_POLICY_UNREADABLE"}
    retention = _retention(scan_partial=True, legal_hold=case == "legal_hold",
                           errors=[{"error_code": errors[case], "path": str(home.owner_retention_json)}]
                           if case in errors else ())
    if case == "task_hold":
        _policy(home, legal_hold_task_ids=("task-held",))
    elif case == "policy_hold":
        _policy(home, legal_hold=True)
    elif case == "policy_deleted":
        home.owner_retention_json.unlink()
    calls = _run_slice(monkeypatch, home, retention)
    assert {kind for kind, (projection_only, _request) in calls.items() if not projection_only} == set()
    assert set(calls) == set(storage_lanes.LANE_PROJECTION_BINDINGS)


def test_conflicting_owner_identity_keeps_own_store_lanes_closed(tmp_path, monkeypatch):
    # 本库自证闸门读的是该 home 下的策略；owner 身份与目录对不上时不知道读的是谁的策略，不放行。
    home = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/another")
    assert maintenance._own_store_deletion_safe(_retention(scan_partial=True), home) is False
    assert _run_slice(monkeypatch, home, _retention(scan_partial=True)) == {}


def test_own_store_gate_is_only_consulted_when_the_global_gate_refuses(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    _policy(home, legal_hold_task_ids=("task-held",))
    # 全局闸门放行时照旧（按任务的 legal hold 由 S2-6 在行级细化），未声明的通道不受新闸门影响。
    assert maintenance._lane_deletion_safe("runtime_history", _retention(), home) is True
    assert maintenance._lane_deletion_safe("tool_outputs", _retention(scan_partial=True), home) is False
    _policy(home)
    assert maintenance._lane_deletion_safe("local_events", _retention(scan_partial=True), home) is True
    assert maintenance._lane_deletion_safe("tool_outputs", _retention(scan_partial=True), home) is False


def _seed(home):
    """一份同时含到期终态、未到期与活动行的 runtime.db，以及一份含过龄事件的 local.db。"""
    _policy(home, audit_days=90, tool_output_days_after_terminal=30)
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    old, fresh = _NOW - 200 * _DAY, _NOW - _DAY
    conn = sqlite3.connect(repo.db_path)
    try:
        for run, status in (("done", "done"), ("live", "running")):
            conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                         (run, "task-" + run, status, old, old))
            conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,created_at,updated_at) "
                         "VALUES(?,?,?,?,?)", (run, run, status, old, old))
            conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,"
                         "ended_at) VALUES(?,?,?,?,?,?)", ("attempt-" + run, run, 1, status, old, old))
        for index, (run, created) in enumerate((("done", old), ("done", fresh), ("live", old), ("done", old))):
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,"
                         "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (f"op-{index}", run, "attempt-" + run, 1, index + 1, "test_tool", "SUCCEEDED", created + 1,
                          json.dumps({"result": "旧结果" * 200}, ensure_ascii=False), created, created + 1))
            conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,"
                         "created_at) VALUES(?,?,?,?,?,?)",
                         (f"ev-{index}", "test.pending", "attempt-" + run, run, run, created))
        conn.commit()
    finally:
        conn.close()
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    with store._connection() as conn:
        conn.executemany("INSERT INTO events(event_id, event_type, created_at) VALUES(?, 's2-2', ?)",
                         [(f"aged-{index}", old) for index in range(3)] + [("fresh", fresh)])
        conn.commit()


def _snapshot(home):
    rows = {}
    conn = sqlite3.connect(home.owner_home_dir / "runtime.db")
    try:
        rows["tool_operations"] = conn.execute(
            "SELECT operation_id, json_extract(outcome_json,'$.retention') FROM tool_operations "
            "ORDER BY operation_id").fetchall()
        rows["runtime_events"] = [row[0] for row in conn.execute("SELECT event_id FROM runtime_events ORDER BY seq")]
    finally:
        conn.close()
    conn = sqlite3.connect(home.owner_data_dir / "local_store" / "local.db")
    try:
        rows["events"] = [row[0] for row in conn.execute("SELECT event_id FROM events ORDER BY event_id")]
    finally:
        conn.close()
    return rows


def _drain(kind, request):
    lane = storage_lanes.resolve_storage_lane(kind)
    cursor = request.cursor
    for _ in range(32):
        receipt = storage_lanes.validate_lane_receipt(lane(replace(request, cursor=cursor)))
        cursor = receipt["cursor"]
        if receipt["complete"]:
            return
    raise AssertionError(f"{kind} did not complete")


def test_shadow_comparison_old_and_new_gate_delete_the_same_rows(tmp_path, monkeypatch):
    homes = {}
    for name in ("old_gate", "new_gate"):
        homes[name] = ensure_my_agent_home(tmp_path / name)
        _seed(homes[name])
    before = _snapshot(homes["old_gate"])
    assert before == _snapshot(homes["new_gate"])
    captured = {}
    with monkeypatch.context() as patch:
        captured["old_gate"] = _run_slice(patch, homes["old_gate"], _retention())
    with monkeypatch.context() as patch:
        captured["new_gate"] = _run_slice(patch, homes["new_gate"], _retention(scan_partial=True))

    def comparable(request):
        return (request.kind, request.now, request.cursor, request.legal_hold, request.pressure)

    for kind in sorted(_OWN):
        old_projection, old_request = captured["old_gate"][kind]
        new_projection, new_request = captured["new_gate"][kind]
        assert old_projection is new_projection is False
        assert comparable(old_request) == comparable(new_request)
        for name, request in (("old_gate", old_request), ("new_gate", new_request)):
            _drain(kind, replace(request, budget=storage_lanes.StorageLaneBudget(None, None, None),
                                 commit=lambda operation: operation()))
    after = _snapshot(homes["old_gate"])
    assert after == _snapshot(homes["new_gate"])
    # 非空比对：到期终态行被瘦身/删除，未到期与活动行保留。
    assert after["tool_operations"] == [("op-0", "slimmed"), ("op-1", None), ("op-2", None), ("op-3", "slimmed")]
    assert after["runtime_events"] == ["ev-1", "ev-2"]
    assert after["events"] == ["fresh"]
    assert before["events"] == ["aged-0", "aged-1", "aged-2", "fresh"]
