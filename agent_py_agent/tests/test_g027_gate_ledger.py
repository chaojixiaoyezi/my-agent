from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.tool_call_runtime import (
    ToolCallRuntimeRequest,
    execute_traced_tool_call,
)
from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallExecuteParams
from agent_py_agent.agent.io.sqlite_scope import (
    SQLiteCommitDurability,
    sqlite_commit_durability,
    sqlite_connection_reuse,
)
from agent_py_agent.agent.local_storage import LocalStore, RuntimeGateLedgerRecord
from agent_py_agent.agent.settings.runtime_guard_config import RuntimeGuardPolicy
from agent_py_agent.agent.tooling.models import BaseTool, ToolHandlerOutcome
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.tooling.runtime_contracts import tool_arguments_hash
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    make_test_model_spec,
    make_test_protocol_snapshot,
    make_test_runtime_policy,
    runtime_snapshot_for_tools,
)

RUN_ID = "run-g027"
TASK_ID = "task-g027"
LEDGER_RECORD_COUNT = 400
CLOCK_NOW = 10_000.0
MAX_CALLS = 12
WINDOW_SECONDS = 60
FAILURE_THRESHOLD = 3
# 历史账本限速聚合不依赖 parameters_json / runtime_gate_json；即便单次派发涉及当次 1 条记录的读写，最多也只解析这 2 列各 1 次。
MAX_LEDGER_JSON_PARSES_PER_DISPATCH = 2


class _RateProbe(BaseTool):
    model_spec = make_test_model_spec(
        "rate_probe",
        input_schema={
            "type": "object",
            "properties": {"case": {"type": "string"}},
            "required": ["case"],
            "additionalProperties": False,
        },
    )
    runtime_policy = make_test_runtime_policy("read_only")

    def __init__(self) -> None:
        self.calls = 0

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        self.calls += 1
        return ToolHandlerOutcome("rate_probe", True, f"ok:{params['case']}")


def _host_policy() -> RuntimeGuardPolicy:
    return RuntimeGuardPolicy(
        tool_rate_max_calls=MAX_CALLS,
        tool_rate_window_seconds=WINDOW_SECONDS,
        tool_circuit_failure_threshold=FAILURE_THRESHOLD,
        tool_circuit_backoff_seconds=(10, 20, 30),
        tool_rate_max_records=256,
    )


def _seed_400_ledger_records(store: LocalStore) -> None:
    specs: list[tuple[str, str, float]] = []
    # 354 条较早历史记录（窗口外），凑足同一 run 下 400 条合成门账本
    for idx in range(354):
        specs.append((f"bg-{idx % 16}", "done", CLOCK_NOW - 1200.0 + idx * 2.0))
    # 11 条窗口内记录：再调 1 次即第 12 次（未超 max_calls=12，应放行）
    for idx in range(MAX_CALLS - 1):
        specs.append(("under_limit", "done", CLOCK_NOW - 30.0 + idx))
    # 12 条窗口内记录：窗口内已有调用数刚好到上限 max_calls=12（最早 1 条在 CLOCK_NOW - 25，应拒绝）
    for idx in range(MAX_CALLS):
        specs.append(("at_limit", "done", CLOCK_NOW - 25.0 + idx))
    # 16 条窗口内记录：窗口内已有调用数超过上限 16 > max_calls=12（最早 1 条在 CLOCK_NOW - 20，应拒绝）
    for idx in range(MAX_CALLS + 4):
        specs.append(("over_limit", "done", CLOCK_NOW - 20.0 + idx))
    # 3 条窗口内连续失败：达到 failure_threshold=3（最后 1 条在 CLOCK_NOW - 1，应触发熔断拒绝）
    for idx in range(FAILURE_THRESHOLD):
        specs.append(("circuit_open", "failed", CLOCK_NOW - 3.0 + idx))
    # 4 条带同时间戳尾部的记录：3 次失败后在同时间戳以更大 operation_id 成功恢复（验证排序未变，应放行）
    specs.append(("recovered_tie", "failed", CLOCK_NOW - 5.0))
    specs.append(("recovered_tie", "failed", CLOCK_NOW - 4.0))
    specs.append(("recovered_tie", "failed", CLOCK_NOW - 4.0))
    specs.append(("recovered_tie", "done", CLOCK_NOW - 4.0))

    assert len(specs) == LEDGER_RECORD_COUNT

    with sqlite_connection_reuse(), sqlite_commit_durability(SQLiteCommitDurability.POST_EFFECT):
        for idx, (case_name, status, created_at) in enumerate(specs):
            arguments = {"case": case_name}
            store.record_runtime_gate_ledger(
                RuntimeGateLedgerRecord(
                    run_id=RUN_ID,
                    task_id=TASK_ID,
                    operation_id=f"op-{idx:04d}",
                    tool="rate_probe",
                    parameters={"case": case_name, "seq": idx},
                    runtime_gate={
                        "gate": "runtime_tool_gateway",
                        "allowed": status == "done",
                        "seq": idx,
                    },
                    idempotency_key=f"idem-{idx:04d}",
                    args_hash=tool_arguments_hash(arguments),
                    result_ref=f"artifact://{RUN_ID}/op-{idx:04d}",
                    status=status,
                    created_at=created_at,
                )
            )


def _stored_ledger_json_texts(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT parameters_json, runtime_gate_json FROM runtime_gate_ledger WHERE run_id = ?",
            (RUN_ID,),
        ).fetchall()
    assert len(rows) == LEDGER_RECORD_COUNT
    texts: set[str] = set()
    for parameters_json, runtime_gate_json in rows:
        texts.add(str(parameters_json))
        texts.add(str(runtime_gate_json))
    return texts


@contextmanager
def _runtime_dispatcher(tmp_path: Path):
    probe = _RateProbe()
    registry = ToolRegistry(
        ToolRegistryParams(
            workspace_root=tmp_path,
            max_chars=1000,
            max_entries=20,
            max_matches=20,
            web_max_chars=1000,
            http_timeout=5,
            catalog_limit=20,
            retrieval_limit=3,
            vector_search_enabled=False,
            defer_mcp_connect=True,
            runtime_guard_policy=_host_policy(),
            operation_store_required=False,
        )
    )
    try:
        registry.register(probe)
        snapshot = runtime_snapshot_for_tools(
            {"rate_probe": probe},
            run_id=RUN_ID,
            allowed_tools=["rate_probe"],
        )

        def dispatch(ledger_store: object, *, case_name: str, call_suffix: str):
            probe.calls = 0
            params = ToolLoopExecuteParams(
                user_prompt="",
                memories=[],
                runtime_injections=[],
                prompt_files=[],
                tool_catalog_section="",
                tool_recommendations_section="",
                tool_context=[],
                effective_on_chunk=None,
                allowed_tools=["rate_probe"],
                write_boundary={},
                task_attributes=None,
                context_scope="default",
                source="run",
                request_id="req-g027",
                run_id=RUN_ID,
                task_id=TASK_ID,
                one_shot_tool_calls=set(),
                executed_tools=[],
                archive_tool_calls=[],
                tool_runtime_snapshot=snapshot,
                tool_protocol_snapshot=make_test_protocol_snapshot(run_id=RUN_ID),
            )
            call = canonical_test_call(
                snapshot,
                "rate_probe",
                {"case": case_name},
                call_id=f"call-{call_suffix}",
                operation_id=f"op-dispatch-{call_suffix}",
                idempotency_key=f"idem-dispatch-{call_suffix}",
            )
            agent = SimpleNamespace(root=tmp_path, tools=registry, local_store=ledger_store)
            execution = execute_traced_tool_call(
                ToolCallRuntimeRequest(
                    agent=agent,
                    request=ToolCallExecuteParams(params, 1, 1, call),
                    call=call,
                )
            )
            return execution, probe.calls

        yield dispatch
    finally:
        registry.close_mcp_clients()


def test_tool_dispatch_does_not_parse_gate_ledger_json_columns(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_py_agent.agent.tooling.action_policy.time",
        SimpleNamespace(time=lambda: CLOCK_NOW),
    )
    db_path = tmp_path / "local.db"
    store = LocalStore(db_path, enable_fts=False)
    _seed_400_ledger_records(store)
    ledger_json_texts = _stored_ledger_json_texts(db_path)

    with _runtime_dispatcher(tmp_path) as dispatch:
        real_loads = json.loads
        ledger_json_parses = 0

        def counting_loads(raw, *args, **kwargs):
            nonlocal ledger_json_parses
            if isinstance(raw, str) and raw in ledger_json_texts:
                ledger_json_parses += 1
            return real_loads(raw, *args, **kwargs)

        monkeypatch.setattr(json, "loads", counting_loads)

        execution, handler_calls = dispatch(
            store,
            case_name="under_limit",
            call_suffix="count",
        )

    assert execution.result.ok is True
    assert handler_calls == 1
    assert ledger_json_parses <= MAX_LEDGER_JSON_PARSES_PER_DISPATCH


def test_tool_dispatch_rate_limit_decisions_match_across_400_records(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_py_agent.agent.tooling.action_policy.time",
        SimpleNamespace(time=lambda: CLOCK_NOW),
    )
    db_path = tmp_path / "local.db"
    store = LocalStore(db_path, enable_fts=False)
    _seed_400_ledger_records(store)
    assert len(store.list_runtime_gate_ledger(run_id=RUN_ID, limit=500)) == LEDGER_RECORD_COUNT

    # 修前对照基线：聚合入口拿到的是整行 list_runtime_gate_ledger 读出的同样 400 条记录
    full_row_store = SimpleNamespace(list_runtime_gate_ledger=store.list_runtime_gate_ledger,
                                     list_runtime_gate_rate_limit_rows=store.list_runtime_gate_ledger)

    with _runtime_dispatcher(tmp_path) as dispatch:
        for case_name in ("under_limit", "at_limit", "over_limit", "circuit_open", "recovered_tie"):
            actual_exec, actual_calls = dispatch(
                store,
                case_name=case_name,
                call_suffix=f"actual-{case_name}",
            )
            baseline_exec, baseline_calls = dispatch(
                full_row_store,
                case_name=case_name,
                call_suffix=f"actual-{case_name}",
            )
            assert actual_calls == baseline_calls
            assert actual_exec.decision.status == baseline_exec.decision.status
            assert actual_exec.decision.reason_codes == baseline_exec.decision.reason_codes
            assert actual_exec.decision.evidence == baseline_exec.decision.evidence
            assert actual_exec.result.ok == baseline_exec.result.ok
            assert actual_exec.result.error_code == baseline_exec.result.error_code
            assert actual_exec.result.handler_executed == baseline_exec.result.handler_executed
            assert actual_exec.result.output == baseline_exec.result.output

        # 1. 第 12 次调用（前有 11 条）：放行
        allow_exec, allow_calls = dispatch(
            store, case_name="under_limit", call_suffix="verify-under"
        )
        assert allow_exec.decision.status == "allow"
        assert allow_exec.decision.reason_codes == ()
        assert allow_exec.result.ok is True
        assert allow_exec.result.handler_executed is True
        assert allow_calls == 1

        # 2. 窗口内已有 12 条（刚好到上限 max_calls=12）：拒绝且原因为 TOOL_RATE_LIMIT_EXCEEDED
        at_exec, at_calls = dispatch(
            store, case_name="at_limit", call_suffix="verify-at"
        )
        assert at_exec.decision.status == "deny"
        assert at_exec.decision.reason_codes == ("TOOL_RATE_LIMIT_EXCEEDED",)
        assert at_exec.result.ok is False
        assert at_exec.result.error_code == "TOOL_RATE_LIMIT_EXCEEDED"
        assert at_exec.result.handler_executed is False
        assert at_calls == 0
        assert (
            at_exec.result.output
            == "Tool execution was blocked before the handler ran: TOOL_RATE_LIMIT_EXCEEDED"
        )
        at_finding = at_exec.decision.evidence["gate"]["findings"][0]
        assert at_finding["code"] == "TOOL_RATE_LIMIT_EXCEEDED"
        assert at_finding["evidence"]["attempts_in_window"] == MAX_CALLS
        assert at_finding["evidence"]["retry_after_seconds"] == 35.0
        assert "已调用 12 次,触发频率上限" in at_finding["message"]

        # 3. 窗口内已有 16 条（超过上限 16 > max_calls=12）：拒绝且原因为 TOOL_RATE_LIMIT_EXCEEDED
        over_exec, over_calls = dispatch(
            store, case_name="over_limit", call_suffix="verify-over"
        )
        assert over_exec.decision.status == "deny"
        assert over_exec.decision.reason_codes == ("TOOL_RATE_LIMIT_EXCEEDED",)
        assert over_exec.result.ok is False
        assert over_exec.result.error_code == "TOOL_RATE_LIMIT_EXCEEDED"
        assert over_exec.result.handler_executed is False
        assert over_calls == 0
        assert (
            over_exec.result.output
            == "Tool execution was blocked before the handler ran: TOOL_RATE_LIMIT_EXCEEDED"
        )
        over_finding = over_exec.decision.evidence["gate"]["findings"][0]
        assert over_finding["code"] == "TOOL_RATE_LIMIT_EXCEEDED"
        assert over_finding["evidence"]["attempts_in_window"] == MAX_CALLS + 4
        assert over_finding["evidence"]["retry_after_seconds"] == 40.0
        assert "已调用 16 次,触发频率上限" in over_finding["message"]

        # 4. 连续失败 3 次（刚好到熔断上限 failure_threshold=3）：拒绝且原因为 TOOL_CIRCUIT_OPEN
        circuit_exec, circuit_calls = dispatch(
            store, case_name="circuit_open", call_suffix="verify-circuit"
        )
        assert circuit_exec.decision.status == "deny"
        assert circuit_exec.decision.reason_codes == ("TOOL_CIRCUIT_OPEN",)
        assert circuit_exec.result.ok is False
        assert circuit_exec.result.error_code == "TOOL_CIRCUIT_OPEN"
        assert circuit_exec.result.handler_executed is False
        assert circuit_calls == 0
        assert (
            circuit_exec.result.output
            == "Tool execution was blocked before the handler ran: TOOL_CIRCUIT_OPEN"
        )
        circuit_finding = circuit_exec.decision.evidence["gate"]["findings"][0]
        assert circuit_finding["code"] == "TOOL_CIRCUIT_OPEN"
        assert circuit_finding["evidence"]["consecutive_failures"] == FAILURE_THRESHOLD
        assert circuit_finding["evidence"]["retry_after_seconds"] == 9.0
        assert "连续失败 3 次,已临时熔断" in circuit_finding["message"]

        # 5. 同时间戳末尾成功恢复：按 (created_at ASC, operation_id ASC) 重放后放行
        tie_exec, tie_calls = dispatch(
            store, case_name="recovered_tie", call_suffix="verify-tie"
        )
        assert tie_exec.decision.status == "allow"
        assert tie_exec.result.ok is True
        assert tie_calls == 1
