"""W2 P1-2 回归测试：effect_outcome 与 effect_source_ref 经执行器、外置索引、carried 恢复与操作核验全链路无损往返，含 precheck 明细。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core._tool_loop_service import (
    ToolCallRecordParams,
    _record_tool_call,
)
from agent_py_agent.agent.agent_core.tool_call_archive_record import (
    archive_tool_call_record,
    archive_tool_output_projection,
)
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.memory_archive.compact_tool_output_refs import (
    CarriedIndexSource,
    carried_tool_call_records,
    carried_tool_call_records_for_requests,
    tool_source_refs,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    ToolAvailability,
    ToolHandlerOutcome,
)
from agent_py_agent.agent.tooling.operation_verification import (
    build_operation_verification,
)
from agent_py_agent.agent.tooling.runtime_contracts import (
    ToolCall,
    ToolFailureFacts,
    ToolOperation,
    ToolResult,
)
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    execute_canonical_test_call,
    make_test_model_spec,
    make_test_runtime_policy,
    runtime_snapshot_for_tools,
)
from agent_py_agent.tests.test_tool_output_externalizer import _tool_loop_params


class _SampleMutatingTool(BaseTool):
    def __init__(self, *, outcome_fn=None, validator_fn=None, precheck_fn=None, approval_mode="never") -> None:
        self.model_spec = make_test_model_spec(
            "sample_mutator",
            input_schema={"type": "object", "properties": {"target": {"type": "string"}}},
        )
        self.runtime_policy = make_test_runtime_policy(
            effect="mutating",
            approval_mode=approval_mode,
        )
        self._outcome_fn = outcome_fn
        self._validator_fn = validator_fn
        self._precheck_fn = precheck_fn

    def validate_invocation(self, arguments, context):
        if self._validator_fn is not None:
            return self._validator_fn(arguments, context)
        return None

    def precheck_availability(self):
        if self._precheck_fn is not None:
            return self._precheck_fn()
        return ToolAvailability.ready()

    def execute(self, params):
        return self._outcome_fn(params)


def _loop_params(snapshot, *, request_id: str, run_id: str, turn_id: str) -> ToolLoopExecuteParams:
    base = _tool_loop_params(request_id=request_id, run_id=run_id, task_id="task-1")
    return replace(
        base,
        attempt_id="attempt-1",
        tool_runtime_snapshot=snapshot,
        task_attributes={"conversation_request_id": request_id},
    )


@pytest.mark.parametrize("archive_threshold", [1, 100_000])
def test_prehandler_not_started_survives_externalizer_and_transient_resume(tmp_path: Path, archive_threshold: int):
    def refuse_before_side_effect(_args, _ctx):
        return ToolHandlerOutcome(
            "sample_mutator",
            False,
            "容量已满，本次未启动子代理",
            error_code="SUBAGENT_CAPACITY_EXCEEDED",
            effect_outcome="not_started",
            effect_source_ref="capacity-ledger://owner/slot-check",
            result_envelope={
                "tool_operation": {
                    "operation_id": "op-refused-1",
                    "status": "failed",
                    "action": "dispatch",
                    "reconciliation_source_ref": "capacity-ledger://owner/slot-check",
                },
                "error_details": {"limit": 10, "owner": "local/main"},
            },
            next_action="等待现有任务结束后再创建。",
        )

    tool = _SampleMutatingTool(validator_fn=refuse_before_side_effect)
    snapshot = runtime_snapshot_for_tools({"sample_mutator": tool}, run_id="run-resume")
    params = _loop_params(snapshot, request_id="req-conv-1", run_id="run-resume", turn_id="turn-1")
    agent = SimpleNamespace(
        root=tmp_path,
        tools=SimpleNamespace(runtime_snapshot=lambda: snapshot),
        config=AgentConfig(tool_output_externalize_min_chars=archive_threshold),
    )

    execution = execute_canonical_test_call(
        tmp_path,
        tools={"sample_mutator": tool},
        tool_name="sample_mutator",
        arguments={"target": "item-a"},
        run_id="run-resume",
        output_archiver=lambda call, outcome: archive_tool_output_projection(agent, params, call, outcome),
    )
    result = execution.result
    assert result.effect_outcome == "not_started"
    assert result.effect_source_ref == "capacity-ledger://owner/slot-check"
    _record_tool_call(agent, ToolCallRecordParams(params, 1, 0, execution.call, result))

    index_path = tmp_path / "blobs" / "tool_outputs" / "index.jsonl"
    rows = [json.loads(line) for line in index_path.read_text(encoding="utf-8").splitlines() if line]
    assert len(rows) == 1
    assert rows[0]["effect_outcome"] == "not_started"
    assert rows[0]["effect_source_ref"] == "capacity-ledger://owner/slot-check"
    assert rows[0]["tool_operation"]["effect_outcome"] == "not_started"
    assert rows[0]["tool_operation"]["effect_source_ref"] == "capacity-ledger://owner/slot-check"

    # 模拟 provider_transient_resume 后由磁盘索引恢复 carried records 并做操作核验。
    recovered = carried_tool_call_records(tmp_path, {"conversation_request_id": "req-conv-1"})
    assert len(recovered) == 1
    assert recovered[0]["effect_outcome"] == "not_started"
    assert recovered[0]["effect_source_ref"] == "capacity-ledger://owner/slot-check"

    scoped_read = carried_tool_call_records_for_requests(
        [CarriedIndexSource(tmp_path, "owner_index")], ["req-conv-1"],
    )
    assert len(scoped_read.records) == 1
    assert scoped_read.records[0]["effect_outcome"] == "not_started"
    assert scoped_read.records[0]["effect_source_ref"] == "capacity-ledger://owner/slot-check"

    bucket_key = "tool_outputs" if archive_threshold == 1 else "tool_calls"
    refs = tool_source_refs(tmp_path, {"conversation_request_id": "req-conv-1"})[bucket_key]
    assert refs[0]["effect_outcome"] == "not_started"
    assert refs[0]["effect_source_ref"] == "capacity-ledger://owner/slot-check"

    verification = build_operation_verification(agent, recovered)
    assert verification["operations"][0]["verification_status"] == "not_started"
    assert verification["counts"]["not_started"] == 1
    assert verification["counts"]["failed"] == 0


@pytest.mark.parametrize(
    ("case_kind", "expected_effect", "expected_ref"),
    [
        ("confirmed", "confirmed", "tx://committed/99"),
        ("unknown", "unknown", "receipt://pending/88"),
        ("failed", "failed", "receipt://deterministic-fail/77"),
    ],
)
def test_settled_effect_outcomes_round_trip_through_index(
    tmp_path: Path, case_kind: str, expected_effect: str, expected_ref: str,
):
    def run_handler(_args):
        if case_kind == "confirmed":
            return ToolHandlerOutcome(
                "sample_mutator",
                True,
                "updated target",
                handler_executed=True,
                effect_source_ref=expected_ref,
                result_envelope={
                    "tool_operation": {
                        "operation_id": "op-case-1",
                        "status": "succeeded",
                        "reconciliation_source_ref": expected_ref,
                    }
                },
            )
        if case_kind == "unknown":
            return ToolHandlerOutcome(
                "sample_mutator",
                False,
                "gateway timed out",
                error_code="TOOL_TIMEOUT",
                handler_executed=True,
                effect_outcome="unknown",
                effect_source_ref=expected_ref,
                result_envelope={
                    "tool_operation": {
                        "operation_id": "op-case-2",
                        "status": "unknown",
                        "reconciliation_source_ref": expected_ref,
                    }
                },
            )
        return ToolHandlerOutcome(
            "sample_mutator",
            False,
            "validation rejected cleanly",
            error_code="TOOL_EXECUTION_FAILED",
            handler_executed=True,
            effect_outcome="failed",
            effect_source_ref=expected_ref,
            result_envelope={
                "tool_operation": {
                    "operation_id": "op-case-3",
                    "status": "failed",
                    "reconciliation_source_ref": expected_ref,
                }
            },
        )

    tool = _SampleMutatingTool(outcome_fn=run_handler)
    snapshot = runtime_snapshot_for_tools({"sample_mutator": tool}, run_id="run-variants")
    params = _loop_params(snapshot, request_id=f"req-{case_kind}", run_id="run-variants", turn_id="turn-1")
    agent = SimpleNamespace(
        root=tmp_path,
        tools=SimpleNamespace(runtime_snapshot=lambda: snapshot),
        config=AgentConfig(tool_output_externalize_min_chars=1),
    )
    execution = execute_canonical_test_call(
        tmp_path,
        tools={"sample_mutator": tool},
        tool_name="sample_mutator",
        arguments={"target": "v"},
        run_id="run-variants",
        output_archiver=lambda call, outcome: archive_tool_output_projection(agent, params, call, outcome),
    )
    _record_tool_call(agent, ToolCallRecordParams(params, 1, 0, execution.call, execution.result))
    recovered = carried_tool_call_records(tmp_path, {"conversation_request_id": f"req-{case_kind}"})
    assert len(recovered) == 1
    assert recovered[0]["effect_outcome"] == expected_effect
    assert recovered[0]["effect_source_ref"] == expected_ref


def test_preauth_cancelled_call_persists_not_started_fallback(tmp_path: Path):
    tool = _SampleMutatingTool(outcome_fn=lambda _a: ToolHandlerOutcome("sample_mutator", True, "unreachable"))
    token = CancellationToken()
    token.cancel()
    snapshot = runtime_snapshot_for_tools({"sample_mutator": tool}, run_id="run-cancel")
    params = _loop_params(snapshot, request_id="req-cancel", run_id="run-cancel", turn_id="turn-1")
    agent = SimpleNamespace(
        root=tmp_path,
        tools=SimpleNamespace(runtime_snapshot=lambda: snapshot),
        config=AgentConfig(tool_output_externalize_min_chars=100_000),
    )
    execution = execute_canonical_test_call(
        tmp_path,
        tools={"sample_mutator": tool},
        tool_name="sample_mutator",
        arguments={"target": "v"},
        run_id="run-cancel",
        cancellation_token=token,
    )
    assert execution.result.status == "cancelled"
    assert execution.result.effect_outcome == "not_started"
    _record_tool_call(agent, ToolCallRecordParams(params, 1, 0, execution.call, execution.result))
    recovered = carried_tool_call_records(tmp_path, {"conversation_request_id": "req-cancel"})
    assert len(recovered) == 1
    assert recovered[0]["effect_outcome"] == "not_started"


def test_archive_passthrough_fields_preserved_without_polluting_clean_success(tmp_path: Path):
    call = canonical_history_call("sample_mutator", {"target": "x"}, call_id="c-pass", run_id="r-pass")
    params = replace(
        _tool_loop_params(request_id="req-pass", run_id="r-pass", task_id="t1"),
        attempt_id="a1",
        task_attributes={"conversation_request_id": "req-pass"},
    )
    agent = SimpleNamespace(root=tmp_path, config=AgentConfig(tool_output_externalize_min_chars=1))

    failed_result = ToolResult.failed(
        call,
        "provider rejected request",
        error_code="TOOL_EXECUTION_FAILED",
        failure_stage="execution",
        facts=ToolFailureFacts(
            handler_executed=True,
            effect_outcome="not_started",
            effect_source_ref="provider://op-9",
            operation=ToolOperation(
                operation_id="op-9",
                idempotency_key="idem-9",
                args_hash=call.args_hash,
                status="failed",
                handler_executed=True,
                effect_outcome="not_started",
                effect_source_ref="provider://op-9",
            ),
            metadata={
                "next_action": "check target parameter",
                "error_details": {"errno": 13, "api_key": "raw-secret-token-value"},
                "handler_details": {"next_action": "check target parameter"},
            },
        ),
    )
    rec = archive_tool_call_record(agent, ToolCallRecordParams(params, 1, 0, call, failed_result))
    envelope = rec["tool_result_envelope"]
    for key in (
        "effect_outcome",
        "effect_source_ref",
        "failure_stage",
        "next_action",
        "recovery_hint",
        "recommended_action",
        "retryable",
        "error_details",
    ):
        assert key in rec, f"missing passthrough field in output_record: {key}"
        assert key in envelope, f"missing passthrough field in tool_result_envelope: {key}"
    assert envelope["effect_outcome"] == "not_started"
    assert envelope["effect_source_ref"] == "provider://op-9"
    assert envelope["error_details"]["errno"] == 13
    assert "raw-secret-token-value" not in json.dumps(envelope)

    # 健康的 ok=True 空信封不应写入多余失败 passthrough 键。
    ok_call = replace(call, call_id="c-ok")
    ok_result = ToolResult.succeeded(ok_call, "ok")
    ok_rec = archive_tool_call_record(agent, ToolCallRecordParams(params, 1, 1, ok_call, ok_result))
    assert "tool_result_envelope" not in ok_rec or ok_rec["tool_result_envelope"] == {}


def test_precheck_availability_exception_includes_sanitized_compact_detail(tmp_path: Path):
    def broken_precheck():
        raise RuntimeError("socket disconnected while reading sk-live-secret-token-abcdef123456")

    tool = _SampleMutatingTool(precheck_fn=broken_precheck, approval_mode="always")
    execution = execute_canonical_test_call(
        tmp_path,
        tools={"sample_mutator": tool},
        tool_name="sample_mutator",
        arguments={"target": "x"},
        run_id="run-precheck",
    )
    assert execution.decision.status == "deny"
    reason = execution.decision.evidence["reason"]
    assert "RuntimeError" in reason
    assert "socket disconnected" in reason
    assert "sk-live-secret-token-abcdef123456" not in reason
