"""LLM: focused tests for single-round tool execution safeguards.

模块用途: 验证工具执行轮如何处理模型同轮依赖调用，避免子代理树拿脑补 run id 继续调度。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import round_execution as round_module
from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
    ToolProgressEvent,
    ToolRoundExecutionRequest,
    _emit_tool_progress,
    _payload_progress_detail,
    _structured_tool_progress,
    execute_tool_round,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.tooling import segment_planning
from agent_py_agent.agent.tooling.action_policy import ActionDecision
from agent_py_agent.agent.tooling.executor import ToolExecution
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolCall,
    ToolContentBlock,
    ToolFailureFacts,
    ToolProtocolSnapshot,
    ToolResult,
    ToolSuccessFacts,
)
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
    runtime_snapshot_for_model_specs,
)

_ROUND_RUN_ID = "round-execution-test-run"


def _text_protocol_snapshot() -> ToolProtocolSnapshot:
    return ToolProtocolSnapshot(
        _ROUND_RUN_ID,
        "text",
        ProviderToolCapability(
            provider="test",
            endpoint="local://round-execution-test",
            model="test-model",
            stream=False,
            native_supported=False,
            evidence="canonical_test_fixture",
        ),
    )


def _canonical_calls(payloads: list[dict[str, object]]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for index, raw in enumerate(payloads, start=1):
        payload = dict(raw)
        tool_name = str(payload.pop("tool"))
        calls.append(
            ToolCall(
                call_id=f"round-test-call-{index}",
                tool_name=tool_name,
                arguments=payload,
                source_protocol="native",
                schema_hash="sha256:round-test-schema",
                run_id=_ROUND_RUN_ID,
                turn_id=f"{_ROUND_RUN_ID}:turn",
                attempt_id=f"{_ROUND_RUN_ID}:attempt",
            )
        )
    return calls


def _payload(call: ToolCall) -> dict[str, object]:
    return {"tool": call.tool_name, **call.arguments}


def _round_request(**kwargs) -> ToolRoundExecutionRequest:
    params = kwargs["params"]
    if not hasattr(params, "tool_protocol_snapshot"):
        params.tool_protocol_snapshot = _text_protocol_snapshot()
    calls = _canonical_calls(kwargs["calls"])
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    if snapshot is not None:
        calls = [
            replace(
                call,
                schema_hash=(
                    runtime.model_spec.schema_hash
                    if (runtime := snapshot.runtime(call.tool_name)) is not None
                    else call.schema_hash
                ),
            )
            for call in calls
        ]
    kwargs["calls"] = calls
    return ToolRoundExecutionRequest(**kwargs)


def _success(
    request,
    output: str,
    *,
    result_envelope: dict[str, object] | None = None,
) -> ToolExecution:
    result = ToolResult.succeeded(
        request.call,
        output,
        facts=ToolSuccessFacts(
            effect_outcome="confirmed",
            metadata={"handler_details": dict(result_envelope or {})},
        ),
    )
    return ToolExecution(
        request.call,
        ActionDecision("allow"),
        result,
        (
            "received",
            "normalized",
            "validated",
            "authorized",
            "approved",
            "running",
            "succeeded",
            "reconciled",
            "persisted",
            "projected",
        ),
    )


def test_structured_tool_progress_projects_bounded_public_display() -> None:
    call = _canonical_calls([{"tool": "edit_file", "path": "src/ui.py"}])[0]
    request = _round_request(
        agent=SimpleNamespace(
            home_paths=SimpleNamespace(owner_home_dir="/private/owner")
        ),
        params=SimpleNamespace(tool_context=[]),
        tool_rounds=2,
        response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "edit_file", "path": "src/ui.py"}],
        execute_one=lambda _request: None,
        record_one=lambda _record: None,
    )
    result = ToolResult.succeeded(
        call,
        "edited",
        facts=ToolSuccessFacts(
            effect_outcome="confirmed",
            metadata={
                "handler_details": {
                    "display": {
                        "kind": "diff",
                        "path": "/private/owner/task/src/ui.py",
                        "lines_added": 1,
                        "lines_removed": 1,
                        "lines": [
                            {
                                "kind": "remove",
                                "old_line": 7,
                                "new_line": None,
                                "text": "old",
                                "private_extra": "must-not-pass",
                            },
                            {
                                "kind": "add",
                                "old_line": None,
                                "new_line": 7,
                                "text": "new",
                            },
                        ],
                    }
                }
            },
        ),
    )

    payload = _structured_tool_progress(
        ToolProgressEvent(request, 1, call, "finished", "完成", result=result),
        "edit_file",
        "src/ui.py",
    )

    display = payload["display"]
    assert display["path"] == "~/.my-agent/owner/task/src/ui.py"
    assert display["lines_added"] == 1
    assert "private_extra" not in display["lines"][0]


def test_structured_tool_progress_hides_externalized_blob_path() -> None:
    call = _canonical_calls([{"tool": "web_fetch", "url": "https://example.com/report"}])[0]
    request = _round_request(
        agent=SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir="/private/owner")),
        params=SimpleNamespace(tool_context=[]),
        tool_rounds=1,
        response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "web_fetch", "url": "https://example.com/report"}],
        execute_one=lambda _request: None,
        record_one=lambda _record: None,
    )
    result = ToolResult.succeeded(
        call,
        facts=ToolSuccessFacts(
            content_blocks=(
                ToolContentBlock("text", text="bounded preview"),
                ToolContentBlock("ref", ref="/private/owner/blobs/tool-output.json"),
            ),
            metadata={
                "archive_output_record": {
                    "output_externalized": True,
                    "scoped_call_id": "run-web:call-web",
                    "output_path": "/private/owner/blobs/tool-output.json",
                }
            },
        ),
    )

    payload = _structured_tool_progress(
        ToolProgressEvent(request, 1, call, "finished", "完成", result=result),
        "web_fetch",
        _payload_progress_detail(call),
    )

    assert payload["detail"] == "https://example.com/report"
    assert payload["output"] == "bounded preview"
    assert result.metadata["archive_output_record"]["scoped_call_id"] == "run-web:call-web"
    assert result.content_blocks[-1].ref == "/private/owner/blobs/tool-output.json"
    assert "/private/owner" not in json.dumps(payload, ensure_ascii=False)


@pytest.mark.parametrize("tool_name", ["read_artifact", "read_file", "task_progress"])
def test_externalized_progress_retains_safe_preview_for_main_child_and_tui(tool_name, monkeypatch) -> None:
    from pathlib import Path

    from agent_py_agent.agent.conversation.background_transcript import BackgroundTranscriptSink
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    call = _canonical_calls([{"tool": tool_name}])[0]
    request = _round_request(
        agent=SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir="/private/owner")),
        params=SimpleNamespace(tool_context=[]), tool_rounds=2,
        response=ModelResponse(text="", backend="test"), calls=[{"tool": tool_name}],
        execute_one=lambda _request: None, record_one=lambda _record: None,
    )
    preview = "1: public tool result\n2: /private/owner/tasks/report.md"
    archive = {"output_externalized": True, "scoped_call_id": "run:call",
               "output_path": "/private/owner/blobs/raw.json", "output_preview": preview}
    result = ToolResult.succeeded(call, "fallback should not replace archive preview",
                                 facts=ToolSuccessFacts(metadata={"archive_output_record": archive}))

    def forbid_blob_read(*args, **kwargs):
        raise AssertionError("display must not open externalized output")

    monkeypatch.setattr(Path, "open", forbid_blob_read)
    progress = _structured_tool_progress(
        ToolProgressEvent(request, 0, call, "finished", "完成", result=result), tool_name, "",
    )
    assert "1: public tool result" in progress["output"]
    assert "~/.my-agent/owner/tasks/report.md" in progress["output"]
    assert "raw.json" not in progress["output"] and "run:call" not in progress["output"]
    assert result.metadata["archive_output_record"] == archive

    for task_id, thread_id, request_id in (
        ("", "thread-main", "bg-main:thread-main:attempt"),
        ("child", "thread-child", "bg-agent:child:attempt"),
    ):
        events = []
        sink = BackgroundTranscriptSink(SimpleNamespace(), task_id=task_id, thread_id=thread_id,
                                        request_id=request_id,
                                        event_writer=lambda _agent, **event: events.append(event))
        sink.write_progress(progress)
        assert events[-1]["kind"] == "tool_completed"
        assert events[-1]["payload"]["output"] == progress["output"]
    runtime = TuiRuntime("display-test")
    runtime.begin_turn("request-test").write_progress(progress)
    tool_block = next(block for block in runtime.store.snapshot().stable_blocks if block.role == "tool")
    assert tool_block.detail == progress["output"]


@pytest.mark.parametrize("preview", [None, "", 123, {}, []])
def test_externalized_missing_preview_uses_inline_text_not_ref(preview) -> None:
    call = _canonical_calls([{"tool": "read_file"}])[0]
    request = _round_request(agent=SimpleNamespace(), params=SimpleNamespace(tool_context=[]), tool_rounds=1,
                             response=ModelResponse(text="", backend="test"), calls=[{"tool": "read_file"}],
                             execute_one=lambda _request: None, record_one=lambda _record: None)
    result = ToolResult.succeeded(call, facts=ToolSuccessFacts(
        content_blocks=(ToolContentBlock("text", text="safe inline preview"),
                        ToolContentBlock("ref", ref="/private/blobs/raw.json")),
        metadata={"archive_output_record": {"output_externalized": True,
                                            "scoped_call_id": "run:call", "output_preview": preview}},
    ))
    progress = _structured_tool_progress(
        ToolProgressEvent(request, 0, call, "finished", "完成", result=result), "read_file", "",
    )
    assert progress["output"] == "safe inline preview"


def test_externalized_failed_diagnostic_preserves_head_tail_and_redacts_secret() -> None:
    call = _canonical_calls([{"tool": "run_command"}])[0]
    request = _round_request(agent=SimpleNamespace(), params=SimpleNamespace(tool_context=[]), tool_rounds=1,
                             response=ModelResponse(text="", backend="test"), calls=[{"tool": "run_command"}],
                             execute_one=lambda _request: None, record_one=lambda _record: None)
    preview = "error[E0433]: missing module\nAuthorization: Bearer fixture-secret-value\n" + "x" * 10000 + "\nerror: 3 previous errors"
    result = ToolResult.failed(call, "raw body must not appear", error_code="COMMAND_FAILED",
                               failure_stage="handler", facts=ToolFailureFacts(metadata={
                                   "archive_output_record": {"output_externalized": True,
                                       "scoped_call_id": "run:call", "output_preview": preview},
                               }))
    progress = _structured_tool_progress(
        ToolProgressEvent(request, 0, call, "failed", "失败", result=result), "run_command", "",
    )
    assert progress["ok"] is False
    assert progress["output"].startswith("error[E0433]")
    assert progress["output"].endswith("error: 3 previous errors")
    assert "fixture-secret-value" not in progress["output"]
    assert "内容过长" in progress["output"] and len(progress["output"]) < 1700


def test_externalized_ref_only_has_honest_empty_preview() -> None:
    call = _canonical_calls([{"tool": "read_file"}])[0]
    request = _round_request(agent=SimpleNamespace(), params=SimpleNamespace(tool_context=[]), tool_rounds=1,
                             response=ModelResponse(text="", backend="test"), calls=[{"tool": "read_file"}],
                             execute_one=lambda _request: None, record_one=lambda _record: None)
    result = ToolResult.succeeded(call, facts=ToolSuccessFacts(
        content_blocks=(ToolContentBlock("ref", ref="/private/blobs/raw.json"),),
        metadata={"archive_output_record": {"output_externalized": True, "scoped_call_id": "run:call"}},
    ))
    progress = _structured_tool_progress(
        ToolProgressEvent(request, 0, call, "finished", "完成", result=result), "read_file", "",
    )
    assert "暂无文字预览" in progress["output"]
    assert "run:call" not in progress["output"] and "raw.json" not in progress["output"]


def test_non_callable_typed_sink_receives_child_tool_and_process_events() -> None:
    from agent_py_agent.agent.conversation.background_transcript import (
        BackgroundTranscriptSink,
    )

    events: list[dict[str, object]] = []

    def event_writer(_agent, **event: object) -> None:
        events.append(dict(event))

    sink = BackgroundTranscriptSink(
        SimpleNamespace(),
        thread_id="thread-child-a",
        task_id="child-a",
        request_id="bg-agent:child-a:attempt-a",
        event_writer=event_writer,
    )
    sink.write_model("我先检查入口和现有测试。")
    call = _canonical_calls([{"tool": "run_command", "command": "pytest -q"}])[0]
    request = _round_request(
        agent=SimpleNamespace(),
        params=SimpleNamespace(tool_context=[], effective_on_chunk=sink),
        tool_rounds=1,
        response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "run_command", "command": "pytest -q"}],
        execute_one=lambda _request: None,
        record_one=lambda _record: None,
    )
    result = ToolResult.succeeded(
        call,
        "12 passed",
        facts=ToolSuccessFacts(effect_outcome="confirmed"),
    )

    _emit_tool_progress(ToolProgressEvent(request, 0, call, "started", "开始"))
    _emit_tool_progress(
        ToolProgressEvent(request, 0, call, "finished", "完成", result=result)
    )

    assert [event["kind"] for event in events] == [
        "assistant_completed",
        "tool_started",
        "tool_completed",
    ]
    assert events[0]["payload"] == {
        "text": "我先检查入口和现有测试。",
        "process": True,
    }


def test_structured_tool_progress_prefers_todo_snapshot_from_result_envelope() -> None:
    call = _canonical_calls([{"tool": "create_subagents"}])[0]
    request = _round_request(
        agent=SimpleNamespace(),
        params=SimpleNamespace(tool_context=[]),
        tool_rounds=1,
        response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "create_subagents"}],
        execute_one=lambda _request: None,
        record_one=lambda _record: None,
    )
    result = ToolResult.succeeded(
        call,
        "large output archived; preview only",
        facts=ToolSuccessFacts(
            effect_outcome="confirmed",
            metadata={
                "handler_details": {
                    "task_progress_seed": {
                        "run_id": "task-main",
                        "seeded": 0,
                        "items": [
                            {"id": "2", "title": "游戏引擎", "status": "pending"}
                        ],
                    }
                }
            },
        ),
    )

    payload = _structured_tool_progress(
        ToolProgressEvent(request, 0, call, "finished", "完成", result=result),
        "create_subagents",
        "",
    )

    assert payload["task_progress_items"] == [
        {"id": "2", "title": "游戏引擎", "status": "pending"}
    ]


def test_structured_tool_progress_projects_multi_file_patch_without_private_fields() -> None:
    call = _canonical_calls([{"tool": "apply_patch", "patch": "redacted"}])[0]
    request = _round_request(
        agent=SimpleNamespace(
            home_paths=SimpleNamespace(owner_home_dir="/private/owner")
        ),
        params=SimpleNamespace(tool_context=[]),
        tool_rounds=3,
        response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "apply_patch", "patch": "redacted"}],
        execute_one=lambda _request: None,
        record_one=lambda _record: None,
    )
    result = ToolResult.succeeded(
        call,
        "patched",
        facts=ToolSuccessFacts(
            effect_outcome="confirmed",
            metadata={
                "handler_details": {
                    "display": {
                        "kind": "patch",
                        "files": [
                            {
                                "kind": "diff",
                                "path": "/private/owner/task/a.py",
                                "lines_added": 1,
                                "lines_removed": 0,
                                "lines": [
                                    {
                                        "kind": "add",
                                        "old_line": None,
                                        "new_line": 1,
                                        "text": "new",
                                        "private_extra": "must-not-pass",
                                    }
                                ],
                            }
                        ],
                        "hidden_files": 2,
                    }
                }
            },
        ),
    )

    payload = _structured_tool_progress(
        ToolProgressEvent(request, 1, call, "finished", "完成", result=result),
        "apply_patch",
        "",
    )

    display = payload["display"]
    assert display["kind"] == "patch"
    assert display["hidden_files"] == 2
    assert display["files"][0]["path"] == "~/.my-agent/owner/task/a.py"
    assert "private_extra" not in display["files"][0]["lines"][0]


def _failure(
    request,
    output: str,
    *,
    error_code: str,
    effect_outcome: str = "not_started",
    handler_executed: bool = False,
) -> ToolExecution:
    result = ToolResult.failed(
        request.call,
        output,
        error_code=error_code,
        failure_stage="handler" if handler_executed else "runtime_gate",
        facts=ToolFailureFacts(
            handler_executed=handler_executed,
            effect_outcome=effect_outcome,
        ),
    )
    return ToolExecution(
        request.call,
        ActionDecision("deny", (error_code,)),
        result,
        ("received", "normalized", "failed", "reconciled", "persisted", "projected"),
    )


def _approval_pending(request) -> ToolExecution:
    result = ToolResult.failed(
        request.call,
        "approval required",
        error_code="APPROVAL_REQUIRED",
        failure_stage="authorization",
        facts=ToolFailureFacts(
            status="approval_required",
            handler_executed=False,
            effect_outcome="not_started",
        ),
    )
    return ToolExecution(
        request.call,
        ActionDecision(
            "ask",
            ("APPROVAL_REQUIRED",),
            approval_request={"tool_name": request.call.tool_name},
            resolved_effect="dangerous",
        ),
        result,
        ("received", "normalized", "validated", "authorized", "approval_pending"),
    )


def test_tool_round_approval_resumes_same_call_without_model_retry(tmp_path) -> None:
    executed: list[ToolCall] = []
    recorded: list[ToolResult] = []

    class ApprovalConsumer:
        def request_permission(self, payload, *, cancellation_token=None):
            del cancellation_token
            assert payload["binding"]["args_hash"] == executed[0].args_hash
            return {
                "permission_id": payload["permission_id"],
                "decision": "approved",
                "feedback": "only inspect the target",
            }

    params = SimpleNamespace(
        tool_context=[],
        effective_on_chunk=ApprovalConsumer(),
        request_id="approval-request",
        cancellation_token=CancellationToken(),
        runtime_approved_actions=[],
    )

    def execute_one(request):
        executed.append(request.call)
        if len(executed) == 1:
            return _approval_pending(request)
        binding = params.runtime_approved_actions[0]
        assert binding["tool_name"] == request.call.tool_name
        assert binding["operation_id"] == request.call.operation_id
        assert binding["idempotency_key"] == request.call.idempotency_key
        assert binding["args_hash"] == request.call.args_hash
        return _success(request, "fixture-ok")

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(home_paths=SimpleNamespace(owner_id="round-owner", root=tmp_path)),
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[{"tool": "run_command", "command": "printf fixture"}],
            execute_one=execute_one,
            record_one=lambda record: recorded.append(record.result),
        )
    )

    assert len(executed) == 2
    assert executed[0].call_id == executed[1].call_id
    assert executed[0].arguments == executed[1].arguments
    assert [result.output for result in recorded] == ["fixture-ok"]
    assert recorded[0].applied_approval is not None
    assert recorded[0].applied_approval.to_dict() == {
        "schema_version": "tool_approval_result.v1",
        "permission_id": params.runtime_approved_actions[0]["approval_id"],
        "status": "approved",
        "decision": "approved",
        "applied": True,
    }
    assert (
        "[tool-approval; status=approved; decision=approved; already_applied=true]"
        in recorded[0].render_for_prompt()
    )
    assert "only inspect the target" in params.tool_context[-1]


def test_tool_round_permission_denial_records_one_nonexecuted_result(tmp_path) -> None:
    executed: list[ToolCall] = []
    recorded: list[ToolResult] = []

    class DenialConsumer:
        def request_permission(self, payload, *, cancellation_token=None):
            del cancellation_token
            return {
                "permission_id": payload["permission_id"],
                "decision": "denied",
                "feedback": "use a read-only approach",
            }

    params = SimpleNamespace(
        tool_context=[],
        effective_on_chunk=DenialConsumer(),
        request_id="denial-request",
        cancellation_token=CancellationToken(),
        runtime_approved_actions=[],
        runtime_rejected_actions=[],
    )

    def execute_one(request):
        executed.append(request.call)
        return _approval_pending(request)

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(home_paths=SimpleNamespace(owner_id="round-owner", root=tmp_path)),
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[{"tool": "run_command", "command": "printf fixture"}],
            execute_one=execute_one,
            record_one=lambda record: recorded.append(record.result),
        )
    )

    assert len(executed) == 1
    assert len(recorded) == 1
    assert recorded[0].error_code == "APPROVAL_REJECTED"
    assert recorded[0].handler_executed is False
    assert "use a read-only approach" in recorded[0].output
    assert params.runtime_rejected_actions[0]["decision"] == "denied"
    assert params.runtime_rejected_actions[0]["args_hash"] == executed[0].args_hash


def test_tool_round_same_call_after_denial_is_rejected_without_second_prompt(tmp_path) -> None:
    executed: list[ToolCall] = []
    recorded: list[ToolResult] = []
    permission_prompts: list[str] = []

    class DenialConsumer:
        def request_permission(self, payload, *, cancellation_token=None):
            del cancellation_token
            permission_prompts.append(payload["permission_id"])
            return {
                "permission_id": payload["permission_id"],
                "decision": "denied",
            }

    params = SimpleNamespace(
        tool_context=[],
        effective_on_chunk=DenialConsumer(),
        request_id="repeat-denial-request",
        cancellation_token=CancellationToken(),
        runtime_approved_actions=[],
        runtime_rejected_actions=[],
    )

    def execute_one(request):
        executed.append(request.call)
        return _approval_pending(request)

    for tool_rounds in (1, 2):
        execute_tool_round(
            _round_request(
                agent=SimpleNamespace(home_paths=SimpleNamespace(owner_id="round-owner", root=tmp_path)),
                params=params,
                tool_rounds=tool_rounds,
                response=ModelResponse(text="", backend="test"),
                calls=[{"tool": "terminal_session", "action": "start", "command": "sh"}],
                execute_one=execute_one,
                record_one=lambda record: recorded.append(record.result),
            )
        )

    assert len(executed) == 2
    assert len(permission_prompts) == 1
    assert len(params.runtime_rejected_actions) == 1
    assert [result.error_code for result in recorded] == [
        "APPROVAL_REJECTED",
        "APPROVAL_REJECTED",
    ]
    assert "没有再次询问" in recorded[1].output
    assert all(result.handler_executed is False for result in recorded)


def test_tool_round_changed_args_after_denial_may_request_permission_again(tmp_path) -> None:
    permission_prompts: list[str] = []

    class DenialConsumer:
        def request_permission(self, payload, *, cancellation_token=None):
            del cancellation_token
            permission_prompts.append(payload["binding"]["args_hash"])
            return {
                "permission_id": payload["permission_id"],
                "decision": "denied",
            }

    params = SimpleNamespace(
        tool_context=[],
        effective_on_chunk=DenialConsumer(),
        request_id="changed-args-denial-request",
        cancellation_token=CancellationToken(),
        runtime_approved_actions=[],
        runtime_rejected_actions=[],
    )

    def execute_one(request):
        return _approval_pending(request)

    for tool_rounds, command in ((1, "sh"), (2, "python3 -q")):
        execute_tool_round(
            _round_request(
                agent=SimpleNamespace(home_paths=SimpleNamespace(owner_id="round-owner", root=tmp_path)),
                params=params,
                tool_rounds=tool_rounds,
                response=ModelResponse(text="", backend="test"),
                calls=[{"tool": "terminal_session", "action": "start", "command": command}],
                execute_one=execute_one,
                record_one=lambda record: None,
            )
        )

    assert len(permission_prompts) == 2
    assert permission_prompts[0] != permission_prompts[1]


def test_tool_round_executes_independent_same_round_create_calls_serially():
    calls = [
        {"tool": "create_subagents", "goal": "完成课程日历"},
        {"tool": "create_subagents", "goal": "完成导师计划"},
        {"tool": "create_subagents", "goal": "完成预算"},
    ]
    executed: list[str] = []
    records: list[tuple[str, bool, str]] = []

    def execute_one(request):
        goal = str(request.call.arguments["goal"])
        executed.append(goal)
        return _success(request, '{"created_run_ids":["child"]}')

    def record_one(record):
        records.append((str(record.payload["goal"]), record.result.ok, record.result.error_code))

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(tool_context=[]),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=record_one,
        )
    )

    assert executed == ["完成课程日历", "完成导师计划", "完成预算"]
    assert records == [(goal, True, "") for goal in executed]


def test_tool_round_stops_at_typed_context_refresh_boundary():
    calls = [
        {"tool": "watch_stream", "action": "open"},
        {"tool": "watch_stream", "action": "pull"},
    ]
    executed: list[str] = []
    records: list[tuple[str, str]] = []
    params = SimpleNamespace(tool_context=[], live_archive_state={})

    def execute_one(request):
        action = str(request.call.arguments["action"])
        executed.append(action)
        return _success(
            request,
            '{"ok":true}',
            result_envelope={
                "runtime_transition": {
                    "kind": "context_refresh",
                    "reason": "durable_tool_scope_changed",
                    "resume": "next_durable_slice",
                }
            },
        )

    def record_one(record):
        records.append((str(record.payload["action"]), str(record.result.error_code or "")))

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=params,
            tool_rounds=3,
            response=ModelResponse(text="", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=record_one,
        )
    )

    assert executed == ["open"]
    assert records == [
        ("open", ""),
        ("pull", "RUNTIME_TRANSITION_DEFERRED"),
    ]
    assert params.live_archive_state["pending_runtime_transition"] == {
        "kind": "context_refresh",
        "reason": "durable_tool_scope_changed",
        "resume": "next_durable_slice",
        "tool": "watch_stream",
        "tool_round": 3,
        "tool_index": 1,
    }
    assert any("剩余 1 个没有执行" in str(item) for item in params.tool_context)


def test_tool_round_stops_after_durable_slice_commit():
    calls = [
        {"tool": "watch_stream", "action": "verdict"},
        {"tool": "watch_stream", "action": "pull"},
    ]
    executed: list[str] = []
    params = SimpleNamespace(tool_context=[], live_archive_state={})

    def execute_one(request):
        action = str(request.call.arguments["action"])
        executed.append(action)
        return _success(
            request,
            '{"ok":true}',
            result_envelope={
                "runtime_transition": {
                    "kind": "context_refresh",
                    "reason": "durable_slice_committed",
                    "resume": "next_durable_slice",
                }
            },
        )

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=params,
            tool_rounds=4,
            response=ModelResponse(text="", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=lambda _record: None,
        )
    )

    assert executed == ["verdict"]
    assert params.live_archive_state["pending_runtime_transition"]["reason"] == (
        "durable_slice_committed"
    )


def test_tool_round_records_partial_write_outcomes_in_original_order():
    calls = [
        {"tool": "send_message", "message": "first"},
        {"tool": "send_message", "message": "second"},
        {"tool": "send_message", "message": "third"},
    ]
    executed: list[str] = []
    records: list[tuple[str, bool, str]] = []

    def execute_one(request):
        message = str(request.call.arguments["message"])
        executed.append(message)
        if message == "second":
            return _failure(
                request,
                "outcome unknown",
                error_code="CHANNEL_SEND_FAILED",
                effect_outcome="unknown",
                handler_executed=True,
            )
        return _success(request, "sent")

    def record_one(record):
        records.append(
            (
                str(record.payload["message"]),
                record.result.ok,
                record.result.error_code,
            )
        )

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(tool_context=[]),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=record_one,
        )
    )

    assert executed == ["first", "second", "third"]
    assert records == [
        ("first", True, ""),
        ("second", False, "CHANNEL_SEND_FAILED"),
        ("third", True, ""),
    ]


def test_same_round_guidance_after_create_has_specific_retryable_error_code():
    calls = [
        {"tool": "create_subagents", "goal": "child"},
        {"tool": "send_guidance", "target": "child-1", "message": "continue"},
    ]
    records: list[ToolResult] = []

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(tool_context=[]),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=calls,
            execute_one=lambda request: _success(request, "ok"),
            record_one=lambda record: records.append(record.result),
        )
    )

    assert records[1].ok is False
    assert records[1].error_code == "ORCHESTRATION_CALL_DEFERRED"


def test_tool_round_chunks_excess_calls_without_fake_failures():
    calls = [{"tool": "read_file", "path": f"/tmp/source-{idx}.md"} for idx in range(5)]
    executed: list[str] = []
    records: list[tuple[str, str]] = []
    params = SimpleNamespace(
        task_attributes={"max_tool_calls_per_round": 2},
        tool_context=[],
    )

    def execute_one(request):
        path = str(request.call.arguments["path"])
        executed.append(path)
        return _success(request, f"read {path}")

    def record_one(record):
        records.append((str(record.payload["path"]), str(record.result.error_code or "")))

    completed = execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="tool round", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=record_one,
        )
    )

    assert completed is False
    assert executed == [
        "/tmp/source-0.md",
        "/tmp/source-1.md",
        "/tmp/source-2.md",
        "/tmp/source-3.md",
        "/tmp/source-4.md",
    ]
    assert records == [
        ("/tmp/source-0.md", ""),
        ("/tmp/source-1.md", ""),
        ("/tmp/source-2.md", ""),
        ("/tmp/source-3.md", ""),
        ("/tmp/source-4.md", ""),
    ]
    assert not any("没有执行" in str(item) for item in params.tool_context)


def test_tool_round_does_not_limit_model_tool_calls_by_default():
    calls = [{"tool": "read_file", "path": f"/tmp/source-{idx}.md"} for idx in range(4)]
    executed: list[str] = []
    params = SimpleNamespace(
        task_attributes={},
        tool_context=[],
    )

    def execute_one(request):
        path = str(request.call.arguments["path"])
        executed.append(path)
        return _success(request, f"read {path}")

    def record_one(record):
        record.params.tool_context.append(f"[tool-record]\n{record.result.output}")

    completed = execute_tool_round(
        _round_request(
            agent=SimpleNamespace(config=SimpleNamespace(max_parallel_tool_calls=None)),
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="tool round", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=record_one,
        )
    )

    assert completed is False
    assert executed == [
        "/tmp/source-0.md",
        "/tmp/source-1.md",
        "/tmp/source-2.md",
        "/tmp/source-3.md",
    ]
    assert not any("剩余" in str(item) and "没有执行" in str(item) for item in params.tool_context)


# LLM: 只构造真实执行轮所需的 canonical 只读快照，调用仍经原段判定、线程和记录路径。
# 函数用途: 为调度边界交错用例准备三个可并发 reader，不预置段尾或执行结果。
def _planning_reader_request(execute_one, record_one) -> ToolRoundExecutionRequest:
    spec = make_test_model_spec(
        "read_probe",
        input_schema={
            "type": "object", "properties": {"slot": {"type": "integer"}},
            "required": ["slot"], "additionalProperties": False,
        },
    )
    snapshot = runtime_snapshot_for_model_specs(
        (spec,), run_id=_ROUND_RUN_ID,
        policies={spec.name: make_test_runtime_policy("read_only", concurrency_mode="parallel_safe")},
    )
    return _round_request(
        agent=SimpleNamespace(),
        params=SimpleNamespace(
            tool_context=[], tool_runtime_snapshot=snapshot, cancellation_token=CancellationToken(),
        ),
        tool_rounds=1, response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "read_probe", "slot": slot} for slot in range(3)],
        execute_one=execute_one, record_one=record_one,
    )


def test_dynamic_compact_boundary_is_rechecked_before_admitting_the_next_reader(monkeypatch):
    compact_due = False
    trace = []
    executed = []
    records = []

    def execute_one(call_request):
        executed.append(call_request.idx)
        return _success(call_request, "read once")

    request = _planning_reader_request(
        execute_one, lambda record: records.append((record.idx, record.result.error_code)),
    )
    real_describe = round_module.describe_tool_concurrency

    def defer(round_request, tool_name):
        assert round_request == request
        assert round_request.params is request.params
        trace.append(("compact", tool_name, compact_due))
        return compact_due

    def describe(snapshot, call, **kwargs):
        nonlocal compact_due
        trace.append(("describe", call.arguments["slot"]))
        descriptor = real_describe(snapshot, call, **kwargs)
        compact_due = True
        return descriptor

    monkeypatch.setattr(round_module, "_should_defer_for_compact", defer)
    monkeypatch.setattr(round_module, "describe_tool_concurrency", describe)
    execute_tool_round(request)

    assert executed == [1]
    assert records == [(1, ""), (2, "CONTEXT_COMPACT_DEFERRED"), (3, "CONTEXT_COMPACT_DEFERRED")]
    assert trace == [
        ("compact", "read_probe", False),  # 原执行轮的启动前检查。
        ("compact", "read_probe", False), ("describe", 0),
        ("compact", "read_probe", True),  # 第一条描述之后实时边界改变。
        ("compact", "read_probe", True),  # 下一轮统一登记未启动调用。
    ]


def test_segment_compact_query_error_propagates_before_any_handler_or_record(monkeypatch):
    failure = RuntimeError("compact query failed")
    queried = []
    executed = []
    records = []
    request = _planning_reader_request(executed.append, records.append)

    def defer(round_request, tool_name):
        assert round_request == request
        assert round_request.params is request.params
        queried.append(tool_name)
        if len(queried) == 2:
            raise failure
        return False

    monkeypatch.setattr(round_module, "_should_defer_for_compact", defer)
    with pytest.raises(RuntimeError) as caught:
        execute_tool_round(request)

    assert caught.value is failure
    assert queried == ["read_probe", "read_probe"]
    assert executed == []
    assert records == []


def test_conflicting_segment_keeps_calls_on_the_serial_path_without_losing_results(monkeypatch):
    active, peak = 0, 0
    guard = threading.Lock()
    executed = []
    records = []

    def execute_one(call_request):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
            executed.append(call_request.idx)
        try:
            time.sleep(0.005)
            return _success(call_request, "read serially")
        finally:
            with guard:
                active -= 1

    # 现行 read/read 允许重叠；这里由冲突事实生产者注入冲突，核对真实循环的串行与记账因果。
    monkeypatch.setattr(segment_planning, "concurrency_conflicts", lambda _left, _right: True)
    execute_tool_round(_planning_reader_request(execute_one, lambda record: records.append(record.idx)))

    assert executed == [1, 2, 3]
    assert peak == 1 and active == 0
    assert records == [1, 2, 3]


def test_parallel_safe_readers_overlap_but_records_keep_provider_order():
    spec = make_test_model_spec(
        "read_probe",
        input_schema={
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    )
    snapshot = runtime_snapshot_for_model_specs(
        (spec,),
        run_id=_ROUND_RUN_ID,
        policies={
            spec.name: make_test_runtime_policy(
                "read_only",
                concurrency_mode="parallel_safe",
                resource_parameters=("slot",),
            )
        },
    )
    rendezvous = threading.Barrier(2, timeout=2)
    completion_order: list[int] = []
    records: list[int] = []
    clocks = []
    second_settled = threading.Event()

    def execute_one(request):
        slot = int(request.call.arguments["slot"])
        rendezvous.wait()
        if slot == 0:
            assert second_settled.wait(5)
        execution = replace(_success(request, f"read {slot}"), settled_at=time.time())
        completion_order.append(slot)
        if slot == 1:
            second_settled.set()
        return execution

    def record_one(record):
        records.append(int(record.call.arguments["slot"]))
        clocks.append((record.settled_at, record.resumed_at))

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(
                tool_context=[],
                tool_runtime_snapshot=snapshot,
                cancellation_token=CancellationToken(),
            ),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[
                {"tool": "read_probe", "slot": 0},
                {"tool": "read_probe", "slot": 1},
            ],
            execute_one=execute_one,
            record_one=record_one,
        )
    )

    assert completion_order == [1, 0], "barrier proves the two read handlers overlapped"
    assert records == [0, 1], "durable ToolResult order follows provider call order"
    assert clocks[0][1] == clocks[1][1]
    assert 0 < clocks[1][0] <= clocks[0][0] <= clocks[0][1]


@pytest.mark.parametrize(
    "limit_key",
    ["max_parallel_tool_calls", "max_tool_calls_per_round"],
)
def test_parallel_batch_limits_cap_segments_without_dropping_calls(limit_key):
    """任务属性 max_parallel_tool_calls 与后台工作片的 max_tool_calls_per_round 都只削峰；全部调用仍执行且按 provider 顺序记录。"""
    spec = make_test_model_spec(
        "read_probe",
        input_schema={
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    )
    snapshot = runtime_snapshot_for_model_specs(
        (spec,),
        run_id=_ROUND_RUN_ID,
        policies={
            spec.name: make_test_runtime_policy(
                "read_only",
                concurrency_mode="parallel_safe",
                resource_parameters=("slot",),
            )
        },
    )
    max_concurrency = [0]
    in_flight: list[int] = []
    records: list[int] = []
    lock = threading.Lock()

    def execute_one(request):
        slot = int(request.call.arguments["slot"])
        with lock:
            max_concurrency[0] = max(max_concurrency[0], len(in_flight) + 1)
            in_flight.append(slot)
        time.sleep(0.02)
        with lock:
            in_flight.remove(slot)
        return _success(request, f"read {slot}")

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(
                task_attributes={limit_key: 2},
                tool_context=[],
                tool_runtime_snapshot=snapshot,
                cancellation_token=CancellationToken(),
            ),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[
                {"tool": "read_probe", "slot": idx} for idx in range(5)
            ],
            execute_one=execute_one,
            record_one=lambda record: records.append(int(record.call.arguments["slot"])),
        )
    )

    assert max_concurrency[0] == 2, "parallel segment must be capped at the configured limit"
    assert records == [0, 1, 2, 3, 4], "all calls still executed, provider order preserved"


def test_parallel_limit_zero_means_unlimited():
    """EXEC-01: 显式 0 = 不限制并行度(与 max_tool_rounds 0 同约定)。"""
    spec = make_test_model_spec(
        "read_probe",
        input_schema={
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    )
    snapshot = runtime_snapshot_for_model_specs(
        (spec,),
        run_id=_ROUND_RUN_ID,
        policies={
            spec.name: make_test_runtime_policy(
                "read_only",
                concurrency_mode="parallel_safe",
                resource_parameters=("slot",),
            )
        },
    )
    rendezvous = threading.Barrier(4, timeout=2)
    records: list[int] = []

    def execute_one(request):
        slot = int(request.call.arguments["slot"])
        rendezvous.wait()
        return _success(request, f"read {slot}")

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(
                task_attributes={"max_parallel_tool_calls": 0},
                tool_context=[],
                tool_runtime_snapshot=snapshot,
                cancellation_token=CancellationToken(),
            ),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[
                {"tool": "read_probe", "slot": idx} for idx in range(4)
            ],
            execute_one=execute_one,
            record_one=lambda record: records.append(int(record.call.arguments["slot"])),
        )
    )

    assert records == [0, 1, 2, 3], "barrier(4) proves all four overlapped (0 = unlimited)"


def _parallel_read_probe_snapshot():
    spec = make_test_model_spec(
        "read_probe",
        input_schema={
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    )
    policy = make_test_runtime_policy("read_only", concurrency_mode="parallel_safe", resource_parameters=("slot",))
    return runtime_snapshot_for_model_specs((spec,), run_id=_ROUND_RUN_ID, policies={spec.name: policy})


@pytest.mark.parametrize("configured", [12, 0])
def test_configured_parallel_limit_above_eight_really_runs_concurrently(configured):
    """参数减量第 2 批：配置 max_parallel_tool_calls 大于 8 或 0（不限制）必须真的生效。
    原线程池写死 min(8, …)，12 个调用只能 8 个同时跑，屏障等不齐就超时失败。"""
    snapshot = _parallel_read_probe_snapshot()
    rendezvous = threading.Barrier(12, timeout=5)
    records: list[int] = []

    def execute_one(request):
        slot = int(request.call.arguments["slot"])
        rendezvous.wait()
        return _success(request, f"read {slot}")

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(config=SimpleNamespace(max_parallel_tool_calls=configured)),
            params=SimpleNamespace(
                task_attributes={},
                tool_context=[],
                tool_runtime_snapshot=snapshot,
                cancellation_token=CancellationToken(),
            ),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[
                {"tool": "read_probe", "slot": idx} for idx in range(12)
            ],
            execute_one=execute_one,
            record_one=lambda record: records.append(int(record.call.arguments["slot"])),
        )
    )

    assert records == list(range(12)), "barrier(12) proves all twelve calls overlapped"


def test_mutating_effect_is_a_barrier_even_if_manifest_marks_parallel_safe():
    spec = make_test_model_spec(
        "write_probe",
        input_schema={
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    )
    snapshot = runtime_snapshot_for_model_specs(
        (spec,),
        run_id=_ROUND_RUN_ID,
        policies={
            spec.name: make_test_runtime_policy(
                "mutating",
                concurrency_mode="parallel_safe",
                approval_mode="never",
                resource_parameters=("slot",),
            )
        },
    )
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def execute_one(request):
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return _success(request, "written")

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(
                tool_context=[],
                tool_runtime_snapshot=snapshot,
                cancellation_token=CancellationToken(),
            ),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[
                {"tool": "write_probe", "slot": 0},
                {"tool": "write_probe", "slot": 1},
            ],
            execute_one=execute_one,
            record_one=lambda _record: None,
        )
    )

    assert maximum_active == 1


def test_parallel_segment_cancellation_blocks_later_barrier_and_pairs_every_call():
    reader = make_test_model_spec(
        "read_probe",
        input_schema={
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
            "additionalProperties": False,
        },
    )
    writer = make_test_model_spec(
        "write_probe",
        input_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    )
    snapshot = runtime_snapshot_for_model_specs(
        (reader, writer),
        run_id=_ROUND_RUN_ID,
        policies={
            reader.name: make_test_runtime_policy(
                "read_only",
                concurrency_mode="parallel_safe",
                resource_parameters=("slot",),
            ),
            writer.name: make_test_runtime_policy(
                "mutating",
                approval_mode="never",
            ),
        },
    )
    token = CancellationToken()
    rendezvous = threading.Barrier(2, timeout=2)
    executed: list[str] = []
    records: list[tuple[str, str]] = []
    lock = threading.Lock()

    def execute_one(request):
        with lock:
            executed.append(request.call.tool_name)
        if request.call.tool_name == "read_probe":
            rendezvous.wait()
            if request.call.arguments["slot"] == 0:
                token.cancel("test cancellation")
        return _success(request, "done")

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(),
            params=SimpleNamespace(
                tool_context=[],
                tool_runtime_snapshot=snapshot,
                cancellation_token=token,
            ),
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[
                {"tool": "read_probe", "slot": 0},
                {"tool": "read_probe", "slot": 1},
                {"tool": "write_probe"},
            ],
            execute_one=execute_one,
            record_one=lambda record: records.append(
                (record.call.tool_name, str(record.result.error_code or ""))
            ),
        )
    )

    assert executed == ["read_probe", "read_probe"]
    assert records == [
        ("read_probe", ""),
        ("read_probe", ""),
        ("write_probe", "CANCELLED"),
    ]


def test_tool_round_preserves_explicit_paths_despite_legacy_rebase_metadata():
    old_root = "/owner/tasks/req-new"
    selected_root = "/owner/tasks/req-old"
    attrs = {
        "conversation_rebase_from_task_root": old_root,
        "run_workspace": {"task_root": selected_root},
    }
    agent = SimpleNamespace(
        _current_run_params=SimpleNamespace(task_attributes=attrs),
        config=SimpleNamespace(memory_compact_auto_trigger_percent=90),
    )
    params = SimpleNamespace(task_attributes=attrs, tool_context=[])
    executed: list[dict[str, object]] = []

    def execute_one(request):
        executed.append(_payload(request.call))
        return _success(request, "{}")

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="tool round", backend="test"),
            calls=[
                {
                    "tool": "create_subagents",
                    "goal": f"在 {old_root}/output 继续实现",
                    "output_files": [f"{old_root}/output/app.py"],
                }
            ],
            execute_one=execute_one,
            record_one=lambda _record: None,
        )
    )

    assert executed == [
        {
            "tool": "create_subagents",
            "goal": f"在 {old_root}/output 继续实现",
            "output_files": [f"{old_root}/output/app.py"],
        }
    ]


def test_tool_round_preserves_explicit_cwd_without_agent_thread_local():
    owner_root = "/owner"
    selected_root = "/owner/tasks/2026-08-29/task-a"
    attrs = {
        "conversation_rebase_from_task_root": owner_root,
        "run_workspace": {"task_root": selected_root},
    }
    agent = SimpleNamespace(
        config=SimpleNamespace(memory_compact_auto_trigger_percent=90),
    )
    params = SimpleNamespace(task_attributes=attrs, tool_context=[])
    executed: list[dict[str, object]] = []

    def execute_one(request):
        executed.append(_payload(request.call))
        return _success(request, "{}")

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="tool round", backend="test"),
            calls=[
                {
                    "tool": "run_command",
                    "command": "mkdir -p workspace-check",
                    "working_dir": owner_root,
                }
            ],
            execute_one=execute_one,
            record_one=lambda _record: None,
        )
    )

    assert executed == [
        {
            "tool": "run_command",
            "command": "mkdir -p workspace-check",
            "working_dir": owner_root,
        }
    ]


def test_tool_round_does_not_rewrite_mixed_paths_in_natural_language():
    owner_root = "/owner"
    selected_root = "/owner/tasks/2026-08-29/task-a"
    attrs = {
        "conversation_rebase_from_task_root": owner_root,
        "run_workspace": {"task_root": selected_root},
    }
    agent = SimpleNamespace(
        _current_run_params=SimpleNamespace(task_attributes=attrs),
        config=SimpleNamespace(memory_compact_auto_trigger_percent=90),
    )
    params = SimpleNamespace(task_attributes=attrs, tool_context=[])
    executed: list[dict[str, object]] = []

    def execute_one(request):
        executed.append(_payload(request.call))
        return _success(request, "{}")

    already_rebased = f"{selected_root}/research/sample-f.md"
    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=2,
            response=ModelResponse(text="tool round", backend="test"),
            calls=[
                {
                    "tool": "create_subagents",
                    "goal": (
                        f"新产物写到 {owner_root}/research/new.md；"
                        f"已转换产物保持 {already_rebased}。"
                    ),
                    "output_files": [already_rebased],
                }
            ],
            execute_one=execute_one,
            record_one=lambda _record: None,
        )
    )

    assert executed == [
        {
            "tool": "create_subagents",
            "goal": (
                f"新产物写到 {owner_root}/research/new.md；"
                f"已转换产物保持 {already_rebased}。"
            ),
            "output_files": [already_rebased],
        }
    ]


def test_tool_round_separates_provider_arguments_from_host_completed_execution() -> None:
    public_arguments = {
        "artifact_ref": "run-web:fetch-1",
        "mode": "tail",
        "max_chars": 800,
    }
    host_arguments = {
        **public_arguments,
        "run_id": "run-web",
        "task_id": "task-web",
        "request_id": "request-web",
    }
    recorded = []

    def execute_one(request):
        assert request.model_call is not None
        assert request.model_call.arguments == public_arguments
        completed_call = replace(request.call, arguments=host_arguments)
        result = ToolResult.succeeded(
            completed_call,
            '{"ok": true, "content": "Copyright"}',
            facts=ToolSuccessFacts(effect_outcome="confirmed"),
        )
        return ToolExecution(
            completed_call,
            ActionDecision("allow"),
            result,
            ("received", "normalized", "running", "succeeded", "projected"),
        )

    execute_tool_round(
        _round_request(
            agent=SimpleNamespace(
                config=SimpleNamespace(memory_compact_auto_trigger_percent=0)
            ),
            params=SimpleNamespace(task_attributes={}, tool_context=[]),
            tool_rounds=1,
            response=ModelResponse(text="tool round", backend="test"),
            calls=[{"tool": "read_artifact", **public_arguments}],
            execute_one=execute_one,
            record_one=recorded.append,
        )
    )

    assert recorded[0].call.arguments == host_arguments
    assert recorded[0].model_visible_call.arguments == public_arguments
    assert recorded[0].model_payload == {
        "tool": "read_artifact",
        "call_id": "round-test-call-1",
        **public_arguments,
    }


def test_tool_round_stops_batch_when_new_tool_context_crosses_compact_budget():
    calls = [{"tool": "read_file", "path": f"fragment-{idx}.md"} for idx in range(10)]
    executed: list[str] = []
    records: list[tuple[str, bool, str]] = []
    params = SimpleNamespace(
        task_attributes={},
        tool_context=[],
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(memory_compact_auto_trigger_percent=50),
        backend=SimpleNamespace(context_window_tokens=1000),
    )

    def execute_one(request):
        path = str(request.call.arguments["path"])
        executed.append(path)
        return _success(request, "片段正文" * 40)

    def record_one(record):
        records.append(
            (
                str(record.payload.get("path") or ""),
                bool(record.result.ok),
                str(record.result.error_code or ""),
            )
        )
        record.params.tool_context.append(
            f"[tool-record round={record.tool_rounds} index={record.idx}]\n{record.result.output}"
        )

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="tool batch", backend="test"),
            calls=calls,
            execute_one=execute_one,
            record_one=record_one,
            current_prompt="系统上下文" * 70,
        )
    )

    assert 0 < len(executed) < len(calls)
    deferred = [item for item in records if item[2] == "CONTEXT_COMPACT_DEFERRED"]
    assert len(deferred) == len(calls) - len(executed)
    assert all(item[0].startswith("fragment-") and item[1] is False for item in deferred)
    assert any("剩余" in str(item) and "没有执行" in str(item) for item in params.tool_context)
    assert any("已登记为 CONTEXT_COMPACT_DEFERRED" in str(item) for item in params.tool_context)


def test_tool_round_records_deferred_content_tool_when_context_needs_compact():
    executed: list[str] = []
    records: list[tuple[str, bool, str, str]] = []
    params = SimpleNamespace(
        task_attributes={},
        tool_context=[
            "[tool-record round=1 index=1]\n[tool-output-record round=1 index=1]\n上一批读取结果"
        ],
        live_archive_state={},
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(memory_compact_trigger_percent=50),
        backend=SimpleNamespace(context_window_tokens=1000),
    )

    def execute_one(request):
        executed.append(request.call.tool_name)
        return _success(request, "不应该执行")

    def record_one(record):
        records.append(
            (
                str(record.payload["tool"]),
                bool(record.result.ok),
                str(record.result.error_code),
                str(record.result.output),
            )
        )

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=2,
            response=ModelResponse(text="tool batch", backend="test"),
            calls=[{"tool": "read_file", "path": "next-fragment.md"}],
            execute_one=execute_one,
            record_one=record_one,
            current_prompt="系统上下文" * 120,
        )
    )

    assert executed == []
    assert records == [
        (
            "read_file",
            False,
            "CONTEXT_COMPACT_DEFERRED",
            "CONTEXT_COMPACT_DEFERRED: 当前上下文需要先 compact/resume；本次工具调用未执行，恢复后从同一目标继续。",
        )
    ]
    assert any("已达到 compact 阈值" in str(item) for item in params.tool_context)
    assert "tool_context_checkpoint_required" not in params.live_archive_state


def test_tool_round_runs_first_reader_before_context_pressure_deferral():
    executed: list[str] = []
    params = SimpleNamespace(
        task_attributes={},
        tool_context=[],
        live_archive_state={},
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(memory_compact_auto_trigger_percent=50),
        backend=SimpleNamespace(context_window_tokens=1000),
    )

    def execute_one(request):
        executed.append(request.call.tool_name)
        return _success(request, "第一片段已读取")

    def record_one(record):
        record.params.tool_context.append(
            f"[tool-record round={record.tool_rounds} index={record.idx}]\n"
            f"[tool-output-record round={record.tool_rounds} index={record.idx}]\n"
            f"{record.result.output}"
        )

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=2,
            response=ModelResponse(text="tool batch", backend="test"),
            calls=[{"tool": "read_file", "path": "first-fragment.md"}],
            execute_one=execute_one,
            record_one=record_one,
            current_prompt="系统上下文" * 120,
        )
    )

    assert executed == ["read_file"]
    assert any("第一片段已读取" in str(item) for item in params.tool_context)
    assert "tool_context_checkpoint_required" not in params.live_archive_state


def test_tool_round_does_not_inject_checkpoint_work_after_chunked_read():
    params = SimpleNamespace(task_attributes={}, tool_context=[], live_archive_state={})
    agent = SimpleNamespace(config=SimpleNamespace(memory_compact_auto_trigger_percent=0))

    def execute_one(request):
        return _success(request, "第001章：南京，CP-001-037")

    def record_one(record):
        record.params.tool_context.append(f"[tool-record]\n{record.result.output}")

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="tool batch", backend="test"),
            calls=[{"tool": "read_file", "path": "data/long.txt", "offset": 0, "max_chars": 50000}],
            execute_one=execute_one,
            record_one=record_one,
            current_prompt="",
        )
    )

    assert not any("[tool-system:long-read-facts]" in str(item) for item in params.tool_context)
    assert not any("先把对象、事实" in str(item) for item in params.tool_context)
    assert any("第001章：南京，CP-001-037" in str(item) for item in params.tool_context)


def test_tool_round_defers_more_reading_to_compact_when_previous_results_already_exist():
    executed: list[str] = []
    records: list[tuple[str, bool, str]] = []
    params = SimpleNamespace(
        task_attributes={},
        tool_context=[
            "[tool-record round=3 index=1]\n[tool-output-record round=3 index=1]\n上一批读取结果"
        ],
        live_archive_state={},
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(memory_compact_trigger_percent=50),
        backend=SimpleNamespace(context_window_tokens=1000),
    )

    def execute_one(request):
        executed.append(request.call.tool_name)
        return _success(request, "不应该执行")

    def record_one(record):
        records.append(
            (str(record.payload["tool"]), bool(record.result.ok), str(record.result.error_code))
        )

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=4,
            response=ModelResponse(text="tool batch", backend="test"),
            calls=[{"tool": "read_file", "path": "next-fragment.md"}],
            execute_one=execute_one,
            record_one=record_one,
            current_prompt="系统上下文" * 120,
        )
    )

    assert executed == []
    assert records == [("read_file", False, "CONTEXT_COMPACT_DEFERRED")]
    assert any("CONTEXT_COMPACT_DEFERRED" in str(item) for item in params.tool_context)


def test_tool_round_allows_checkpoint_writes_at_compact_budget():
    executed: list[str] = []
    params = SimpleNamespace(
        task_attributes={},
        tool_context=[],
        live_archive_state={},
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(memory_compact_auto_trigger_percent=50),
        backend=SimpleNamespace(context_window_tokens=1000),
    )

    def execute_one(request):
        tool_name = request.call.tool_name
        executed.append(tool_name)
        return _success(request, "written")

    def record_one(record):
        record.params.tool_context.append(record.result.output)

    execute_tool_round(
        _round_request(
            agent=agent,
            params=params,
            tool_rounds=2,
            response=ModelResponse(text="tool batch", backend="test"),
            calls=[{"tool": "write_file", "path": "progress.json", "content": "{}"}],
            execute_one=execute_one,
            record_one=record_one,
            current_prompt="系统上下文" * 120,
        )
    )

    assert executed == ["write_file"]


def test_tool_round_treats_bundled_output_json_as_ordinary_write(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_tool_model_generation import _tool_loop_params

    agent = SimpleAgent(AgentConfig(model_backend='echo'), tmp_path)
    task = agent.subagents.create_run(goal='写普通JSON文件', thought='', plan=[], allowed_tools=['write_file'])
    task = agent.subagents.lifecycle.prepare_runner_attempt(task.id)
    output_json = Path(task.output_json)
    snapshot = agent.tools.runtime_snapshot(allowed_tools=['write_file'], run_id=task.id)
    params = replace(_tool_loop_params(), run_id=task.id, task_id=task.id,
        request_id=task.runner_active_attempt_id, attempt_id=task.runner_active_attempt_id,
        task_attributes={}, allowed_tools=['write_file'], tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=replace(_text_protocol_snapshot(), run_id=task.id))
    payload = {"tool": "write_file", "filesystem": {"path": str(output_json), "content": "{}"}}
    records: list[str] = []

    def execute_one(request):
        assert _payload(request.call) == payload
        return _success(request, "ok")

    def record_one(record):
        records.append(record.result.tool_name)

    request = _round_request(
            agent=agent,
            params=params,
            tool_rounds=1,
            response=ModelResponse(text="", backend="test"),
            calls=[payload],
            execute_one=execute_one,
            record_one=record_one,
        )
    request = replace(request, calls=[replace(call, run_id=task.id, attempt_id=task.runner_active_attempt_id)
        for call in request.calls])
    previous = set_current_subagent_context(agent, run_id=task.id, attempt_id=task.runner_active_attempt_id)
    try:
        completed = execute_tool_round(request)
    finally:
        restore_current_subagent_context(agent, previous)

    assert completed is False
    assert records == ["write_file"]
    assert agent.subagents.load(task.id).status == 'RUNNING'


def test_task_progress_items_attached_to_structured_progress() -> None:
    """task_progress 工具的 items 快照附加到 tool_progress 事件(TUI todo 面板数据源)。"""
    import json

    from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
        _task_progress_items_from_output,
    )

    output = json.dumps(
        {
            "ok": True,
            "items": [
                {"id": "a", "title": "阅读项目A", "status": "done"},
                {"id": "b", "title": "写报告", "status": "pending"},
            ],
        }
    )
    items = _task_progress_items_from_output(output)
    assert items == [
        {"id": "a", "title": "阅读项目A", "status": "done"},
        {"id": "b", "title": "写报告", "status": "pending"},
    ]
    assert _task_progress_items_from_output("not json") is None
    assert _task_progress_items_from_output("") is None


@pytest.mark.parametrize('require_human', [False, True])
def test_missing_owner_runtime_approval_never_invents_human_authority(require_human):
    call = _canonical_calls([{'tool': 'run_command', 'command': 'echo fixture'}])[0]
    execution = _approval_pending(SimpleNamespace(call=call))
    execution = replace(execution, decision=replace(execution.decision,
        evidence={'human_confirmation_required': require_human}))
    request = SimpleNamespace(agent=SimpleNamespace(), params=SimpleNamespace(request_id='missing-owner'),
                              tool_rounds=1, actor='model')
    if require_human:
        with pytest.raises(ValueError, match='requires canonical owner'):
            round_module._build_runtime_approval_request(request, 0, execution)
    else:
        approval, valid = round_module._build_runtime_approval_request(request, 0, execution)
        assert valid and 'owner_id' not in approval.binding


def test_human_long_arguments_keep_exact_target_above_bounded_preview():
    import hashlib

    text = 'long free text ' * 2000
    call = _canonical_calls([{'tool': 'run_command', 'evidence': text,
        'params': {'space_id': 'space-exact', 'asset_id': 'asset-exact', 'version_ref': 'version-exact'},
        'expected_revision': 17}])[0]
    request = SimpleNamespace(agent=SimpleNamespace())
    description = round_module._approval_description(request, 0, call, require_human=True)
    for value in ['space-exact', 'asset-exact', 'version-exact', '17']:
        assert value in description[:700]
    assert call.args_hash in description
    assert hashlib.sha256(text.encode()).hexdigest() in description
    preview, full = description.split('完整参数（已净化）：', 1)
    assert len(preview) < 2000
    assert text in full


@pytest.mark.parametrize('prefix_count', [1, 2])
@pytest.mark.parametrize('cause_kind', ['ordinary', 'source_unavailable', 'cancelled'])
def test_input_probe_error_pairs_only_unstarted_suffix_and_preserves_original_exception(monkeypatch, prefix_count, cause_kind):
    from agent_py_agent.agent.common.cancellation import ToolCancelled
    from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable

    causes = {'ordinary': RuntimeError('probe failed password=opaque-secret'),
        'source_unavailable': ToolWriteContextUnavailable('original input source unavailable'),
        'cancelled': ToolCancelled('original cancellation during probe')}
    original = causes[cause_kind]
    executed, records, probes = [], [], []

    def probe(agent, params, *, user_input_only=False):
        if user_input_only:
            return False
        probes.append(params)
        raise original

    from agent_py_agent.agent.agent_core.runtime import guidance

    monkeypatch.setattr(guidance, "has_pending_request_guidance", probe)
    params = SimpleNamespace(tool_context=[], consume_pending_turn_input=True)
    calls = [{'tool': 'read_file', 'path': f'input-{i}'} for i in range(prefix_count + 2)]
    monkeypatch.setattr(round_module, 'parallel_segment_end',
        lambda batch, position, **kwargs: min(position + prefix_count, len(batch)))
    monkeypatch.setattr(round_module, '_should_defer_for_compact', lambda *args: False)
    # 原执行体仍调用一次；这里只固定分段，不模拟工具结果的配对或输入安全点。
    def execute(request):
        executed.append(request.call.call_id)
        return _success(request, 'confirmed prefix effect')

    request = _round_request(agent=SimpleNamespace(), params=params, tool_rounds=1,
        response=ModelResponse(text='', backend='test'), calls=calls,
        execute_one=execute, record_one=records.append)
    with pytest.raises(type(original)) as raised:
        execute_tool_round(request)
    assert raised.value is original
    assert len(probes) == 1 and len(executed) == prefix_count
    assert len(records) == len(calls)
    assert [r.call.call_id for r in records] == [c.call_id for c in request.calls]
    for record in records[:prefix_count]:
        assert record.result.ok and record.result.effect_outcome == 'confirmed'
        assert record.result.handler_executed is True
    for record in records[prefix_count:]:
        assert record.result.effect_outcome == 'not_started'
        assert record.result.handler_executed is False
        assert record.result.failure_stage == 'runtime_gate'
        assert record.result.status == ('cancelled' if cause_kind == 'cancelled' else 'failed')
        assert 'opaque-secret' not in repr(record.result)
        assert type(original).__name__ in record.result.output
        assert record.result.metadata['reported_error_code'] == getattr(original, 'error_code', 'TURN_INPUT_PROBE_FAILED')


def test_input_probe_error_preserves_unknown_prefix_when_receipt_writer_fails(monkeypatch):
    original = RuntimeError('original probe failure')
    completed, recorded = [], []

    def probe(agent, params, *, user_input_only=False):
        if user_input_only:
            return False
        raise original

    from agent_py_agent.agent.agent_core.runtime import guidance

    monkeypatch.setattr(guidance, "has_pending_request_guidance", probe)
    params = SimpleNamespace(tool_context=[])
    monkeypatch.setattr(round_module, 'parallel_segment_end', lambda calls, position, **kwargs: position + 1)
    monkeypatch.setattr(round_module, '_should_defer_for_compact', lambda *args: False)

    def execute(request):
        completed.append(request.call.call_id)
        execution = _success(request, 'placeholder')
        uncertain = ToolResult.failed(request.call, 'original effect remains unknown',
            error_code='OUTCOME_UNKNOWN', failure_stage='execution',
            facts=ToolFailureFacts(effect_outcome='unknown', handler_executed=True))
        return replace(execution, result=uncertain)

    def record(row):
        if row.idx == 2:
            raise OSError('receipt writer unavailable')
        recorded.append(row)

    request = _round_request(agent=SimpleNamespace(), params=params, tool_rounds=1,
        response=ModelResponse(text='', backend='test'),
        calls=[{'tool': 'read_file', 'path': str(i)} for i in range(3)],
        execute_one=execute, record_one=record)
    with pytest.raises(RuntimeError) as raised:
        execute_tool_round(request)
    assert raised.value is original and len(completed) == 1
    assert [row.call.call_id for row in recorded] == [request.calls[0].call_id, request.calls[2].call_id]
    assert recorded[0].result.effect_outcome == 'unknown' and recorded[0].result.handler_executed is True
    assert recorded[-1].result.effect_outcome == 'not_started' and not recorded[-1].result.handler_executed
    assert 'unstarted call receipt 2: OSError' in original.__notes__


@pytest.mark.parametrize('started_count', [1, 2])
@pytest.mark.parametrize('outcome', ['confirmed', 'unknown', 'cancelled'])
def test_running_tool_input_error_records_actual_results_before_same_error(monkeypatch, started_count, outcome):
    from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input
    from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable

    release = threading.Event()
    original = ToolWriteContextUnavailable('original source lost while tools run')
    executed, records = [], []

    def reply(_request):
        release.set()
        raise original

    monkeypatch.setattr(tool_wait_input, 'reply_to_pending_input', reply)
    monkeypatch.setattr(round_module, 'parallel_segment_end',
        lambda calls, position, **kwargs: min(position + started_count, len(calls)))
    monkeypatch.setattr(round_module, '_should_defer_for_compact', lambda *args: False)

    def execute(request):
        executed.append(request.call.call_id)
        assert release.wait(3)
        execution = _success(request, 'actual completed result')
        if outcome != 'confirmed':
            result = ToolResult.failed(request.call, 'actual completed result',
                error_code='CANCELLED' if outcome == 'cancelled' else 'OUTCOME_UNKNOWN',
                failure_stage='execution', facts=ToolFailureFacts(handler_executed=True,
                    effect_outcome='unknown', status='cancelled' if outcome == 'cancelled' else 'failed'))
            execution = replace(execution, result=result)
        return execution

    request = _round_request(agent=SimpleNamespace(), params=SimpleNamespace(tool_context=[]),
        tool_rounds=1, response=ModelResponse(text='', backend='test'),
        calls=[{'tool': 'read_file', 'path': str(i)} for i in range(started_count + 1)],
        execute_one=execute, record_one=records.append)
    with pytest.raises(type(original)) as raised:
        execute_tool_round(request)
    assert raised.value is original
    assert len(executed) == started_count
    assert len(records) == len(request.calls)
    assert [row.call.call_id for row in records] == [call.call_id for call in request.calls]
    for row in records[:started_count]:
        assert row.result.handler_executed is True
        assert row.result.effect_outcome == ('confirmed' if outcome == 'confirmed' else 'unknown')
        assert row.result.status == {'confirmed': 'succeeded', 'unknown': 'failed', 'cancelled': 'cancelled'}[outcome]
        assert row.result.output == 'actual completed result'
    assert records[-1].result.handler_executed is False
    assert records[-1].result.effect_outcome == 'not_started'


def test_tool_settlement_precedes_parked_body_resume_and_is_carried_to_event(tmp_path):
    from agent_py_agent.agent.action_protocol import RunScope
    from agent_py_agent.agent.agent_core.tool_call_archive_record import archive_tool_call_record
    from agent_py_agent.agent.agent_core.tool_runtime_ledger import persist_tool_runtime_ledger
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call
    from agent_py_agent.tests.test_tool_operation_idempotency import _CountingTool

    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    tool = _CountingTool(started=entered, release=release)
    tool.runtime_policy = make_test_runtime_policy("read_only")
    repo = RuntimeRepository(tmp_path / "runtime.db")
    chain = repo.record_run_creation(owner_id="owner-a", run_id=_ROUND_RUN_ID, goal="g")
    agent = SimpleNamespace(root=tmp_path, home_paths=SimpleNamespace(owner_home_dir=tmp_path),
                            config=SimpleNamespace(tool_wait_input_reply_enabled=False),
                            subagents=SimpleNamespace(runtime_db=repo))
    rows = []

    def execute_one(work):
        call = work.call
        return execute_canonical_test_call(tmp_path, tools={call.tool_name: tool},
            tool_name=call.tool_name, arguments=call.arguments, call_id=call.call_id,
            operation_id=call.operation_id, run_id=call.run_id, attempt_id=call.attempt_id)

    def record_one(record):
        row = archive_tool_call_record(agent, record)
        rows.append(row)
        persist_tool_runtime_ledger(agent, row)

    scope = RunScope(request_id="req-clock", run_id=_ROUND_RUN_ID, task_id="task-clock", attempt_id=chain["attempt_id"])
    request = _round_request(agent=agent, params=SimpleNamespace(tool_context=[], task_attributes={},
        request_id=scope.request_id, task_id=scope.task_id, run_id=scope.run_id, run_scope=scope),
        tool_rounds=1, response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "counting_write", "value": 3}], execute_one=execute_one, record_one=record_one)
    call = replace(request.calls[0], attempt_id=chain["attempt_id"], operation_id="read-clock")
    steps = round_module.execute_tool_round_steps(replace(request, calls=[call]))
    try:
        parked = next(steps)
        assert entered.wait(5)
        parked.notify_when_ready(exited.set)
        release.set()
        assert exited.wait(5) and parked.exited()
        before_resume = time.time()
        assert not rows
        with pytest.raises(StopIteration):
            next(steps)
    finally:
        release.set()
        steps.close()
    [row] = rows
    [event] = repo.events_for_agent_run(chain["agent_run_id"], event_type="tool_completed")
    assert event["payload"]["operation_id"] == call.operation_id
    assert 0 < row["settled_at"] <= before_resume <= row["resumed_at"]
    assert (event["payload"]["settled_at"], event["payload"]["resumed_at"]) == (row["settled_at"], row["resumed_at"])


def test_cancelled_read_without_handler_has_no_settlement_clock(tmp_path):
    from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call
    from agent_py_agent.tests.test_tool_operation_idempotency import _CountingTool

    tool = _CountingTool()
    tool.runtime_policy = make_test_runtime_policy("read_only")
    token = CancellationToken()
    token.cancel("stop before handler")
    execution = execute_canonical_test_call(tmp_path, tools={"counting_write": tool}, tool_name="counting_write",
                                            arguments={"value": 3}, cancellation_token=token)
    assert not tool.calls and not execution.result.handler_executed
    assert execution.result.error_code == "CANCELLED"
    assert execution.settled_at is None
