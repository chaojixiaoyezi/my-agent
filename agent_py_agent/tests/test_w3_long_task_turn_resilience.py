"""W3 长期任务防早退与轮内自愈韧性验证（覆盖 C1-C9 / A10 / A / B2 / CP-6）。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent import turn_end
from agent_py_agent.agent.agent_core import _tool_loop_service
from agent_py_agent.agent.agent_core._finalization_service import (
    BuildAgentRunResultParams,
    FinalizationService,
)
from agent_py_agent.agent.agent_core._runtime_params import FinalizeContext, ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.readonly_stall_guard import (
    is_readonly_stall_halt,
    record_readonly_stall,
)
from agent_py_agent.agent.agent_core.tool_guard.identical_failure import (
    IdenticalFailureStreak,
    describe_tool_error_code,
    identical_failure_closeout_text,
)
from agent_py_agent.agent.agent_core.tool_loop.response_decision import (
    ToolLoopRepairCounters,
    ToolLoopResponseDecisionRequest,
    _cumulative_repair_limit,
    _invalid_tool_arguments_decision,
    _no_tool_calls_decision,
    _NoToolCallsRequest,
    _protocol_violation_decision,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.errors import (
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransientError,
)
from agent_py_agent.agent.backends.tool_protocol_adapter import ToolProtocolViolation
from agent_py_agent.agent.conversation.host_notices import HostNotice
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.request_context import (
    GatewayAskRunContext,
    GatewayConversationContext,
)
from agent_py_agent.agent.gateway_parts.request_errors import UserReplyUnavailableError
from agent_py_agent.agent.gateway_parts.request_history import persist_gateway_assistant_result
from agent_py_agent.agent.gateway_parts.response_renderer import project_gateway_stream_chunk
from agent_py_agent.agent.settings.runtime_guard_config import RuntimeGuardPolicy
from agent_py_agent.agent.tooling.runtime_contracts import (
    ToolCall,
    ToolFailureFacts,
    ToolResult,
)
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_protocol_snapshot,
    make_test_runtime_policy,
    runtime_snapshot_for_model_specs,
)


def _make_agent(tmp_path: Path, **config_overrides) -> SimpleNamespace:
    defaults = {
        "agent_name": "test-w3",
        "enable_tools": True,
        "auto_save_memory": False,
        "tool_loop_cumulative_repair_limit": 10,
        "tool_loop_invalid_argument_repair_limit": 3,
        "model_empty_response_repair_count": 3,
    }
    defaults.update(config_overrides)
    cfg = SimpleNamespace(**defaults)
    return SimpleNamespace(config=cfg, session_id="sess-w3", root=tmp_path, subagents=SimpleNamespace(runtime_db=None))


def _make_params(
    *,
    snapshot=None,
    executed_tools=None,
    fresh_successful_tools=None,
    task_attributes=None,
    live_archive_state=None,
    hard_halt_enabled: bool = False,
    context_scope: str = "task_local",
) -> ToolLoopExecuteParams:
    if snapshot is None:
        snapshot = runtime_snapshot_for_model_specs(
            (make_test_model_spec("read_file"), make_test_model_spec("write_file")),
            policies={
                "read_file": make_test_runtime_policy("read_only"),
                "write_file": make_test_runtime_policy("mutating"),
            },
        )
    guard_policy = RuntimeGuardPolicy(
        repeated_failure_halt_threshold=3,
        hard_failure_halt_enabled=hard_halt_enabled,
        hard_failure_halt_threshold=3,
    )
    return ToolLoopExecuteParams(
        user_prompt="执行长期任务",
        memories=[],
        runtime_injections=[],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=None,
        write_boundary=None,
        task_attributes=task_attributes or {},
        request_id="req-w3",
        run_id="run-w3",
        task_id="task-w3",
        one_shot_tool_calls=set(),
        executed_tools=list(executed_tools or []),
        archive_tool_calls=[],
        attempt_id="attempt-w3",
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=make_test_protocol_snapshot(),
        fresh_successful_tools=list(fresh_successful_tools or []),
        live_archive_state=live_archive_state if live_archive_state is not None else {},
        context_scope=context_scope,
        runtime_guard_policy=guard_policy,
    )


def test_cumulative_repairs_reset_on_fresh_tool_progress_and_honor_config_limit(tmp_path):
    agent = _make_agent(tmp_path, tool_loop_cumulative_repair_limit=2)
    counters = ToolLoopRepairCounters(
        protocol_repairs=2,
        truncated_write_repairs=1,
        truncated_output_repairs=1,
        cumulative_turn_repairs=2,
    )
    params = _make_params(fresh_successful_tools=["read_file"])
    reset_counters, new_seen = _tool_loop_service._reset_repairs_on_fresh_tool_progress(
        params, counters, 0
    )
    assert new_seen == 1
    assert reset_counters.cumulative_turn_repairs == 0
    assert reset_counters.protocol_repairs == 0
    assert reset_counters.truncated_write_repairs == 0
    assert reset_counters.truncated_output_repairs == 0

    exhausted = _cumulative_repair_limit(
        ModelResponse(text="", backend="test"),
        counters,
        runtime_status="unfinished",
        agent=agent,
    )
    assert exhausted is not None and exhausted.action == "break"
    assert exhausted.response.runtime_status == "unfinished"
    assert exhausted.response.runtime_reason == "cumulative_turn_repairs_exceeded"
    assert turn_end.should_continue_task(exhausted.response) == (True, "CUMULATIVE_TURN_REPAIRS_EXCEEDED")

    unlimited_agent = _make_agent(tmp_path, tool_loop_cumulative_repair_limit=0)
    assert (
        _cumulative_repair_limit(
            ModelResponse(text="", backend="test"),
            counters,
            runtime_status="unfinished",
            agent=unlimited_agent,
        )
        is None
    )


def test_protocol_violation_allows_recoverable_format_to_continue_and_blocks_choice_tampering(tmp_path):
    agent = _make_agent(tmp_path)
    params = _make_params()
    counters = ToolLoopRepairCounters(protocol_repairs=2)

    recoverable = _protocol_violation_decision(
        ToolLoopResponseDecisionRequest(
            agent=agent,
            params=params,
            response=ModelResponse(text="bad format", backend="test"),
            counters=counters,
            turn_id="t1",
        ),
        (
            ToolProtocolViolation(
                code="PROTOCOL_VIOLATION",
                detail="malformed native json",
                source_protocol="native",
                evidence_preview="{bad",
            ),
        ),
    )
    assert recoverable.action == "break"
    assert recoverable.response.runtime_status == "unfinished"
    assert recoverable.response.runtime_reason == "PROTOCOL_VIOLATION"
    assert turn_end.should_continue_task(recoverable.response) == (True, "PROTOCOL_VIOLATION")

    blocking = _protocol_violation_decision(
        ToolLoopResponseDecisionRequest(
            agent=agent,
            params=params,
            response=ModelResponse(text="wrong choice", backend="test"),
            counters=counters,
            turn_id="t2",
        ),
        (
            ToolProtocolViolation(
                code="TOOL_CHOICE_VIOLATION",
                detail="must use required tool",
                source_protocol="native",
                evidence_preview="read_file",
            ),
        ),
    )
    assert blocking.action == "break"
    assert blocking.response.runtime_status == "blocked"
    assert blocking.response.runtime_reason == "PROTOCOL_VIOLATION"
    assert turn_end.should_continue_task(blocking.response)[0] is False


def test_invalid_arguments_and_pending_invalidation_cap_produce_continuable_unfinished(tmp_path):
    agent = _make_agent(tmp_path, tool_loop_invalid_argument_repair_limit=2)
    params = _make_params(executed_tools=["read_file"])
    bad_resp = ModelResponse(
        text="",
        backend="test",
        runtime_status="error",
        runtime_reason="MODEL_TOOL_ARGUMENTS_INVALID",
        runtime_source="model_provider",
    )
    step1 = _invalid_tool_arguments_decision(
        ToolLoopResponseDecisionRequest(
            agent=agent, params=params, response=bad_resp, counters=ToolLoopRepairCounters(), turn_id="t1"
        )
    )
    assert step1 is not None and step1.action == "continue"
    step3 = _invalid_tool_arguments_decision(
        ToolLoopResponseDecisionRequest(
            agent=agent,
            params=params,
            response=bad_resp,
            counters=ToolLoopRepairCounters(invalid_arguments_repairs=2),
            turn_id="t2",
        )
    )
    assert step3 is not None and step3.action == "break"
    assert step3.response.runtime_status == "unfinished"
    assert step3.response.runtime_reason == "MODEL_TOOL_ARGUMENTS_INVALID"
    assert turn_end.should_continue_task(step3.response) == (True, "MODEL_TOOL_ARGUMENTS_INVALID")

    pending_exit = ModelResponse(
        text="unfinished",
        backend="test",
        runtime_status="unfinished",
        runtime_reason="PENDING_TURN_INPUT_INVALIDATION_LIMIT",
        runtime_source="tool_loop",
    )
    assert turn_end.should_continue_task(pending_exit) == (
        True,
        "PENDING_TURN_INPUT_INVALIDATION_LIMIT",
    )


def test_identical_failure_halt_skips_transient_busy_and_halts_at_threshold(tmp_path):
    params = _make_params(hard_halt_enabled=False)
    call = ToolCall(
        call_id="c1",
        tool_name="write_file",
        arguments={"path": "a.txt", "content": "x"},
        source_protocol="native",
        schema_hash="sha256:test",
        run_id="run-w3",
        turn_id="t1",
        attempt_id="attempt-w3",
    )
    for code in ("SUBAGENT_CAPACITY_EXCEEDED", "TOOL_OPERATION_BUSY_CONFLICT"):
        busy = ToolResult.failed(
            call,
            "capacity busy",
            error_code=code,
            failure_stage="runtime_gate",
        )
        for _ in range(5):
            _tool_loop_service._mark_identical_failure_halt(
                SimpleNamespace(params=params, call=call, result=busy)
            )
    assert params.identical_failure_streak is None
    assert params.repeated_failure_halt is None

    perm_fail = ToolResult.failed(
        call,
        "denied",
        error_code="PERMISSION_DENIED",
        failure_stage="execution",
    )
    for _ in range(3):
        _tool_loop_service._mark_identical_failure_halt(
            SimpleNamespace(params=params, call=call, result=perm_fail)
        )
    assert params.repeated_failure_halt == ("write_file", "code:PERMISSION_DENIED", 3)
    text = identical_failure_closeout_text(IdenticalFailureStreak("write_file", "sha256:x", "PERMISSION_DENIED", 3))
    assert "PERMISSION_DENIED" in text
    assert "错误码" in text or "权限" in text
    assert "PERMISSION_DENIED" in describe_tool_error_code("PERMISSION_DENIED")


def test_empty_response_repairs_and_pending_steer_during_transient_retry(tmp_path):
    agent = _make_agent(tmp_path, model_empty_response_repair_count=3)
    assert _tool_loop_service._configured_loop_int(agent, "model_empty_response_repair_count", 3) == 3
    mock_agent = SimpleNamespace(config=MagicMock())
    assert _tool_loop_service._configured_loop_int(mock_agent, "model_empty_response_repair_count", 3) == 3

    params = _make_params()
    empty_exc = ProviderResponseError("empty", error_code="MODEL_EMPTY_RESPONSE")
    empty_exc.empty_response_shape = "empty_final"
    assert _tool_loop_service._should_retry_empty_model_response(params, empty_exc, 0, max_repairs=3) is True
    assert _tool_loop_service._should_retry_empty_model_response(params, empty_exc, 2, max_repairs=3) is True
    assert _tool_loop_service._should_retry_empty_model_response(params, empty_exc, 3, max_repairs=3) is False

    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "u-w3"})
    store.guidance.append(
        {
            "target_type": "thread",
            "target_id": thread.thread_id,
            "sender": "u-w3",
            "message": "先改用别的方法继续",
        }
    )
    agent.conversation_store = store
    params = _make_params(
        task_attributes={"conversation_thread_id": thread.thread_id},
        context_scope="default",
    )

    transient_err = ProviderTransientError("upstream busy")
    superseded = _tool_loop_service._pending_turn_input_supersedes_unusable_response(
        agent, params, transient_err
    )
    assert superseded is True
    assert any("先改用别的方法继续" in str(item) for item in params.tool_context)

    store.guidance.append(
        {
            "target_type": "thread",
            "target_id": thread.thread_id,
            "sender": "u-w3",
            "message": "超时时切路线",
        }
    )
    assert (
        _tool_loop_service._pending_turn_input_supersedes_unusable_response(
            agent, params, ProviderTimeoutError("timeout", stage="stream_idle")
        )
        is True
    )
    assert (
        _tool_loop_service._pending_turn_input_supersedes_unusable_response(
            agent, params, InterruptedError("stopped")
        )
        is False
    )


def test_post_tool_empty_reply_recovers_while_zero_work_empty_fails(tmp_path):
    agent = _make_agent(tmp_path)
    svc = FinalizationService(agent)
    routed = SimpleNamespace(matches=[], required_read_paths=[], candidate_paths=[])

    zero_ctx = FinalizeContext(
        user_prompt="hi",
        final_prompt="hi",
        final_response=ModelResponse(text="just internal commentary", backend="test"),
        memories=[],
        executed_tools=[],
        archive_tool_calls=[],
        routed_context=routed,
        resume_context_result=None,
        runtime_injections=[],
        compression_snapshot_id="",
        compression_snapshot_path="",
        compression_applied=False,
        request_id="req-z",
        run_id="run-z",
        task_id="task-z",
        source="cli",
        do_save=False,
        task_attributes={},
        recovery_task_refs=None,
        recovery_content_paths=None,
        recovery_next_actions=None,
        tool_rounds=0,
        on_chunk=SimpleNamespace(_assistant_commentary_messages=()),
    )
    # Mark final_response commentary_only via stop/content blocks if commentary_only checks blocks,
    # and directly verify zero-work vs commentary gateway persistence boundaries below:
    zero_built = svc._build_agent_run_result(
        BuildAgentRunResultParams(zero_ctx, None, {"turn": 0, "cumulative": 0, "active": 0}, "req-z", {})
    )
    assert zero_built.tool_rounds == 0

    worked_ctx = FinalizeContext(
        user_prompt="hi",
        final_prompt="hi",
        final_response=ModelResponse(
            text="整理中",
            backend="test",
            assistant_content_blocks=[{"type": "text", "text": "整理中", "phase": "commentary"}],
        ),
        memories=[],
        executed_tools=["read_file"],
        archive_tool_calls=[],
        routed_context=routed,
        resume_context_result=None,
        runtime_injections=[],
        compression_snapshot_id="",
        compression_snapshot_path="",
        compression_applied=False,
        request_id="req-w",
        run_id="run-w",
        task_id="task-w",
        source="cli",
        do_save=False,
        task_attributes={},
        recovery_task_refs=None,
        recovery_content_paths=None,
        recovery_next_actions=None,
        tool_rounds=2,
        on_chunk=SimpleNamespace(_assistant_commentary_messages=("已核对配置项",)),
    )
    worked_built = svc._build_agent_run_result(
        BuildAgentRunResultParams(worked_ctx, None, {"turn": 0, "cumulative": 0, "active": 0}, "req-w", {})
    )
    assert worked_built.runtime_status == "ok" and worked_built.response == "整理中"

    store = ConversationStore(tmp_path / "gateway-conv")
    thread = store.threads.get_or_create({"canonical_user_id": "owner-w3"})
    gateway_agent = SimpleNamespace(
        config=SimpleNamespace(model_name="test-model"),
        conversation_store=store,
    )
    context = GatewayAskRunContext(
        agent=gateway_agent,
        request={"id": "req-empty", "metadata": {"channel": "chat"}},
        request_path=tmp_path / "req-empty.json",
        response_path=tmp_path / "resp-empty.json",
        request_id="req-empty",
        on_chunk=None,
    )
    conversation = GatewayConversationContext(thread_id=thread.thread_id)

    zero_work_result = SimpleNamespace(
        response="",
        runtime_status="ok",
        runtime_reason="",
        runtime_source="",
        turn_end_reason="completed",
        tool_rounds=0,
        executed_tools=[],
        assistant_commentary_messages=(),
        operation_verification=None,
        canonical_native_messages=[],
        archive_tool_calls=(),
    )
    with pytest.raises(UserReplyUnavailableError):
        persist_gateway_assistant_result(context, conversation, zero_work_result)

    tools_only_result = SimpleNamespace(
        response="",
        runtime_status="ok",
        runtime_reason="",
        runtime_source="",
        turn_end_reason="completed",
        tool_rounds=2,
        executed_tools=["read_file", "grep"],
        assistant_commentary_messages=(),
        operation_verification={
            "schema": "operation_verification.v1",
            "status": "not_started",
            "operation_count": 1,
            "counts": {"not_started": 1},
            "operations": [],
        },
        canonical_native_messages=[],
        archive_tool_calls=(),
    )
    persisted_tools_only = persist_gateway_assistant_result(context, conversation, tools_only_result)
    assert "2 轮工具调用" in persisted_tools_only.channel_delivery["content"]

    worked_result = SimpleNamespace(
        response="",
        runtime_status="ok",
        runtime_reason="",
        runtime_source="",
        turn_end_reason="completed",
        tool_rounds=1,
        executed_tools=["read_file"],
        assistant_commentary_messages=("已读取并整理结构",),
        operation_verification={
            "schema": "operation_verification.v1",
            "status": "not_started",
            "operation_count": 1,
            "counts": {"not_started": 1},
            "operations": [],
        },
        canonical_native_messages=[],
        archive_tool_calls=(),
    )
    persisted = persist_gateway_assistant_result(context, conversation, worked_result)
    assert "已读取并整理结构" in persisted.channel_delivery["content"]

    # host_notices preserved on not_started/partial/uncertain, withheld strictly on failed
    taken_calls: list[list[str]] = []

    def _fake_take(_store, _thread_id, ids):
        taken_calls.append(list(ids))
        return (HostNotice(notice_id=ids[0], source="runtime", code="INFO", text="notice-ok"),)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr("agent_py_agent.agent.gateway_parts.request_history.take_host_notices", _fake_take)
        notice = HostNotice(notice_id="n-1", source="runtime", code="INFO", text="notice-ok")
        persist_gateway_assistant_result(context, conversation, worked_result, host_notices=(notice,))
        assert len(taken_calls) == 1
        uncertain_result = SimpleNamespace(
            response="部分操作结果未确认",
            runtime_status="ok",
            runtime_reason="",
            runtime_source="",
            turn_end_reason="completed",
            tool_rounds=1,
            executed_tools=["write_file"],
            assistant_commentary_messages=(),
            operation_verification={
                "schema": "operation_verification.v1",
                "status": "uncertain",
                "operation_count": 1,
                "counts": {"unknown": 1},
                "operations": [],
            },
            canonical_native_messages=[],
            archive_tool_calls=(),
        )
        persist_gateway_assistant_result(context, conversation, uncertain_result, host_notices=(notice,))
        assert len(taken_calls) == 2
        failed_result = SimpleNamespace(
            response="关键核验失败",
            runtime_status="ok",
            runtime_reason="",
            runtime_source="",
            turn_end_reason="completed",
            tool_rounds=1,
            executed_tools=["write_file"],
            assistant_commentary_messages=(),
            operation_verification={
                "schema": "operation_verification.v1",
                "status": "failed",
                "operation_count": 1,
                "counts": {"unknown": 1},
                "operations": [],
            },
            canonical_native_messages=[],
            archive_tool_calls=(),
        )
        persist_gateway_assistant_result(context, conversation, failed_result, host_notices=(notice,))
        assert len(taken_calls) == 2
    finally:
        monkeypatch.undo()


def test_readonly_stall_guard_grants_novel_read_budget_and_halts_on_repeats(tmp_path):
    snapshot = runtime_snapshot_for_model_specs(
        (make_test_model_spec("read_file"),),
        policies={"read_file": make_test_runtime_policy("read_only")},
    )
    cap_path = tmp_path / "capability.yaml"
    cap_path.write_text(
        "subagent_readonly_stall_hint_calls: 2\nsubagent_readonly_stall_halt_calls: 3\n",
        encoding="utf-8",
    )
    agent = _make_agent(tmp_path)
    agent.capability_config_path = cap_path
    params = _make_params(
        snapshot=snapshot,
        task_attributes={
            "required_files": [str(tmp_path / "deliverable.md")],
            "execution_cwd": str(tmp_path),
        },
    )
    for idx in range(3):
        call = ToolCall(
            call_id=f"r-{idx}",
            tool_name="read_file",
            arguments={"path": str(tmp_path / f"f{idx}.py"), "offset": idx * 10},
            source_protocol="native",
            schema_hash="sha256:r",
            run_id="run-w3",
            turn_id="t1",
            attempt_id="attempt-w3",
        )
        record_readonly_stall(
            agent, SimpleNamespace(params=params, call=call, result=ToolResult.succeeded(call, "ok"))
        )
    assert params.repeated_failure_halt is None
    assert not is_readonly_stall_halt(params)

    same_call = ToolCall(
        call_id="r-same",
        tool_name="read_file",
        arguments={"path": str(tmp_path / "f0.py"), "offset": 0},
        source_protocol="native",
        schema_hash="sha256:r",
        run_id="run-w3",
        turn_id="t1",
        attempt_id="attempt-w3",
    )
    for _ in range(3):
        record_readonly_stall(
            agent, SimpleNamespace(params=params, call=same_call, result=ToolResult.succeeded(same_call, "ok"))
        )
    assert is_readonly_stall_halt(params)


def test_response_renderer_forwards_normal_runtime_progress():
    assert project_gateway_stream_chunk(
        {"kind": "runtime_progress", "verbose_level": "normal", "text": "进度正常"}
    ) == ("进度正常", False)
    assert project_gateway_stream_chunk(
        {"kind": "runtime_progress", "verbose_level": "off", "text": "静默"}
    ) == ("", False)
    assert project_gateway_stream_chunk(
        {"kind": "tool_progress", "verbose_level": "normal", "text": "工具调试"}
    ) == ("", False)
