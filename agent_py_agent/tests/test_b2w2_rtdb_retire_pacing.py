"""B2 wave 2 rtdb：tool_operations 删除合同的分批推进（影子 → 删除）。

锁定：
- 条数额度是每批（一个短事务）的上限：同一预算下一次通道调用连续跑多批，判定行数远多于旧的整次 128 行。
- 影子周期走完切到删除模式的那一拍不以“完成”结束通道（否则下一次要等一个维护周期）。
- 积压排空后未知链、按任务 legal hold、待恢复、未封存（续点之上或待补封存表里）的行都还在；影子先于删除且两者摘要一致。
- 通道连续分批时，前台写者不会等超过既有忙等合同（零失败）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.runtime_archive import runtime_archive_generation
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

DAY = 86400
NOW = 400 * DAY
OLD = 10 * DAY
# owner_maintenance 交给通道的条数额度（retention_scan_slice_entries 的出厂值）。
ALLOWANCE = 128


def _home(tmp_path, *, held=()):
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    policy = replace(MemoryRetentionPolicy(), completed_task_days=0, legal_hold_task_ids=tuple(held))
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    return home, repo.db_path


def _seed(db, *, runs, per_run=8, kinds=None):
    """每个 run 一条链；kinds 给出个别 run 的形状：task_missing / run_missing / held / active / verify。"""
    kinds = kinds or {}
    conn = sqlite3.connect(db)
    for index in range(runs):
        run, kind = f"run-{index:04d}", kinds.get(index, "ok")
        task, task_run = ("held-" if kind == "held" else "task-") + run, "tr-" + run
        if kind != "run_missing":
            if kind != "task_missing":
                conn.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES(?,?,1,1)",
                             (task, "local/main"))
                conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                             "VALUES(?,?,'done',1,1)", (task_run, task))
            conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                         "VALUES(?,?,?,?,1,1)", (run, task_run, run, "created" if kind == "active" else "done"))
            conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,"
                         "ended_at) VALUES(?,?,1,'done',1,2)", (run + "-a1", run))
        for position in range(per_run):
            op = f"{run}-op{position}"
            status = "FAILED" if kind == "verify" and position == 0 else "SUCCEEDED"
            result = {"effect_outcome": "unknown"} if status == "FAILED" else {"ok": True}
            outcome = json.dumps({"args_hash": "h-" + op, "idempotency_scope": "operation",
                                  "idempotency_namespace": "ns", "idempotency_key": "k-" + op, "result": result})
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,"
                         "updated_at) VALUES(?,?,?,1,?,'write_file',?,?,?,?,?)",
                         (op, run, run + "-a1", position + 1, status, OLD, outcome, OLD, OLD))
    conn.commit()
    conn.close()


def _manifest(home, db, *, below_tail=0, pending=()):
    """迁移已开启且按当前物理代封存到 highwater（删除走封存门，原地瘦身停用）。"""
    conn = sqlite3.connect(db)
    highwater = conn.execute("SELECT max(rowid) FROM tool_operations").fetchone()[0] - below_tail
    conn.close()
    path = home.owner_home_dir / "data" / "storage-migration" / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    domain = {"state": "verified", "source_generation": runtime_archive_generation(home.owner_home_dir),
              "snapshot_end": highwater, "source_highwater": highwater, "sealed_segments": [],
              "domain_state": {"pending_rowids": list(pending)}}
    path.write_text(json.dumps({"schema": "storage_migration.v1", "domains": {"runtime": domain}}), encoding="utf-8")
    return highwater


def _record_retire_calls(monkeypatch):
    calls, step = [], retention.retire_terminal_tool_operations_step

    def wrapper(conn, **kwargs):
        mode = retention._history_meta(conn, retention._RETIRE_MODE_KEY) or "shadow"
        result = step(conn, **kwargs)
        calls.append({"mode": mode, "max_rows": kwargs["max_rows"], **result})
        return result

    monkeypatch.setattr(retention, "retire_terminal_tool_operations_step", wrapper)
    return calls


def _call(home, cursor=None, *, items=ALLOWANCE):
    request = StorageLaneRequest("runtime_history", home, NOW, cursor or {}, StorageLaneBudget(items, None, None),
                                 False, False, None, None)
    return retention.maintain_runtime_history_lane(request)


def _meta(db, key):
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def _ops(db):
    conn = sqlite3.connect(db)
    try:
        return {row[0] for row in conn.execute("SELECT operation_id FROM tool_operations")}
    finally:
        conn.close()


def test_one_call_judges_many_short_batches_within_the_same_allowance(tmp_path, monkeypatch):
    home, db = _home(tmp_path)
    _seed(db, runs=150)
    _manifest(home, db)
    # 时间片不设限：计数只由条数合同与既有的追赶轮数上限决定，不看机器快慢。
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)
    calls = _record_retire_calls(monkeypatch)

    receipt = _call(home)

    judged = sum(call["items"] for call in calls)
    # 旧合同一次调用所有步骤合计至多 128 行；现在每批至多 128 行，一次调用连续多批。
    assert judged >= 8 * ALLOWANCE, (judged, [call["items"] for call in calls])
    assert all(call["max_rows"] <= ALLOWANCE and call["items"] <= ALLOWANCE for call in calls)
    assert receipt["items"] >= judged
    # 影子已走完并切到删除模式，删除周期还剩活：通道报未完成，而且不是延期。
    assert _meta(db, retention._RETIRE_MODE_KEY) == "enforce"
    assert receipt["retired_tool_operations"] > 0
    assert not receipt["complete"] and "deferred_reason" not in receipt


def test_the_beat_that_flips_to_enforce_never_ends_the_lane_with_nothing_deleted(tmp_path, monkeypatch):
    home, db = _home(tmp_path)
    _seed(db, runs=3)
    _manifest(home, db)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)
    calls = _record_retire_calls(monkeypatch)
    cursor = {}
    for _ in range(20):
        before = _meta(db, retention._RETIRE_MODE_KEY) or "shadow"
        receipt = _call(home, cursor)
        cursor = receipt["cursor"]
        if before == "shadow" and _meta(db, retention._RETIRE_MODE_KEY) == "enforce":
            # 旧行为：这一拍以完成结束、一行未删，owner 维护要等一个维护周期才再来。
            assert receipt["retired_tool_operations"] > 0 or not receipt["complete"], receipt
            assert "deferred_reason" not in receipt
            break
    else:
        raise AssertionError("shadow cycle never completed")
    assert any(call["mode"] == "shadow" for call in calls)


def test_drained_backlog_keeps_unknown_held_pending_and_unarchived_rows(tmp_path, monkeypatch):
    kinds = {1: "task_missing", 2: "run_missing", 3: "held", 4: "active", 5: "verify", 6: "task_missing"}
    home, db = _home(tmp_path, held=("held-run-0003",))
    _seed(db, runs=40, kinds=kinds)
    conn = sqlite3.connect(db)
    pending = conn.execute("SELECT rowid FROM tool_operations WHERE operation_id='run-0010-op3'").fetchone()[0]
    conn.close()
    _manifest(home, db, below_tail=8, pending=(pending,))
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)
    calls = _record_retire_calls(monkeypatch)
    everything = _ops(db)
    cursor, receipt, shadow = {}, None, None
    for _ in range(40):
        receipt = _call(home, cursor, items=16)
        cursor = receipt["cursor"]
        last = _meta(db, retention._RETIRE_LAST_CYCLE_KEY)
        if shadow is None and last is not None:
            shadow = json.loads(last)
        if receipt["complete"]:
            break
    assert receipt is not None and receipt["complete"]
    kept = {op for op in everything if op.split("-op")[0] in {f"run-{index:04d}" for index in kinds}}
    unarchived = {f"run-0039-op{position}" for position in range(8)} | {"run-0010-op3"}
    assert _ops(db) == kept | unarchived
    # 影子周期逐行判定一次：未知链、hold、活动 run、待核对、未封存各自按原因计数，一行不删。
    assert shadow["mode"] == "shadow"
    assert shadow["unknown"] == {"run_missing": 8, "task_missing": 16}
    assert (shadow["keep"]["legal_hold_task"], shadow["keep"]["run_active"], shadow["keep"]["recovery_pending"],
            shadow["keep"]["not_archived"]) == (8, 8, 8, 9)
    assert shadow["rows"] == len(everything) - len(kept) - len(unarchived)
    assert all("retired_tool_operations" not in call for call in calls if call["mode"] == "shadow")
    # 删除周期删掉的正是影子周期报告的那一组。
    enforced = json.loads(_meta(db, retention._RETIRE_LAST_CYCLE_KEY))
    assert enforced["mode"] == "enforce"
    assert (enforced["rows"], enforced["digest"]) == (shadow["rows"], shadow["digest"])


@pytest.mark.parametrize("rows", [2400])
def test_foreground_writer_never_waits_beyond_the_busy_contract(tmp_path, rows):
    home, db = _home(tmp_path)
    _seed(db, runs=rows // 8)
    _manifest(home, db)
    stop, lane_errors, retired = threading.Event(), [], []

    def lane():
        cursor = {}
        try:
            while not stop.is_set():
                deadline = time.monotonic() + storage_lanes.STORAGE_LANE_SLICE_MS / 1000
                request = StorageLaneRequest("runtime_history", home, NOW, cursor,
                                             StorageLaneBudget(ALLOWANCE, None, deadline), False, False, None, None)
                try:
                    receipt = retention.maintain_runtime_history_lane(request)
                except sqlite3.OperationalError as error:
                    # 基线同样会发生（与本次改动无关）：通道入口 existing_only 打开的忙等为 0，恰逢另一连接作为最后一个连接
                    #   关闭、持排他锁做 checkpoint 时直接抛忙；owner 维护把它记成这一拍的错误、下一拍重来。这里同样重来。
                    if "locked" not in str(error):
                        raise
                    continue
                cursor = receipt["cursor"]
                retired.append(receipt["retired_tool_operations"])
                if receipt["complete"]:
                    return
        except Exception as error:  # noqa: BLE001 — 测试把通道线程的异常带回主线程断言
            lane_errors.append(error)

    worker = threading.Thread(target=lane)
    worker.start()
    repo = RuntimeRepository(db)
    failures, writes = [], 0
    try:
        for index in range(150):
            try:
                with repo.transaction() as conn:
                    conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE "
                                 "SET value=excluded.value", ("foreground", str(index)))
                writes += 1
            except sqlite3.OperationalError as error:
                failures.append(error)
    finally:
        worker.join(timeout=120)
        stop.set()
    assert not lane_errors and not failures and writes == 150
    assert sum(retired) > 0
