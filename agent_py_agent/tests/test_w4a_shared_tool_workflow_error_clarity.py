# LLM: W4A 共享错误信封、合同登记、工作流/调度与叶子内置工具错误清晰度综合回归测试。
# 模块用途: 覆盖 CP-1..CP-5 与 Tier 4 叶子工具，验证具体错误分类、副作用真实性与可执行恢复提示。
from __future__ import annotations

import errno
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools.capability import (
    _resolution_outcome,
)
from agent_py_agent.agent.agent_core.orchestration.tools.create_session_task import (
    CreateSessionTaskTool,
)
from agent_py_agent.agent.agent_core.orchestration.tools.list_owner_sessions import (
    ListOwnerSessionsTool,
)
from agent_py_agent.agent.agent_core.orchestration.tools.send_session_message import (
    SendSessionMessageTool,
)
from agent_py_agent.agent.agent_core.orchestration.tools.session_task_control import (
    CancelSessionTaskTool,
    GetSessionTaskTool,
)
from agent_py_agent.agent.agent_core.runtime.guidance_tool import SendGuidanceTool
from agent_py_agent.agent.agent_core.tool_context.action_summary import (
    actionable_tool_result_summary,
)
from agent_py_agent.agent.agent_core.tool_context.live_summary import (
    _process_projection,
)
from agent_py_agent.agent.agent_core.tool_context.reducer import (
    _externalized_result_summary,
)
from agent_py_agent.agent.capability.asset_evolution import (
    route_evolution_lesson,
)
from agent_py_agent.agent.capability.memory_search_tool import MemorySearchTool
from agent_py_agent.agent.capability.persona_tool import (
    UpdatePersonaTool,
    _persona_read_result,
)
from agent_py_agent.agent.capability.session_history_read import (
    SessionHistoryRefusal,
    _format_store_read_error,
    _message_entry,
    _owned_thread,
)
from agent_py_agent.agent.contracts.error_taxonomy import (
    ERROR_CONTRACTS,
    error_contract,
)
from agent_py_agent.agent.contracts.errors import error_summary_for_display
from agent_py_agent.agent.plugin_deactivation import deactivate_plugin
from agent_py_agent.agent.plugin_enable_tool import PluginEnableTool
from agent_py_agent.agent.plugin_install_store import PluginInstallStore
from agent_py_agent.agent.plugin_installation import PluginInstallationError
from agent_py_agent.agent.plugin_remove_tool import PluginRemoveTool
from agent_py_agent.agent.runtime_errors import (
    compact_error_message,
    structured_exception_summary,
)
from agent_py_agent.agent.scheduler.precheck import PrecheckToolFailure
from agent_py_agent.agent.scheduler.repository import SchedulerNotFoundError
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.tooling._filesystem_search import SearchTextTool
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool
from agent_py_agent.agent.tooling.controlled_exec import ControlledExecTool
from agent_py_agent.agent.tooling.datasources_tool import DatasourcesTool
from agent_py_agent.agent.tooling.gateway_status import GatewayStatusTool
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPToolInfo
from agent_py_agent.agent.tooling.mcp_registration import build_proxy_tool
from agent_py_agent.agent.tooling.models import (
    ToolHandlerOutcome,
    os_error_outcome,
)
from agent_py_agent.agent.tooling.pty_sessions import (
    TerminalSessionTool,
    pty_session_registry,
)
from agent_py_agent.agent.tooling.registry_invoke import (
    _format_tool_exception,
    structured_tool_error,
)
from agent_py_agent.agent.tooling.result_display import (
    artifact_read_display,
    workflow_result_display,
)
from agent_py_agent.agent.tooling.runtime_contracts import (
    ToolFailureFacts,
    ToolResult,
    format_tool_error_details_line,
)
from agent_py_agent.agent.tooling.shell import ShellTool, ShellToolOptions
from agent_py_agent.agent.workflows.run_store import WorkflowExecutionError
from agent_py_agent.agent.workflows.step_watermarks import commit_verified_watermark
from agent_py_agent.agent.workflows.tool_steps import execute_tool_step
from agent_py_agent.tests._tool_runtime_harness import canonical_history_call


def _sample_call(name: str = "demo_tool"):
    return canonical_history_call(name, {}, call_id="call-w4a-1")


def test_cp1_format_tool_exception_timeout_and_mutating_guard() -> None:
    timeout_read = _format_tool_exception(
        TimeoutError("upstream timed out after 30s"),
        handler_started=False,
        is_mutating=False,
    )
    assert "超时" in timeout_read
    assert "权限" not in timeout_read and "文件编码" not in timeout_read

    timeout_mut = _format_tool_exception(
        TimeoutError("write lock wait exceeded"),
        handler_started=True,
        is_mutating=True,
    )
    assert "重试" not in timeout_mut
    assert "不可安全重复发送" in timeout_mut or "切勿原样重放" in timeout_mut

    perm = _format_tool_exception(PermissionError(errno.EACCES, "denied"))
    assert "权限不足" in perm and "PermissionError" in perm and "errno=13" in perm


def test_cp1_os_error_outcome_classifications() -> None:
    cases = [
        (TimeoutError("wait timed out"), False, "TOOL_TIMEOUT", ""),
        (TimeoutError("wait timed out"), True, "TOOL_RUNTIME_ERROR", "TOOL_TIMEOUT"),
        (PermissionError(errno.EACCES, "denied"), False, "TOOL_PERMISSION_DENIED", ""),
        (FileNotFoundError(errno.ENOENT, "missing"), False, "RESOURCE_NOT_FOUND", ""),
        (IsADirectoryError(errno.EISDIR, "is dir"), False, "TOOL_INVALID_ARGUMENTS", "PATH_IS_DIRECTORY"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte"), False, "TOOL_INVALID_ARGUMENTS", ""),
        (OSError(errno.ENOSPC, "no space left"), True, "TOOL_PERSISTENCE_FAILED", ""),
    ]
    for exc, mutating, expected_code, expected_reported in cases:
        outcome = os_error_outcome(
            "fs_op",
            exc,
            action_label="执行文件操作",
            effect_outcome="not_started" if not mutating else "unknown",
            is_mutating=mutating,
            stage="execution",
        )
        assert outcome.error_code == expected_code
        if expected_reported:
            assert outcome.reported_error_code == expected_reported
        details = outcome.result_envelope.get("error_details") or {}
        assert details.get("exception_type") == type(exc).__name__
        assert outcome.next_action
        if mutating:
            assert "重试" not in outcome.next_action


def test_cp1_structured_tool_error_and_render_for_prompt_error_details() -> None:
    outcome = structured_tool_error(
        "demo",
        "bad path",
        error_code="TOOL_INVALID_ARGUMENTS",
        hint="pass existing file",
        effect_outcome="not_started",
        next_action="Verify target path before calling again",
        error_details={
            "exception_type": "PermissionError",
            "errno": errno.EACCES,
            "stage": "open",
            "summary": "Bearer sk-secret-token-value permission denied",
        },
    )
    assert outcome.effect_outcome == "not_started"
    assert outcome.next_action == "Verify target path before calling again"

    res = ToolResult.failed(
        _sample_call(),
        outcome.output,
        error_code="TOOL_INVALID_ARGUMENTS",
        failure_stage="validation",
        facts=ToolFailureFacts(
            effect_outcome="not_started",
            metadata={
                "next_action": outcome.next_action,
                "error_details": outcome.result_envelope["error_details"],
            },
        ),
    )
    rendered = res.render_for_prompt()
    assert "[tool-error-details]" in rendered
    assert '"exception_type": "PermissionError"' in rendered
    assert "sk-secret-token-value" not in rendered
    assert "[tool-next-action]" in rendered
    line = format_tool_error_details_line({"exception_type": "OSError", "errno": 2, "stage": "read"})
    assert '"errno": 2' in line and '"stage": "read"' in line


def test_cp2_new_error_codes_registered_and_unregistered_preserved() -> None:
    expected_codes = (
        "DATASOURCE_WORKSPACE_NOT_AUTHORIZED",
        "DATASOURCE_OPERATION_FAILED",
        "PTY_OWNER_SESSION_LIMIT_REACHED",
        "PTY_GLOBAL_SESSION_LIMIT_REACHED",
        "PRECHECK_TOOL_FAILED",
        "SCHEDULER_EXECUTION_TARGET_FAILED",
        "TUI_APPLICATION_ERROR",
        "TUI_NONZERO_EXIT",
        "TURN_INPUT_PROBE_FAILED",
    )
    for code in expected_codes:
        assert code in ERROR_CONTRACTS
        assert error_contract(code).code == code

    unknown_res = ToolResult.failed(
        _sample_call(),
        "custom err",
        error_code="CUSTOM_UNREGISTERED_XYZ",
        failure_stage="execution",
    )
    assert unknown_res.error_code == "UNKNOWN_ERROR"
    assert unknown_res.metadata.get("reported_error_code") == "CUSTOM_UNREGISTERED_XYZ"

    text = error_summary_for_display("TOOL_PERMISSION_DENIED")
    assert text and text != "TOOL_PERMISSION_DENIED"
    compacted = compact_error_message(OSError(errno.EPERM, "Authorization: Bearer secret123"))
    assert "secret123" not in compacted and ("Errno 1" in compacted or "EPERM" in compacted)
    summary = structured_exception_summary(PermissionError(errno.EACCES, "denied"), stage="write")
    assert summary["exception_type"] == "PermissionError" and summary["errno"] == errno.EACCES


def test_cp3_reducer_action_summary_and_live_summary_preserve_recovery_fields() -> None:
    result = ToolResult.failed(
        _sample_call("manage_data"),
        json.dumps(
            {
                "error": "table missing",
                "reason": "TABLE_NOT_FOUND",
                "hint": "run list_tables first",
                "next_action": "Call list_tables to pick a valid table",
            },
            ensure_ascii=False,
        ),
        error_code="TOOL_INVALID_ARGUMENTS",
        failure_stage="validation",
        facts=ToolFailureFacts(
            effect_outcome="not_started",
            duration_ms=12,
            metadata={
                "next_action": "Call list_tables to pick a valid table",
                "error_details": {
                    "exception_type": "KeyError",
                    "stage": "lookup",
                    "summary": "orders_v2",
                },
            },
        ),
    )
    archive_record = {
        "id": "call-w4a-1",
        "artifact_ref": "artifact://tool/call-w4a-1",
        "model_summary": "custom prebuilt summary",
    }
    reduced = _externalized_result_summary(result, archive_record)
    assert "custom prebuilt summary" in reduced
    assert "[tool-next-action]" in reduced and "Call list_tables to pick a valid table" in reduced
    assert "[tool-error-details]" in reduced and '"exception_type": "KeyError"' in reduced
    assert "[tool-recovery;" in reduced

    summary_text = actionable_tool_result_summary(result, archive_record)
    assert '- error: "table missing"' in summary_text
    assert '- hint: "run list_tables first"' in summary_text
    assert '- next_action: "Call list_tables to pick a valid table"' in summary_text
    assert '- effect_outcome: "not_started"' in summary_text

    proj = _process_projection(
        {
            "status": "failed",
            "error": "command exited nonzero",
            "reason": "exit_2",
            "hint": "fix CLI flag",
            "next_action": "check --help",
            "effect_outcome": "failed",
            "failure_stage": "execution",
            "error_code": "COMMAND_FAILED",
            "stderr": "bad flag",
        }
    )
    for key in ("error", "reason", "hint", "next_action", "effect_outcome", "failure_stage", "error_code"):
        assert proj[key]


def test_cp4_mcp_protocol_remote_and_deactivated_closed_mapping() -> None:
    class _StubClient:
        def __init__(self, exc: Exception, *, closed: bool = False) -> None:
            self._exc = exc
            self._closed = closed

        def call_tool(self, name, arguments, **kwargs):
            raise self._exc

        def is_closed(self) -> bool:
            return self._closed

    proto_proxy = build_proxy_tool(
        _StubClient(MCPError("bad schema frame", code="MCP_PROTOCOL_ERROR")),
        "srv",
        MCPToolInfo("op", "srv", {}),
    )
    proto_out = proto_proxy.execute({})
    assert proto_out.error_code == "TOOL_RUNTIME_ERROR"
    assert proto_out.reported_error_code == "MCP_PROTOCOL_ERROR"

    closed_proxy = build_proxy_tool(
        _StubClient(MCPError("closed", code="MCP_CONNECTION_CLOSED"), closed=True),
        "srv",
        MCPToolInfo("op", "srv", {}),
    )
    closed_out = closed_proxy.execute({})
    assert closed_out.error_code == "TOOL_UNAVAILABLE"
    assert closed_out.reported_error_code == "MCP_CONNECTION_CLOSED"


def test_cp5_workflow_and_scheduler_extract_real_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailingDispatcher:
        def execute(self, tool_name, arguments, **kwargs):
            return ToolHandlerOutcome(
                tool_name,
                False,
                json.dumps({"error": "missing input table orders"}, ensure_ascii=False),
                error_code="RESOURCE_NOT_FOUND",
                reported_error_code="TABLE_ABSENT",
                effect_outcome="not_started",
                next_action="Pass an existing table name",
                recovery_hint="Check schema catalog",
            )

    step = SimpleNamespace(
        step_id="s1",
        step_type="tool",
        status="pending",
        effect_id="",
        error_code="",
        error_message="",
        needs_repair=False,
        input_snapshot={},
        output_snapshot={},
        escalation_result={},
    )
    run = SimpleNamespace(workflow_run_id="run-1", workflow_id="wf-1", business_context={})
    engine = SimpleNamespace(tool_dispatcher=_FailingDispatcher(), tool_registry=None)
    spec = {"tool_spec": {"tool_name": "query_tool", "arguments": {"x": 1}}}
    execute_tool_step(
        engine=engine,
        run=run,
        workflow={"workflow_id": "wf-1"},
        step=step,
        spec=spec,
        context={},
        outputs={},
    )
    assert step.status == "failed"
    assert step.error_message != "Tool failed"
    assert "missing input table orders" in step.error_message
    receipt = step.escalation_result["tool_receipt"]
    assert receipt["reported_error_code"] == "TABLE_ABSENT"
    assert receipt["next_action"] == "Pass an existing table name"

    exc = PrecheckToolFailure("PRECHECK_TOOL_FAILED", call_id="c-1")
    assert "PRECHECK_TOOL_FAILED" in str(exc) and "c-1" in str(exc)

    monkeypatch.setattr(
        ScheduleTool,
        "_execute",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("private_secret")),
    )
    sched_out = ScheduleTool(SimpleNamespace(scheduler_repository=object())).execute(
        {"action": "list", "metadata_only": True}
    )
    assert not sched_out.ok
    assert sched_out.output != "" and "private_secret" not in sched_out.output
    assert sched_out.effect_outcome == "not_started"
    assert sched_out.next_action

    cause = OSError(errno.EIO, "io broken")
    cause.error_code = "STEP_IO_ERR"  # type: ignore[attr-defined]
    record = SimpleNamespace(
        workflow_id="wf-1",
        status="failed",
        needs_repair=True,
        escalation_result={},
        workflow_run_id="run-1",
        steps=[],
    )
    wf_err = WorkflowExecutionError(record, cause)
    assert wf_err.reported_error_code == "STEP_IO_ERR"
    assert wf_err.receipt["reported_error_code"] == "STEP_IO_ERR"
    assert wf_err.receipt["error_type"] == "OSError"
    assert "io broken" in str(wf_err.receipt["error"])
    assert wf_err.receipt["next_action"]

    saved_wm: list[dict[str, object]] = []
    wm_store = SimpleNamespace(
        save_step_result=lambda _rid, _s: SimpleNamespace(revision=2),
        save_step_watermark=lambda _rid, _sid, _wm, **kw: saved_wm.append(kw)
        or SimpleNamespace(escalation_result=kw["publication"]),
    )
    wm_step = SimpleNamespace(
        step_id="s-wm",
        status="succeeded",
        watermark={"cursor": "10"},
        output_snapshot={},
        escalation_result={"attempt_id": "att-1", "effect_id": "eff-1"},
        started_at=1.0,
    )
    wm_run = SimpleNamespace(
        workflow_id="wf-wm",
        workflow_run_id="run-wm",
        owner_home=Path("/nonexistent_w4a_owner_root"),
        revision=1,
    )
    wm_engine = SimpleNamespace(owner_home=Path("/nonexistent_w4a_owner_root"), store=wm_store)
    commit_verified_watermark(engine=wm_engine, run=wm_run, step=wm_step, spec={})
    assert saved_wm and saved_wm[0]["publication"]["state"] == "repair"
    assert saved_wm[0]["publication"]["error_type"]
    assert saved_wm[0]["publication"]["error"]


def test_tier4_filesystem_gateway_datasources_controlled_exec_and_result_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "img.bin"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    bin_out = ReadFileTool(tmp_path, max_chars=2000).execute({"path": "img.bin"})
    assert not bin_out.ok
    assert bin_out.error_code == "BINARY_CONTENT"
    assert bin_out.effect_outcome == "not_started"

    (tmp_path / "note.txt").write_text("hi", encoding="utf-8")
    monkeypatch.setattr(Path, "open", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied")))
    perm_out = ReadFileTool(tmp_path, max_chars=2000).execute({"path": "note.txt"})
    assert perm_out.error_code == "TOOL_PERMISSION_DENIED"
    assert perm_out.effect_outcome == "not_started"

    monkeypatch.undo()
    search_tool = SearchTextTool(tmp_path, max_matches=50)
    monkeypatch.setattr(
        SearchTextTool,
        "_search_target",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError(errno.EACCES, "search dir denied")),
    )
    limit_out = search_tool.execute({"query": "needle"})
    assert not limit_out.ok
    assert limit_out.error_code == "TOOL_PERMISSION_DENIED"
    assert limit_out.effect_outcome == "not_started"

    assert WriteFileTool(tmp_path) is not None

    ce_out = ControlledExecTool().execute({"command": "echo hi", "apply": True})
    assert ce_out.error_code == "TOOL_UNAVAILABLE"
    assert ce_out.effect_outcome == "not_started"

    from agent_py_agent.agent.tooling import gateway_status

    monkeypatch.setattr(
        GatewayStatusTool,
        "_snapshot",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("secret_internal_val")),
    )
    gs_out = GatewayStatusTool(SimpleNamespace()).execute({"metadata_only": True})
    assert gs_out.error_code == "TOOL_RUNTIME_ERROR"
    assert gs_out.effect_outcome == "not_started"
    assert gs_out.output and "secret_internal_val" not in gs_out.output
    assert "RuntimeError" in gs_out.output

    ds_store = SimpleNamespace(
        owner_home=tmp_path,
        list_datasources=lambda **_kw: (_ for _ in ()).throw(PermissionError(errno.EACCES, "no read access")),
    )
    ds_out = DatasourcesTool(tmp_path, store=ds_store).execute({"action": "list"})
    assert ds_out.error_code == "DATASOURCE_OPERATION_FAILED"
    assert ds_out.effect_outcome == "not_started"
    assert "no read access" in ds_out.output

    card = workflow_result_display("run", {"error": "缺少步骤"}, ok=False, error_code="TOOL_PERMISSION_DENIED")
    assert "原因：" in card["summary"] and card["summary"] != "工作流 · run：失败\n原因：TOOL_PERMISSION_DENIED"
    art_card = artifact_read_display({"ok": False, "error_code": "RESOURCE_NOT_FOUND", "error": "missing ref"})
    assert "归档读取失败：" in art_card["summary"] and art_card["summary"] != "归档读取失败：RESOURCE_NOT_FOUND"


def test_tier4_capability_plugins_and_orchestration_clarity(tmp_path: Path) -> None:
    class _BrokenSearchMemory:
        def search_scoped_candidates_report(self, *_a, **_k):
            raise PermissionError(errno.EACCES, "memory unreadable")

    fake_agent = SimpleNamespace(
        memory=_BrokenSearchMemory(),
        _current_run_params=SimpleNamespace(context_scope="", task_attributes={"conversation_thread_id": "t-1"}),
        owner_policy=None,
    )
    ms_out = MemorySearchTool(fake_agent).execute({"query": "fact"})
    assert ms_out.error_code == "TOOL_PERMISSION_DENIED"
    assert ms_out.effect_outcome == "not_started"

    class _BrokenPersonaRepo:
        agents_source = None

        def list_entries(self, _target):
            raise FileNotFoundError(errno.ENOENT, "persona missing")

    pr_out = _persona_read_result(_BrokenPersonaRepo(), SimpleNamespace(action="list", target="user"))
    assert pr_out is not None
    assert pr_out.error_code == "RESOURCE_NOT_FOUND"
    assert pr_out.effect_outcome == "not_started"

    fake_conv_store = SimpleNamespace(
        threads=SimpleNamespace(
            load_report=lambda _tid: (None, {"error_type": "DataCorruptionError", "message": "corrupt line 3"})
        ),
        messages=SimpleNamespace(by_id_report=lambda _tid, _mid: (None, ["corrupt msg"])),
    )
    fake_hist_agent = SimpleNamespace(conversation_store=fake_conv_store)
    with pytest.raises(SessionHistoryRefusal) as ref1:
        _owned_thread(fake_hist_agent, "thread-valid-id")
    assert ref1.value.code == "TOOL_RUNTIME_ERROR"
    assert "corrupt line 3" in ref1.value.message
    with pytest.raises(SessionHistoryRefusal) as ref2:
        _message_entry(fake_hist_agent, "thread-valid-id", "msg-1")
    assert ref2.value.code == "TOOL_RUNTIME_ERROR"

    assert _resolution_outcome({"ok": False, "errors": []}).error_code == "TOOL_RUNTIME_ERROR"

    rem_tool = PluginRemoveTool(None, None, "op-1", None, "rev-1")
    stale_out = rem_tool.execute(
        {"plugin": "demo", "catalog_revision": "rev-old", "workspace": str(tmp_path), "permission_digest": "d"}
    )
    assert stale_out.error_code == "PLUGIN_CATALOG_STALE"
    assert stale_out.effect_outcome == "not_started"
    assert "尚未执行任何卸载" in stale_out.output and "卸载尚未完整确认" not in stale_out.output

    class _BrokenGuidance:
        def append_once(self, *_a, **_k):
            raise OSError(errno.EIO, "disk write error")

    class _OkGuidance:
        def append_once(self, *_a, **_k):
            return SimpleNamespace(guidance_id="g-ok-1")

        def receipt(self, _key):
            return SimpleNamespace(status="pending")

    class _FailWakes:
        def raise_signal(self, *_a, **_k):
            raise OSError(errno.EIO, "wake pipe broken")

    def _msg_agent(guidance_obj, wakes_obj=None):
        thread_b = SimpleNamespace(thread_id="thread-b", status="active", channel_bindings=(), metadata={}, owner_id="main")
        return SimpleNamespace(
            home_paths=SimpleNamespace(owner_provider="local", owner_kind="main", owner_id="main"),
            _capability_config_runtime_snapshot=SimpleNamespace(
                config=SimpleNamespace(
                    session_messaging_admin_enabled=True,
                    session_messaging_user_enabled=True,
                    session_task_admin_enabled=True,
                    session_pair_hourly_limit=0,
                )
            ),
            _current_run_params=SimpleNamespace(task_attributes={"conversation_thread_id": "thread-a"}),
            conversation_store=SimpleNamespace(
                threads=SimpleNamespace(load_report=lambda tid: (thread_b, None) if tid == "thread-b" else (None, None)),
                guidance=guidance_obj,
                wakes=wakes_obj,
            ),
        )

    err_msg_out = SendSessionMessageTool(_msg_agent(_BrokenGuidance())).execute(
        {"target_thread_id": "thread-b", "message": "hi", "__operation_id": "op-m1"}
    )
    assert not err_msg_out.ok
    assert err_msg_out.effect_outcome == "unknown"
    assert err_msg_out.error_code == "TOOL_PERSISTENCE_FAILED"
    assert "没有投递" not in err_msg_out.output

    wake_fail_out = SendSessionMessageTool(_msg_agent(_OkGuidance(), _FailWakes())).execute(
        {"target_thread_id": "thread-b", "message": "hi", "__operation_id": "op-m2"}
    )
    assert wake_fail_out.ok
    wake_body = json.loads(wake_fail_out.output)
    assert wake_body["message_id"] == "g-ok-1"
    assert wake_body["wake_status"] == "failed" and "wake pipe broken" in wake_body["wake_error"]

    class _BrokenTaskStore:
        def load(self, tid):
            return SimpleNamespace(task_id=tid, status="queued", conversation_request_id="", body_dedupe_key="k1")

        def advance(self, *_a, **_k):
            raise OSError(errno.EIO, "advance fail")

    cancel_agent = SimpleNamespace(conversation_store=SimpleNamespace(session_tasks=_BrokenTaskStore(), guidance=None))
    cancel_out = CancelSessionTaskTool(cancel_agent).execute({"task_id": "st-1"})
    assert not cancel_out.ok
    assert cancel_out.effect_outcome == "unknown"
    assert cancel_out.error_code == "TOOL_PERSISTENCE_FAILED"
    assert "状态未改变" not in cancel_out.output

    no_store_agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_provider="local", owner_kind="main", owner_id="main"),
        _current_run_params=SimpleNamespace(task_attributes={"conversation_thread_id": "thread-a"}),
        conversation_store=None,
    )
    los_out = ListOwnerSessionsTool(no_store_agent).execute({})
    assert los_out.error_code == "TOOL_UNAVAILABLE" and los_out.effect_outcome == "not_started"
    cst_out = CreateSessionTaskTool(no_store_agent).execute({"target_thread_id": "t2", "goal": "do work"})
    assert cst_out.error_code == "TOOL_UNAVAILABLE" and cst_out.effect_outcome == "not_started"
    gst_out = GetSessionTaskTool(no_store_agent).execute({"task_id": "t2"})
    assert gst_out.error_code == "TOOL_UNAVAILABLE" and gst_out.effect_outcome == "not_started"

    assert SendGuidanceTool is not None
    assert callable(route_evolution_lesson)
    assert UpdatePersonaTool is not None


def test_plugin_enable_distinguishes_pre_vs_post_side_effect_not_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_py_agent.tests.test_plugin_legacy_management import (
        confirm,
        fake_processes,
        fake_settled_deactivation,
        installed_manager,
        preview,
    )

    outcomes: list[ToolHandlerOutcome] = []
    original_execute = PluginEnableTool.execute

    def spy_execute(self, params: dict):
        outcome = original_execute(self, params)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(PluginEnableTool, "execute", spy_execute)

    # Case 1: Pre-side-effect not_committed (preparing write itself refuses before any mutation) -> not_started.
    pre_dir = tmp_path / "pre"
    pre_dir.mkdir()
    service_pre = installed_manager(pre_dir, legacy_sandbox_default=False)
    pre_preview = preview(service_pre)
    original_change = PluginInstallStore.change_activation

    def fail_preparing(store, request):
        if request.activation.phase == "preparing":
            raise PluginInstallationError("storage_unavailable", "lock failed before preparing", commit_state="not_committed")
        return original_change(store, request)

    with monkeypatch.context() as ctx:
        ctx.setattr(PluginInstallStore, "change_activation", fail_preparing)
        pre_res = confirm(service_pre, pre_preview, request="pre-confirm")
    assert pre_res["state"] == "failed"
    assert outcomes[-1].effect_outcome == "not_started"
    assert "未触发任何启用或环境变更" in outcomes[-1].output

    # Case 2: Post-preparing / post-environment publish raises not_committed -> failed, never not_started.
    post_dir = tmp_path / "post_prep"
    post_dir.mkdir()
    service_post = installed_manager(post_dir, legacy_sandbox_default=False)
    with monkeypatch.context() as ctx:
        fake_processes(ctx)
        post_preview = preview(service_post)

        def fail_active(store, request):
            if request.activation.phase == "active":
                raise PluginInstallationError("storage_unavailable", "lock failed on publish", commit_state="not_committed")
            return original_change(store, request)

        ctx.setattr(PluginInstallStore, "change_activation", fail_active)
        post_res = confirm(service_post, post_preview, request="post-confirm")
    assert post_res["state"] == "failed"
    assert outcomes[-1].effect_outcome == "failed"
    assert outcomes[-1].error_code == "TOOL_RUNTIME_ERROR"
    assert outcomes[-1].result_envelope["plugin_enable"]["commit_state"] == "not_committed"
    assert "未触发任何启用或环境变更" not in outcomes[-1].output
    assert "已执行" in outcomes[-1].output

    # Case 3: Legacy re-enable after _retire_before_enable revokes/releases old generation, then raises not_committed -> failed.
    retire_dir = tmp_path / "post_retire"
    retire_dir.mkdir()
    service_retire = installed_manager(retire_dir, legacy_sandbox_default=False)
    with monkeypatch.context() as ctx:
        fake_processes(ctx)
        first_preview = preview(service_retire, request="first-preview")
        assert confirm(service_retire, first_preview, request="first-confirm")["state"] == "succeeded"
        fake_settled_deactivation(ctx)
        reenable_preview = preview(service_retire, request="reenable-preview")

        def drifted_retire(context, entry):
            retired = deactivate_plugin(context.owner, context.repository, entry, "fixture-retire-drift")
            return retired.installation, retired.report

        ctx.setattr("agent_py_agent.agent.plugin_enable_tool.retire_for_enable", drifted_retire)
        retire_res = confirm(service_retire, reenable_preview, request="retire-confirm")
    assert retire_res["state"] == "failed"
    assert retire_res["details"]["reason"] == "revision_conflict"
    assert retire_res["details"]["commit_state"] == "not_committed"
    assert outcomes[-1].effect_outcome == "failed"
    assert "未触发任何启用或环境变更" not in outcomes[-1].output
    assert "已执行" in outcomes[-1].output


def test_plugin_remove_after_deactivation_maps_not_committed_to_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_py_agent.tests.test_plugin_legacy_management import (
        confirm,
        fake_processes,
        fake_settled_deactivation,
        installed_manager,
        preview,
    )

    outcomes: list[ToolHandlerOutcome] = []
    original_execute = PluginRemoveTool.execute

    def spy_execute(self, params: dict):
        outcome = original_execute(self, params)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(PluginRemoveTool, "execute", spy_execute)

    # Pre-deactivation missing entry not_committed still maps to not_started.
    rem_dir = tmp_path / "rem"
    rem_dir.mkdir()
    service = installed_manager(rem_dir, legacy_sandbox_default=False)
    missing_tool = PluginRemoveTool(service.context.owner, None, "op-missing", None, "rev-1")
    with monkeypatch.context() as ctx:
        ctx.setattr(
            PluginInstallStore,
            "remove",
            lambda *_a, **_k: (_ for _ in ()).throw(
                PluginInstallationError("plugin_missing", "plugin absent", commit_state="not_committed")
            ),
        )
        missing_out = missing_tool.execute(
            {"plugin": "demo", "catalog_revision": "rev-1", "workspace": str(tmp_path), "permission_digest": "d"}
        )
    assert missing_out.effect_outcome == "not_started"
    assert "尚未执行任何卸载动作" in missing_out.output

    # Real deactivation succeeded (released=True, authority_revoked=True), then remove() raises not_committed -> failed.
    fake_processes(monkeypatch)
    fake_settled_deactivation(monkeypatch)
    first_preview = preview(service, request="rem-enable-preview")
    assert confirm(service, first_preview, request="rem-enable-confirm")["state"] == "succeeded"

    with monkeypatch.context() as ctx:
        ctx.setattr(
            PluginInstallStore,
            "remove",
            lambda *_a, **_k: (_ for _ in ()).throw(
                PluginInstallationError("storage_unavailable", "remove lock unavailable", commit_state="not_committed")
            ),
        )
        rem_res = service.command("/plugins remove sample-peek", revision=service.catalog().revision, request_id="rem-fail")
    assert rem_res["state"] == "failed"
    assert rem_res["details"]["released"] is True
    assert rem_res["details"]["authority_revoked"] is True
    assert rem_res["details"]["commit_state"] == "not_committed"
    assert outcomes[-1].effect_outcome == "failed"
    assert outcomes[-1].error_code == "TOOL_RUNTIME_ERROR"
    assert "尚未执行任何卸载动作" not in outcomes[-1].output
    assert "已完成停用与环境释放" in outcomes[-1].output and "未提交" in outcomes[-1].output


def test_p2_rework_scheduler_metadata_only_pty_and_session_history_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P2-1: ScheduleTool metadata_only=True must never echo raw exception strings from callers.
    monkeypatch.setattr(
        ScheduleTool,
        "_execute",
        lambda *_a, **_k: (_ for _ in ()).throw(SchedulerNotFoundError("secret-job-alpha-name")),
    )
    sched_out = ScheduleTool(SimpleNamespace(scheduler_repository=object())).execute(
        {"action": "get", "job_id": "job-1", "metadata_only": True}
    )
    assert not sched_out.ok
    assert sched_out.error_code == "SCHEDULER_NOT_FOUND"
    assert sched_out.effect_outcome == "not_started"
    sched_body = json.loads(sched_out.output)
    assert sched_body["metadata_only"] is True
    assert sched_body["exception_type"] == "SchedulerNotFoundError"
    assert sched_body["error"] == "scheduler 只读查询未成功（SchedulerNotFoundError）"
    assert "secret-job-alpha-name" not in sched_out.output

    # P2-2: TerminalSessionTool _write and _resize OSError handlers report accurate stage/message/effect_outcome.
    shell = ShellTool(tmp_path, options=ShellToolOptions(workspace_roots=[tmp_path]))
    pty_tool = TerminalSessionTool(shell)
    monkeypatch.setattr(
        pty_session_registry,
        "write",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EIO, "write pipe failed")),
    )
    write_out = pty_tool.execute({"action": "write", "session_id": "pty-1", "data": "echo hi"})
    assert not write_out.ok
    assert write_out.error_code == "COMMAND_FAILED"
    assert write_out.effect_outcome == "not_started"
    assert "写入终端会话失败" in write_out.output and "启动终端会话失败" not in write_out.output
    assert write_out.result_envelope["error_details"]["stage"] == "write"

    monkeypatch.setattr(
        pty_session_registry,
        "resize",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EIO, "ioctl resize failed")),
    )
    resize_out = pty_tool.execute({"action": "resize", "session_id": "pty-1", "columns": 100, "rows": 40})
    assert not resize_out.ok
    assert resize_out.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert resize_out.reported_error_code == "COMMAND_FAILED"
    assert resize_out.effect_outcome == "unknown"
    assert "调整终端尺寸失败" in resize_out.output and "启动终端会话失败" not in resize_out.output
    assert resize_out.result_envelope["error_details"]["stage"] == "resize"

    # P2-3: _format_store_read_error must never emit "str: ..." prefix and must redact secrets.
    assert _format_store_read_error("corrupt msg") == "corrupt msg"
    dict_formatted = _format_store_read_error(
        {"error_type": "DataCorruptionError", "message": "corrupt line 3 Bearer sk_secret_token_123"}
    )
    assert not dict_formatted.startswith("str:")
    assert "DataCorruptionError: corrupt line 3" in dict_formatted
    assert "sk_secret_token_123" not in dict_formatted
