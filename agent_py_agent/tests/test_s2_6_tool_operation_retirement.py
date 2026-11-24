"""S2-6：runtime.db 终态工具操作的删除合同。

锁定：
- 三态判定：同时满足全部条件的行才删；不可删与未知一律保留，逐项给出原因。
- 先跑影子周期：只记账不删；影子报告的行数与集合摘要和随后第一个删除周期一致，删掉的正是那一组。
- 删除时写墓碑、代数高水位不回退；被删操作再被领取时由墓碑拦下，handler 不重跑。
- 按任务的 legal hold：被 hold 任务的行在瘦身、事件、删除、模型记录四个步骤里都保留；待人工核对的失败操作不瘦身。
- 删除判定的批量查询全部走索引（EXPLAIN QUERY PLAN）。
"""
from __future__ import annotations

import json
import random
import sqlite3
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db.operations import (
    next_tool_operation_generation,
    tool_operation_request_fingerprint,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

DAY = 86400
NOW = 400 * DAY
CUTOFF = NOW - 180 * DAY
OLD = NOW - 200 * DAY
_SELECT = ("SELECT rowid,operation_id,status,settled_at,agent_run_id,attempt_id,tool_operation_generation "
           "FROM tool_operations ORDER BY rowid")


@pytest.fixture
def conn(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    connection = sqlite3.connect(repo.db_path)
    try:
        yield connection
    finally:
        connection.close()


def _chain(conn, run, *, run_status="done", attempts=("done",), task=None, task_run=None, metadata="{}"):
    task, task_run = task or "task-" + run, task_run or "tr-" + run
    conn.execute("INSERT OR IGNORE INTO tasks(task_id,owner_id,created_at,updated_at) VALUES(?,?,1,1)",
                 (task, "local/main"))
    conn.execute("INSERT OR IGNORE INTO task_runs(task_run_id,task_id,status,created_at,updated_at,metadata_json) "
                 "VALUES(?,?,'done',1,1,?)", (task_run, task, metadata))
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                 "VALUES(?,?,?,?,1,1)", (run, task_run, run, run_status))
    for generation, status in enumerate(attempts, 1):
        conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                     "VALUES(?,?,?,?,1,2)", (f"{run}-a{generation}", run, generation, status))


def _payload(op):
    return {"args_hash": "h-" + op, "idempotency_scope": "operation", "idempotency_namespace": "ns",
            "idempotency_key": "k-" + op, "result": {"ok": True}}


def _op(conn, op, run, *, status="SUCCEEDED", settled=OLD, generation=1, outcome=None):
    outcome = json.dumps(_payload(op)) if outcome is None else outcome
    conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                 "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,updated_at) "
                 "VALUES(?,?,?,1,?,'write_file',?,?,?,1,2)",
                 (op, run, run + "-a1", generation, status, settled, outcome))


def _enforce(conn):
    conn.execute("INSERT INTO metadata(key,value) VALUES(?, 'enforce') ON CONFLICT(key) DO UPDATE SET value='enforce'",
                 (retention._RETIRE_MODE_KEY,))
    conn.commit()


def _last_cycle(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (retention._RETIRE_LAST_CYCLE_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def _ops(conn):
    return {row[0] for row in conn.execute("SELECT operation_id FROM tool_operations")}


def _contract_fixture(conn):
    """每个 run 卡在一个条件上；ok 的两行是仅有的可删行，最后插入的 tail 行占着表尾。"""
    _chain(conn, "ok")
    _op(conn, "ok-1", "ok", generation=1)
    _op(conn, "ok-2", "ok", generation=2)
    _chain(conn, "recent")
    _op(conn, "recent-1", "recent", settled=NOW - 10 * DAY)
    _chain(conn, "active", run_status="created")
    _op(conn, "active-1", "active")
    _chain(conn, "attempt", attempts=("done", "pending"))
    _op(conn, "attempt-1", "attempt")
    _chain(conn, "unknownattempt", attempts=("unknown",))
    _op(conn, "unknownattempt-1", "unknownattempt")
    _chain(conn, "pending")
    _op(conn, "pending-1", "pending")
    _op(conn, "pending-2", "pending", status="UNKNOWN", settled=0)
    _chain(conn, "verify")
    _op(conn, "verify-1", "verify", status="FAILED",
        outcome=json.dumps({**_payload("verify-1"), "result": {"effect_outcome": "unknown"}}))
    _chain(conn, "dirty")
    _op(conn, "dirty-1", "dirty")
    conn.execute("INSERT INTO resource_mutations(mutation_id,canonical_scope,state,attempt_id,updated_at) "
                 "VALUES('m','scope://dirty','DIRTY','dirty-a1',1)")
    _chain(conn, "outbox")
    _op(conn, "outbox-1", "outbox")
    conn.execute("INSERT INTO outbox_entries(outbox_id,effect_key,task_run_id,status,created_at,updated_at) "
                 "VALUES('o','effect','tr-outbox','PENDING',1,1)")
    _chain(conn, "sibling")
    _chain(conn, "sibling-child", run_status="created", task="task-sibling", task_run="tr-sibling")
    _op(conn, "sibling-1", "sibling")
    _chain(conn, "held", task="held-task")
    _op(conn, "held-1", "held")
    _chain(conn, "heldref", metadata=json.dumps({"session_task_ref": "session-held"}))
    _op(conn, "heldref-1", "heldref")
    _op(conn, "orphan-1", "ghost")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                 "VALUES('notask','tr-missing','notask','done',1,1)")
    _op(conn, "notask-1", "notask")
    _chain(conn, "corrupt")
    _op(conn, "corrupt-1", "corrupt", outcome="{")
    _op(conn, "tail", "ok", generation=3)
    conn.commit()


_EXPECTED_VERDICTS = {
    "ok-1": ("deletable", ""), "ok-2": ("deletable", ""),
    "recent-1": ("keep", "not_due"), "active-1": ("keep", "run_active"),
    "attempt-1": ("keep", "attempt_active"), "unknownattempt-1": ("keep", "attempt_active"),
    "pending-1": ("keep", "recovery_pending"), "pending-2": ("keep", "not_due"),
    "verify-1": ("keep", "recovery_pending"), "dirty-1": ("keep", "mutation_unsettled"),
    "outbox-1": ("keep", "delivery_pending"), "sibling-1": ("keep", "task_run_active"),
    "held-1": ("keep", "legal_hold_task"), "heldref-1": ("keep", "legal_hold_task"),
    "orphan-1": ("unknown", "run_missing"), "notask-1": ("unknown", "task_missing"),
    # 结果 JSON 读不出在判定阶段仍是可删，算指纹时降为未知（见删除步骤的测试）。
    "corrupt-1": ("deletable", ""), "tail": ("keep", "table_tail"),
}
_HELD = ("held-task", "session-held")


def test_three_state_verdicts_name_the_blocking_condition(conn):
    _contract_fixture(conn)
    rows = conn.execute(_SELECT).fetchall()
    assert retention._retire_verdicts(conn, rows, cutoff=CUTOFF, held=_HELD) == _EXPECTED_VERDICTS


def test_enforce_deletes_only_contract_rows_and_keeps_unknowns(conn):
    _contract_fixture(conn)
    _enforce(conn)
    before = _ops(conn)
    result = retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=1000,
                                                            held_task_ids=_HELD, now=NOW)
    assert result["complete"] and result["retired_tool_operations"] == 2
    assert _ops(conn) == before - {"ok-1", "ok-2"}
    cycle = _last_cycle(conn)
    assert cycle["mode"] == "enforce" and cycle["rows"] == 2
    assert cycle["unknown"] == {"run_missing": 1, "task_missing": 1, "outcome_unreadable": 1}
    # 墓碑只为真正删掉的行而写。
    assert {row[0] for row in conn.execute("SELECT operation_id FROM tool_operation_tombstones")} == {"ok-1", "ok-2"}


def test_policy_without_task_holds_still_keeps_every_other_blocker(conn):
    _contract_fixture(conn)
    _enforce(conn)
    retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=1000, now=NOW)
    assert _ops(conn) == set(_EXPECTED_VERDICTS) - {"ok-1", "ok-2", "held-1", "heldref-1"}


def _expected_deletable(conn):
    rows = conn.execute(_SELECT).fetchall()
    return {identity for identity, (state, _) in retention._retire_verdicts(conn, rows, cutoff=CUTOFF, held=()).items()
            if state == "deletable"}


@pytest.mark.parametrize("seed", [3, 11, 29])
def test_shadow_cycle_reports_exactly_what_the_first_enforce_cycle_deletes(conn, seed):
    generator = random.Random(seed)
    for index in range(60):
        run = f"run-{index}"
        _chain(conn, run, run_status="created" if generator.random() < 0.25 else "done")
        for position in range(generator.randint(1, 4)):
            # 乱序的结算时间：近期行夹在老行之间，老化窗口在它们处停下。
            settled = NOW - generator.choice((5, 30, 190, 250, 400)) * DAY
            _op(conn, f"{run}-{position}", run, settled=settled, generation=position + 1)
    _op(conn, "tail", "run-0", settled=NOW - 300 * DAY, generation=9)
    conn.commit()
    expected = _expected_deletable(conn)
    assert expected
    everything = _ops(conn)
    for _ in range(200):
        result = retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=7, now=NOW)
        assert "retired_tool_operations" not in result
        if _last_cycle(conn) is not None:
            break
    shadow = _last_cycle(conn)
    assert shadow["mode"] == "shadow" and shadow["rows"] == len(expected)
    assert shadow["digest"] == retention._retire_digest(expected)
    assert _ops(conn) == everything
    for _ in range(400):
        retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=7, now=NOW)
        if _last_cycle(conn)["mode"] == "enforce":
            break
    enforced = _last_cycle(conn)
    assert enforced["mode"] == "enforce"
    assert (enforced["rows"], enforced["digest"]) == (shadow["rows"], shadow["digest"])
    assert _ops(conn) == everything - expected


def test_retirement_writes_tombstones_and_generations_never_go_back(conn):
    _chain(conn, "gen")
    for generation in (1, 2, 3):
        _op(conn, f"g{generation}", "gen", generation=generation)
    _chain(conn, "other")
    _op(conn, "tail", "other", settled=NOW - 10 * DAY)
    conn.commit()
    _enforce(conn)
    retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=100, now=NOW)
    assert not conn.execute("SELECT 1 FROM tool_operations WHERE attempt_id='gen-a1'").fetchall()
    tombstones = {row[0]: row[1:] for row in conn.execute(
        "SELECT operation_id,tool_operation_generation,status,request_fingerprint,settled_at,retired_at "
        "FROM tool_operation_tombstones")}
    assert tombstones == {f"g{generation}": (generation, "SUCCEEDED", tool_operation_request_fingerprint(
        "write_file", f"h-g{generation}", "operation", "ns", f"k-g{generation}"), OLD, NOW)
        for generation in (1, 2, 3)}
    # 旧版本行从未进过高水位表；删除前抬高水位，之后的分配不会回到 1。
    assert next_tool_operation_generation(conn, "gen-a1") == 4


def test_retirement_skips_databases_without_the_new_tables(conn):
    _chain(conn, "ok")
    _op(conn, "ok-1", "ok")
    _op(conn, "tail", "ok")
    conn.execute("DROP TABLE tool_operation_tombstones")
    conn.commit()
    _enforce(conn)
    result = retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=100, now=NOW)
    assert result == {"cursor": 0, "complete": True, "items": 0, "bytes": 0}
    assert _ops(conn) == {"ok-1", "tail"}


# 双轨审查 D-P1-3：表头一条旧操作很晚才结算（/recover 人工核对），settled_at 变成近期；前沿早已越过其后的行，
#   这些行到期后只能靠老化窗口回访。老化窗口按 settled_at 停就会卡在表头一个 audit_days，按 created_at 不会。
def test_a_late_settled_head_row_does_not_stall_retirement_behind_it(conn):
    _chain(conn, "late")
    _op(conn, "late-1", "late", status="UNKNOWN", settled=0)
    _chain(conn, "due")
    _op(conn, "due-1", "due", settled=CUTOFF - 10 * DAY)
    _op(conn, "tail", "due", settled=CUTOFF - 10 * DAY, generation=2)
    conn.commit()
    _enforce(conn)
    # 前一轮 due-1 还没到期：前沿越过全部行，due-1 之后只能由老化窗口回访。
    retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF - 30 * DAY, max_rows=64, now=NOW - 30 * DAY)
    assert _ops(conn) == {"late-1", "due-1", "tail"}
    conn.execute("UPDATE tool_operations SET status='SUCCEEDED', settled_at=? WHERE operation_id='late-1'", (NOW,))
    conn.commit()
    retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=64, now=NOW)
    assert _ops(conn) == {"late-1", "tail"}


def test_task_holds_and_pending_verification_survive_every_history_step(conn):
    _chain(conn, "held", task="held-task")
    _chain(conn, "free")
    for run in ("held", "free"):
        _op(conn, f"{run}-old", run, settled=NOW - 200 * DAY)
        conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,created_at) "
                     "VALUES(?,?,?,?,?,?)", (f"{run}-event", "test", f"{run}-a1", run, "tr-" + run, OLD))
        conn.execute("INSERT INTO llm_call_records(record_id,call_id,owner_id,task_id,status,started_at,finished_at,"
                     "created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (f"{run}-llm", f"{run}-llm", "local/main", "task-" + run if run == "free" else "held-task",
                      "completed", OLD, OLD, OLD))
    conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,created_at) "
                 "VALUES('held-task-event','test','','','tr-held',?)", (OLD,))
    _op(conn, "free-verify", "free", status="FAILED",
        outcome=json.dumps({**_payload("free-verify"), "result": {"effect_outcome": "unknown"}}))
    _op(conn, "tail", "free", settled=NOW - 10 * DAY)
    conn.commit()
    held = ("held-task",)
    retention.slim_terminal_tool_outcomes_step(conn, cutoff=NOW - 30 * DAY, max_rows=100, held_task_ids=held)
    slimmed = {row[0] for row in conn.execute(
        "SELECT operation_id FROM tool_operations WHERE json_extract(outcome_json,'$.retention')='slimmed'")}
    assert slimmed == {"free-old"}
    retention.prune_terminal_runtime_events_step(conn, cutoff=CUTOFF, max_rows=100, held_task_ids=held)
    assert {row[0] for row in conn.execute("SELECT event_id FROM runtime_events")} == {"held-event", "held-task-event"}
    retention.prune_llm_call_records_step(conn, owner_id="local/main", cutoff=CUTOFF, max_rows=100,
                                          held_task_ids=held)
    assert {row[0] for row in conn.execute("SELECT record_id FROM llm_call_records")} == {"held-llm"}
    _enforce(conn)
    retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=100, held_task_ids=held, now=NOW)
    # free 的老行被瘦身后仍可删；待核对的失败操作让整个 run 保留。
    assert _ops(conn) == {"held-old", "free-old", "free-verify", "tail"}
    conn.execute("UPDATE tool_operations SET status='SUCCEEDED', outcome_json='{}' WHERE operation_id='free-verify'")
    conn.commit()
    retention.retire_terminal_tool_operations_step(conn, cutoff=CUTOFF, max_rows=100, held_task_ids=held, now=NOW)
    assert _ops(conn) == {"held-old", "tail"}


def test_retirement_queries_use_indexes(conn):
    _contract_fixture(conn)
    statements = []
    conn.set_trace_callback(statements.append)
    rows = conn.execute(_SELECT).fetchall()
    statements.clear()
    retention._retire_verdicts(conn, rows, cutoff=CUTOFF, held=_HELD)
    conn.set_trace_callback(None)
    selects = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
    assert len(selects) >= 8
    for statement in selects:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
        scans = [detail for detail in plan if detail.startswith("SCAN ") and "CONSTANT ROW" not in detail]
        assert not scans, (statement, plan)


def _managed(tmp_path):
    from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore

    repo = RuntimeRepository(tmp_path / "home" / "runtime.db")
    attempts = {}
    for run_id, task_id in (("business-first", "shared-task"), ("business-next", "shared-task"),
                            ("operation-other", "other-task")):
        record = repo.record_run_creation(owner_id="owner-a", goal="goal " + run_id, conversation_task_id=task_id,
                                          thread_id="thread-" + run_id, run_id=run_id, role="assistant")
        attempts[run_id] = str(record["attempt_id"])
    return repo, ManagedOperationStore(repo), attempts


def test_replayed_retired_operation_is_blocked_by_its_tombstone(tmp_path):
    from agent_py_agent.agent.local_storage.tool_operations import (
        ToolOperationClaimRequest,
        ToolOperationCompletionRequest,
        ToolOperationOwnershipError,
        new_tool_operation_holder,
    )
    from agent_py_agent.agent.tooling.tool_operation_coordinator import (
        ToolOperationExecutionRequest,
        execute_tool_operation,
    )

    repo, store, attempts = _managed(tmp_path)
    now = time.time()
    request = ToolOperationClaimRequest(
        owner_id="owner-a", run_id="business-first", task_id="shared-task",
        operation_id="op:business-item:retired", tool="write_file", args_hash="original-args",
        idempotency_key="same-item", idempotency_scope="business", idempotency_namespace="write_file",
        holder=new_tool_operation_holder(), lease_expires_at=now + 3600, attempt_id=attempts["business-first"])
    first = store.claim_tool_operation(request)
    assert first.action == "execute"
    store.finish_tool_operation(ToolOperationCompletionRequest(
        owner_id="owner-a", run_id=request.run_id, operation_id=request.operation_id,
        holder_id=first.record.holder_id, generation=first.record.generation, status="succeeded",
        result={"schema_version": "tool_execution_result.v1", "ok": True}))
    # 原执行轮结束；另一个仍在执行的操作占着表尾。
    tail = store.claim_tool_operation(replace(request, run_id="business-next", operation_id="op:business-item:tail",
                                              idempotency_key="tail", attempt_id=attempts["business-next"],
                                              holder=new_tool_operation_holder()))
    assert tail.action == "execute"
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET status='done' WHERE run_id='business-first'")
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=? WHERE attempt_id=?",
                     (now, attempts["business-first"]))
    conn = sqlite3.connect(repo.db_path)
    try:
        _enforce(conn)
        result = retention.retire_terminal_tool_operations_step(conn, cutoff=time.time() + 1, max_rows=100,
                                                                now=time.time())
        assert result["retired_tool_operations"] == 1
        assert conn.execute("SELECT 1 FROM tool_operations WHERE operation_id=?",
                            (request.operation_id,)).fetchone() is None
    finally:
        conn.close()
    replayed = replace(request, run_id="business-next", attempt_id=attempts["business-next"],
                       holder=new_tool_operation_holder())
    claim = store.claim_tool_operation(replayed)
    assert claim.action == "replay" and claim.record.run_id == "business-first"
    assert claim.record.attempt_id == attempts["business-first"] and claim.record.status == "succeeded"
    changed = store.claim_tool_operation(replace(replayed, args_hash="changed"))
    assert changed.action == "conflict" and "retired" in changed.reason
    with pytest.raises(ToolOperationOwnershipError):
        store.claim_tool_operation(replace(replayed, idempotency_scope="operation", run_id="operation-other",
                                           task_id="other-task", attempt_id=attempts["operation-other"]))

    def unexpected():
        raise AssertionError("墓碑命中后不应重跑 handler")

    outcome = execute_tool_operation(ToolOperationExecutionRequest(
        store=store, store_required=True, owner_id="owner-a", run_id="business-next", task_id="shared-task",
        operation_id=request.operation_id, tool_name="write_file", args_hash="original-args",
        idempotency_key="same-item", idempotency_scope="business", idempotency_namespace="write_file",
        timeout_seconds=10, invoke=unexpected, attempt_id=attempts["business-next"], resource_scopes=()))
    assert outcome.handler_executed is False
    assert outcome.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    # 墓碑命中不建新行。
    with repo._runtime_connection() as conn:
        assert conn.execute("SELECT count(*) FROM tool_operations WHERE operation_id=?",
                            (request.operation_id,)).fetchone()[0] == 0


# 双轨审查 D-P1-2：默认策略下 30 天瘦身先于 90 天删除。瘦身保留请求身份，瘦身后的活行与随后的墓碑都按原身份判重放
#   （结果已不在，读口返回结果未知），换了输入仍判冲突；handler 都不重跑。
def test_slimmed_then_retired_operation_still_replays_its_own_identity(tmp_path):
    from agent_py_agent.agent.local_storage.tool_operations import (
        ToolOperationClaimRequest,
        ToolOperationCompletionRequest,
        new_tool_operation_holder,
    )
    from agent_py_agent.agent.tooling.tool_operation_coordinator import (
        ToolOperationExecutionRequest,
        execute_tool_operation,
    )

    repo, store, attempts = _managed(tmp_path)
    now = time.time()
    request = ToolOperationClaimRequest(
        owner_id="owner-a", run_id="business-first", task_id="shared-task",
        operation_id="op:business-item:slimmed", tool="write_file", args_hash="original-args",
        idempotency_key="same-item", idempotency_scope="business", idempotency_namespace="write_file",
        holder=new_tool_operation_holder(), lease_expires_at=now + 3600, attempt_id=attempts["business-first"])
    first = store.claim_tool_operation(request)
    assert first.action == "execute"
    store.finish_tool_operation(ToolOperationCompletionRequest(
        owner_id="owner-a", run_id=request.run_id, operation_id=request.operation_id,
        holder_id=first.record.holder_id, generation=first.record.generation, status="succeeded",
        result={"schema_version": "tool_execution_result.v1", "ok": True}))
    tail = store.claim_tool_operation(replace(request, run_id="business-next", operation_id="op:business-item:tail",
                                              idempotency_key="tail", attempt_id=attempts["business-next"],
                                              holder=new_tool_operation_holder()))
    assert tail.action == "execute"
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET status='done' WHERE run_id='business-first'")
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=? WHERE attempt_id=?",
                     (now, attempts["business-first"]))
    replayed = replace(request, run_id="business-next", attempt_id=attempts["business-next"],
                       holder=new_tool_operation_holder())

    def unexpected():
        raise AssertionError("身份相同只重放，不应重跑 handler")

    def execute():
        return execute_tool_operation(ToolOperationExecutionRequest(
            store=store, store_required=True, owner_id="owner-a", run_id="business-next", task_id="shared-task",
            operation_id=request.operation_id, tool_name="write_file", args_hash="original-args",
            idempotency_key="same-item", idempotency_scope="business", idempotency_namespace="write_file",
            timeout_seconds=10, invoke=unexpected, attempt_id=attempts["business-next"], resource_scopes=()))

    conn = sqlite3.connect(repo.db_path)
    try:
        assert retention.slim_terminal_tool_outcomes_step(conn, cutoff=time.time() + 1, max_rows=100)["slimmed"] == 1
        conn.commit()
    finally:
        conn.close()
    assert store.claim_tool_operation(replayed).action == "replay"
    assert store.claim_tool_operation(replace(replayed, args_hash="changed")).action == "conflict"
    outcome = execute()
    assert outcome.handler_executed is False and outcome.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    conn = sqlite3.connect(repo.db_path)
    try:
        _enforce(conn)
        assert retention.retire_terminal_tool_operations_step(
            conn, cutoff=time.time() + 1, max_rows=100, now=time.time())["retired_tool_operations"] == 1
    finally:
        conn.close()
    claim = store.claim_tool_operation(replayed)
    assert claim.action == "replay" and claim.record.run_id == "business-first"
    changed = store.claim_tool_operation(replace(replayed, args_hash="changed"))
    assert changed.action == "conflict" and "retired" in changed.reason
    outcome = execute()
    assert outcome.handler_executed is False and outcome.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
