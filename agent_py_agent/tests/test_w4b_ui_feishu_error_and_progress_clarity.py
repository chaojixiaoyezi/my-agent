from __future__ import annotations

import errno
import io
import json
import logging
import queue
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply
from agent_py_agent.agent.adapter.feishu_agent_panel import (
    handle_panel_card_action,
    sign_panel_binding,
)
from agent_py_agent.agent.adapter.feishu_ws import FeishuRetryableEventError, FeishuWsClient
from agent_py_agent.agent.adapter.manager import (
    ChannelManager,
    _calm_im_turn_notices,
    _render_gateway_progress,
)
from agent_py_agent.agent.adapter.protocol import provider_message_reference
from agent_py_agent.agent.conversation.channels import ChannelTargetDecision
from agent_py_agent.agent.delivery import ChannelAdapterRegistry, ReplyEnvelope
from agent_py_agent.agent.delivery.registry import ChannelCapabilities
from agent_py_agent.agent.delivery.service import ChannelDeliveryContext, DeliveryService
from agent_py_agent.agent.gateway_parts.http_handlers import (
    _archived_result_body,
    _project_public_progress_rows,
    _public_result,
    _ResultAccessContext,
)
from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts import plain_handlers, rendering, slash_commands, tui
from agent_py_agent.cli.chat_parts.plain_state import ChatJob
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_background_agents import _format_bg_lifecycle_failure
from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    TuiRenderContext,
    _compact_terminal_label,
    _tool_status_text,
    render_tui_snapshot,
)
from agent_py_agent.cli.chat_parts.tui_model_menu import _request_data_sync
from agent_py_agent.cli.chat_parts.tui_permissions_menu import request_permissions
from agent_py_agent.cli.chat_parts.tui_runtime import (
    TuiEventSequencer,
    TuiRuntime,
    TuiStateStore,
    TuiTurnSummary,
)
from agent_py_agent.cli.chat_parts.tui_worker import _tui_worker_body
from agent_py_agent.cli.chat_parts.tui_worker_local import _worker_local_path
from agent_py_agent.cli.chat_parts.tui_worker_paths import (
    _format_gateway_client_failure,
    _gateway_outcome,
    _worker_gateway_path,
)


def _ok_http_response(body: dict) -> MagicMock:
    resp = MagicMock()
    resp.status = 200
    resp.read.return_value = json.dumps(body, ensure_ascii=False).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def test_http_progress_projects_runtime_progress_and_redacts_secrets() -> None:
    rows = [
        json.dumps(
            {
                "kind": "runtime_progress",
                "verbose_level": "normal",
                "text": "模型服务 HTTP 429，2.5 秒后自动重试（第 2/4 次） Bearer sk-secret-token-1234567890",
                "retry": {
                    "scope": "transport",
                    "attempt": 2,
                    "total": 4,
                    "wait_seconds": 2.5,
                    "http_status": 429,
                    "error_type": "ProviderRateLimitError",
                    "api_base": "https://internal.secret.local/v1",
                    "headers": {"Authorization": "Bearer secret"},
                },
                "provider_queue": {
                    "phase": "waiting",
                    "queue_position": 3,
                    "queued_count": 5,
                    "wait_seconds": 4.0,
                    "internal_host": "secret-node-01",
                },
                "preview_max_chars": 200,
                "updated_at": "2026-12-05T00:00:00Z",
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "kind": "runtime_progress",
                "verbose_level": "off",
                "text": "不应展示的低优先级调试行",
            },
            ensure_ascii=False,
        ),
    ]

    events, next_cursor = _project_public_progress_rows(rows, channel="feishu", next_cursor=2)

    assert next_cursor == 2
    assert len(events) == 1
    ev = events[0]
    assert ev["kind"] == "runtime_progress"
    assert ev["verbose_level"] == "normal"
    assert "sk-secret-token-1234567890" not in ev["text"]
    assert ev["retry"] == {
        "scope": "transport",
        "attempt": 2,
        "total": 4,
        "wait_seconds": 2.5,
        "http_status": 429,
        "error_type": "ProviderRateLimitError",
    }
    assert ev["provider_queue"] == {
        "phase": "waiting",
        "queue_position": 3,
        "queued_count": 5,
        "wait_seconds": 4.0,
    }
    serialized = json.dumps(ev, ensure_ascii=False)
    assert "internal.secret.local" not in serialized
    assert "secret-node-01" not in serialized
    assert ev["preview_max_chars"] == 200
    assert ev["updated_at"] == "2026-12-05T00:00:00Z"


def test_http_public_result_never_returns_blank_or_unknown_error_on_failure() -> None:
    raw_failed = _public_result(
        {
            "id": "req-no-code",
            "ok": False,
            "status": "failed",
            "error": "unknown",
            "user_error": "",
            "http_status": 502,
            "copy_commands": ["/model"],
            "next_action": "请检查服务状态或切换模型",
        }
    )
    assert raw_failed["error_code"] == "UNKNOWN_ERROR"
    assert raw_failed["user_error"] and raw_failed["user_error"] != "unknown"
    assert raw_failed["error"] == raw_failed["user_error"]
    assert raw_failed["http_status"] == 502
    assert raw_failed["copy_commands"] == ["/model"]
    assert "检查服务状态" in str(raw_failed["next_action"])

    pending = _public_result({"id": "req-pending", "ok": False, "status": "work_pending"})
    assert pending["error"] == ""


def test_feishu_manager_renders_runtime_progress_and_rich_tool_failure() -> None:
    retry_line = _render_gateway_progress(
        {
            "kind": "runtime_progress",
            "verbose_level": "normal",
            "text": "正在等待模型接口恢复，预计 3.0 秒后重试",
            "retry": {"http_status": 503, "attempt": 2, "total": 4, "wait_seconds": 3.0},
        }
    )
    assert "HTTP 503" in retry_line
    assert "预计 3.0 秒后重试" in retry_line

    final_retry_line = _render_gateway_progress(
        {
            "kind": "runtime_progress",
            "retry": {
                "final": True,
                "error_code": "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED",
                "wait_seconds": 15.0,
            },
        }
    )
    assert "总时长上限" in final_retry_line
    assert "等待" not in final_retry_line

    tool_line = _render_gateway_progress(
        {
            "kind": "tool_progress",
            "tool": "run_command",
            "status": "失败",
            "phase": "failed",
            "elapsed_seconds": 1.5,
            "error_category": "permission",
            "error_code": "TOOL_PERMISSION_DENIED",
            "next_action": "请确认目录权限后重试",
        }
    )
    assert "执行失败：run_command" in tool_line
    assert "TOOL_PERMISSION_DENIED" in tool_line
    assert "请确认目录权限后重试" in tool_line


def test_feishu_manager_poll_response_parity_and_calm_notices(caplog: pytest.LogCaptureFixture) -> None:
    manager = ChannelManager(gateway_port=8420)
    manager._reply_poll_client.credentials = SimpleNamespace(headers=lambda: {})
    pending = PendingGatewayReply("req-feishu-1", "feishu", "ou_1", "om_1", conversation_id="oc_1")

    # 1. Never emits "错误: unknown" even when Gateway error body says "unknown"
    resp_unknown = _ok_http_response({"id": "req-feishu-1", "ok": False, "error": "unknown"})
    with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=resp_unknown):
        text = manager._poll_gateway_once(pending, interval=0.0)
    assert text is not None
    assert "错误: unknown" not in text
    assert "UNKNOWN_ERROR" in text
    assert provider_message_reference("req-feishu-1") in text
    assert "未知失败" in text or "任务处理失败" in text

    # 2. Renders HTTP status, user_error, next_action, and request_id
    resp_429 = _ok_http_response(
        {
            "id": "req-feishu-429",
            "ok": False,
            "error_code": "PROVIDER_RATE_LIMITED",
            "http_status": 429,
            "user_error": "当前模型请求触发限流，已达重试上限。",
            "next_action": "请稍后重试或发送 /model 切换模型。",
        }
    )
    with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=resp_429):
        text_429 = manager._poll_gateway_once(pending, interval=0.0)
    assert text_429 is not None
    assert "HTTP 429" in text_429
    assert "触发限流" in text_429
    assert "建议下一步：请稍后重试或发送 /model 切换模型。" in text_429
    assert provider_message_reference("req-feishu-429") in text_429

    # 3. Handled non-uncertain operation_verification & max-tokens render calmly without "错误"
    resp_calm = _ok_http_response(
        {
            "id": "req-feishu-calm",
            "ok": True,
            "turn_end_reason": "max-tokens",
            "response": "已生成部分结论。",
            "operation_verification": {"status": "not_started", "operation_count": 1},
        }
    )
    with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=resp_calm):
        text_calm = manager._poll_gateway_once(pending, interval=0.0)
    assert text_calm is not None
    assert "已生成部分结论。" in text_calm
    assert "长度限制" in text_calm
    assert "未开始执行" in text_calm
    assert not text_calm.startswith("错误")

    # 4. Poll exception logs rate-limited warning with type & errno
    with caplog.at_level(logging.WARNING):
        with patch(
            "agent_py_agent.agent.adapter.manager.open_authenticated_request",
            side_effect=OSError(errno.ECONNREFUSED, "conn refused"),
        ):
            assert manager._poll_gateway_once(pending, interval=0.0) is None
            assert manager._poll_gateway_once(pending, interval=0.0) is None
    poll_logs = [r.getMessage() for r in caplog.records if "gateway reply poll failed" in r.getMessage()]
    assert len(poll_logs) == 1
    assert "error_type=ConnectionRefusedError" in poll_logs[0]
    assert f"errno={errno.ECONNREFUSED}" in poll_logs[0]


def test_feishu_ws_panel_and_delivery_service_log_exceptions_and_guide_users(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ws_client = FeishuWsClient(
        app_id="cli_app",
        app_secret="sec_key",
        on_payload=lambda _data: (_ for _ in ()).throw(OSError(errno.EIO, "io fail")),
    )
    with patch(
        "agent_py_agent.agent.adapter.feishu_group_events.lark_group_event_payload",
        return_value={"header": {}},
    ):
        with caplog.at_level(logging.WARNING):
            with pytest.raises(FeishuRetryableEventError):
                ws_client._handle_group_event(SimpleNamespace())
    ws_logs = [r.getMessage() for r in caplog.records if "feishu_group_event" in r.getMessage()]
    assert ws_logs and "error_type=OSError" in ws_logs[0] and f"errno={errno.EIO}" in ws_logs[0]

    home_root = tmp_path / "home"
    identity = OwnerIdentity(provider="feishu", owner_kind="user", owner_id="ou_1")
    resolved = resolve_owner_home(home_root, identity)
    binding_ref = sign_panel_binding(
        resolved.home_dir,
        {
            "schema": "feishu_panel_binding.v1",
            "binding_id": "abcd1234",
            "channel": "feishu",
            "owner": {"provider": "feishu", "owner_kind": "user", "owner_id": "ou_1"},
            "audience": "group_public",
            "actor_id": "ou_1",
            "origin_conversation_id": "oc_group_1",
        },
    )
    panel_adapter = SimpleNamespace(my_agent_home=str(home_root))
    bad_card = handle_panel_card_action(
        panel_adapter,
        {"value": {"kind": "my_agent_panel_action", "binding_ref": "bad.ref.sig"}},
    )
    assert bad_card is not None and "/agents" in bad_card["toast"]["content"]

    from agent_py_agent.agent.adapter.feishu_agent_panel import (
        _panel_state_path,
        _write_panel_state,
    )

    _write_panel_state(
        _panel_state_path(resolved.home_dir, "abcd1234"),
        {"schema_version": "feishu_panel_state.v1", "message_id": "om_card", "chat_id": "oc_group_1"},
    )
    caplog.clear()
    with patch(
        "agent_py_agent.agent.adapter.feishu_agent_panel._current_group_member",
        side_effect=RuntimeError("boom"),
    ):
        with caplog.at_level(logging.WARNING):
            res = handle_panel_card_action(
                panel_adapter,
                {
                    "value": {"kind": "my_agent_panel_action", "binding_ref": binding_ref},
                    "operator_open_id": "ou_1",
                    "message_id": "om_card",
                    "chat_id": "oc_group_1",
                },
            )
    assert res is not None and "重试" in res["toast"]["content"]
    assert any("error_type=RuntimeError" in r.getMessage() for r in caplog.records)
    del binding_ref

    registry = ChannelAdapterRegistry()
    failing_adapter = SimpleNamespace(
        adapter_name="feishu",
        start_progress_message=MagicMock(side_effect=OSError(errno.ETIMEDOUT, "timed out")),
    )
    registry.register_adapter(
        "feishu",
        failing_adapter,
        capabilities=ChannelCapabilities(edit_progress=True),
        target_validator=lambda *_a: ChannelTargetDecision(allowed=True, channel="feishu", target_kind="group"),
    )
    service = DeliveryService(registry)
    ctx = ChannelDeliveryContext(channel="feishu", target="oc_1", mode="reply", reply_to="om_1", idempotency_key="k1")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        receipt = service.deliver_progress(ctx, ReplyEnvelope(content="进度文本", format="text"))
    assert receipt.ok is False and receipt.error_code == "CHANNEL_PROGRESS_IO_FAILED"
    assert any(
        "error_type=TimeoutError" in r.getMessage() and f"errno={errno.ETIMEDOUT}" in r.getMessage()
        for r in caplog.records
    ) or any(
        "error_type=OSError" in r.getMessage() and f"errno={errno.ETIMEDOUT}" in r.getMessage()
        for r in caplog.records
    )


def test_plain_handlers_print_failures_for_all_failed_gateway_turns_and_calm_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 同进程先前测试创建的 TUI 应用可能遗留全局输出 sink；本用例只断言 plain CLI 的真实 stdout。
    monkeypatch.setattr(rendering, "_TUI_OUTPUT_SINK", None)
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _paths: True)
    monkeypatch.setattr(
        plain_handlers,
        "_make_chunk_handler",
        lambda *_a, **_k: (lambda _chunk: False, [False]),
    )
    monkeypatch.setattr(
        plain_handlers,
        "submit_chat_request",
        lambda *_a, **_k: ("req-plain-1", tmp_path / "req.chunks.jsonl", tmp_path / "req.json"),
    )
    monkeypatch.setattr(
        plain_handlers,
        "poll_gateway_chunks",
        lambda _req: {
            "id": "req-plain-1",
            "ok": False,
            "status": "failed",
            "error_code": "PROVIDER_RATE_LIMITED",
            "http_status": 429,
            "user_error": "当前模型请求触发限流。",
            "response": "",
        },
    )
    monkeypatch.setattr(plain_handlers, "_print_gateway_timing", lambda *_a: None)
    ctx = plain_handlers.PlainJobContext(
        job=SimpleNamespace(user="测试", prompt_files=[], show_prompt=False, inject=[], completion_status=""),
        agent=SimpleNamespace(config=SimpleNamespace(agent_name="agent")),
        args=SimpleNamespace(no_save=False, gateway_timeout=1),
        paths=SimpleNamespace(terminal=tmp_path / "terminal"),
        assistant_outputs=[],
        build_history_context=lambda: "",
    )
    plain_handlers._plain_gateway_handle(ctx)
    out = capsys.readouterr().out
    assert "HTTP 429" in out
    assert "当前模型请求触发限流。" in out
    assert "PROVIDER_RATE_LIMITED" in out

    # Calm max-tokens + not_started verification prints [提示] and completes cleanly
    monkeypatch.setattr(
        plain_handlers,
        "poll_gateway_chunks",
        lambda _req: {
            "id": "req-plain-2",
            "ok": True,
            "turn_end_reason": "max-tokens",
            "response": "半段正文",
            "operation_verification": {"status": "not_started", "operation_count": 1},
        },
    )
    plain_handlers._plain_gateway_handle(ctx)
    out2 = capsys.readouterr().out
    assert "[提示]" in out2 and "长度限制" in out2 and "未开始执行" in out2


def test_tui_worker_paths_b5_diagnostics_and_e1_calm_max_tokens() -> None:
    runtime = TuiRuntime("w4b-session")
    ctx = SimpleNamespace(
        job=SimpleNamespace(show_prompt=False),
        cfg=SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0]),
    )
    # B5: even when user_error is populated on generic/transient errors, diagnostics attach
    # (only the public request_id is echoed; the record-internal "id" is never shown as a request number).
    response = {
        "request_id": "req-b5",
        "ok": False,
        "status": "failed",
        "error_code": "GATEWAY_WORKER_UNHANDLED_ERROR",
        "user_error": gateway_client_error_message("GATEWAY_WORKER_UNHANDLED_ERROR"),
        "duration_seconds": 3.4,
        "attempts": 2,
    }
    _text, _rec, summary = _gateway_outcome(ctx, response)
    assert summary.ok is False
    assert "错误码 GATEWAY_WORKER_UNHANDLED_ERROR" in summary.error
    assert "请求 req-b5" in summary.error
    assert "用时 3.4s" in summary.error
    assert "尝试 2 次" in summary.error

    # E1: max-tokens with ok=True stays ok=True, puts calm notice in summary.notice, no turn_failed
    runtime.enqueue_prompt("req-e1", "continue", queued=False)
    adapter = runtime.begin_turn("req-e1")
    text, _rec2, ok_summary = _gateway_outcome(
        ctx,
        {
            "id": "req-e1",
            "ok": True,
            "turn_end_reason": "max-tokens",
            "response": "截断前输出",
            "operation_verification": {"status": "partial", "operation_count": 2},
        },
    )
    assert text == "截断前输出"
    assert ok_summary.ok is True and ok_summary.error == ""
    assert "长度限制" in ok_summary.notice and "部分变更操作已完成" in ok_summary.notice
    adapter.finalize(ok_summary)
    snap = runtime.store.snapshot()
    assert snap.status.phase == "idle"
    assert snap.status.completion["status"] == "completed"
    assert any(b.role == "system" and "长度限制" in b.text for b in snap.stable_blocks)
    assert not any(b.role == "error" for b in snap.stable_blocks)


def test_tui_gateway_failure_echoes_the_submitted_request_id_never_the_record_id(tmp_path: Path) -> None:
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    ctx = SimpleNamespace(
        job=SimpleNamespace(gateway_request_id="gwreq-submitted", show_prompt=False),
        cfg=SimpleNamespace(
            stop_event=threading.Event(),
            agent=SimpleNamespace(),
            paths=gateway_paths_from_root(tmp_path),
            args=SimpleNamespace(gateway_timeout=1),
            running_request_id_ref=[""],
            tui_runtime=TuiRuntime("w4b-gateway-path"),
            state_lock=threading.Lock(),
            last_token_estimate_ref=[0],
        ),
        turn_adapter=SimpleNamespace(
            configure_gateway_permission_sink=lambda _sink: None,
            clear_gateway_permission_sink=lambda: None,
            on_gateway_event=lambda _event: None,
        ),
    )
    # Real failed terminal payloads carry only the record "id"; B5 diagnostics echo the request id this client
    # submitted and verified, never the record-internal id.
    failed = {"id": "record-internal-id", "ok": False, "status": "failed", "error_code": "UNCLASSIFIED_FAILURE"}
    _text, _recorded, summary = _worker_gateway_path(ctx, observer=lambda _request: failed)
    assert summary.ok is False
    assert summary.error == gateway_client_error_message(None) + "（错误码 UNCLASSIFIED_FAILURE · 请求 gwreq-submitted）"
    assert "record-internal-id" not in summary.error


def test_tui_runtime_normal_progress_and_timeout_request_id_preserved() -> None:
    runtime = TuiRuntime("w4b-runtime")
    runtime.enqueue_prompt("req-norm", "hello", queued=False)
    turn = runtime.begin_turn("req-norm")
    assert turn.on_gateway_event(
        {
            "kind": "runtime_progress",
            "verbose_level": "normal",
            "text": "模型请求遇到临时波动，3.0 秒后自动重试（第 2/4 次）",
            "retry": {"http_status": 502, "attempt": 2, "total": 4, "wait_seconds": 3.0},
        }
    )
    blocks = [b for b in runtime.store.snapshot().stable_blocks if b.kind == "system_message"]
    assert blocks and blocks[-1].role == "system"
    assert "HTTP 502" in blocks[-1].text

    runtime.complete_turn(
        "req-norm",
        TuiTurnSummary(
            ok=False,
            outcome_unknown=True,
            error="gateway 请求等待超时: request_id=gw-timeout-99",
        ),
    )
    snap = runtime.store.snapshot()
    assert any(b.role == "system" and "gw-timeout-99" in b.text for b in snap.stable_blocks)


def test_tui_worker_empty_exception_and_local_worker_code_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = TuiRuntime("w4b-empty-exc")
    jobs: queue.Queue = queue.Queue()
    job = ChatJob(user="test", show_prompt=False, inject=[], prompt_files=[], request_id="req-empty-exc")
    jobs.put(job)
    cfg = SimpleNamespace(
        jobs=jobs,
        state_lock=threading.Lock(),
        pending_jobs_ref=[1],
        is_running_ref=[False],
        running_prompt_ref=[""],
        running_request_id_ref=[""],
        running_started_at_ref=[0.0],
        local_run_ref=[None],
        use_gateway=False,
        stop_event=threading.Event(),
        tui_runtime=runtime,
    )

    def boom(_cfg, _job, _adapter):
        cfg.stop_event.set()
        raise OSError(errno.EACCES, "")

    monkeypatch.setattr("agent_py_agent.cli.chat_parts.tui_worker._tui_prepare_gateway_job", lambda *_a: None)
    monkeypatch.setattr("agent_py_agent.cli.chat_parts.tui_worker._tui_process_job", boom)
    monkeypatch.setattr("agent_py_agent.cli.chat_parts.tui_worker._tui_cleanup_after_job", lambda *_a: None)
    _tui_worker_body(cfg)
    err_blocks = [b for b in runtime.store.snapshot().stable_blocks if b.role == "error"]
    assert err_blocks and "PermissionError" in err_blocks[-1].text and f"errno={errno.EACCES}" in err_blocks[-1].text

    # Local worker maps runtime_reason to readable Chinese & keeps max-tokens calm
    local_result = SimpleNamespace(
        prompt="p",
        response="",
        runtime_status="failed",
        runtime_reason="REPEATED_IDENTICAL_TOOL_FAILURE",
        tool_rounds=1,
    )
    control = SimpleNamespace(request_id="req-loc", check_admission=lambda: None)
    local_ctx = SimpleNamespace(
        job=SimpleNamespace(
            user="hi",
            input_media=[],
            prompt_files=[],
            save=False,
            request_id="req-loc",
            resume_context=False,
            show_prompt=False,
        ),
        cfg=SimpleNamespace(
            agent=SimpleNamespace(run=lambda *_a, **_k: local_result),
            local_run_ref=[control],
            state_lock=threading.Lock(),
            last_token_estimate_ref=[0],
            tui_runtime=runtime,
        ),
        turn_inject=[],
        turn_adapter=None,
    )
    _, _, failed_summary = _worker_local_path(local_ctx)
    assert failed_summary.ok is False
    assert "连续多次工具调用返回相同失败结果" in failed_summary.error

    local_result.runtime_status = "unfinished"
    local_result.runtime_reason = "MODEL_RESPONSE_TRUNCATED"
    local_result.turn_end_reason = "max-tokens"
    local_result.response = "部分回答"
    _, _, truncated_summary = _worker_local_path(local_ctx)
    assert truncated_summary.ok is True and truncated_summary.error == ""
    assert "长度限制" in truncated_summary.notice


def test_slash_commands_split_append_vs_wake_and_translate_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    wakes = SimpleNamespace(raise_signal=MagicMock(side_effect=OSError(errno.EIO, "wake io error")))
    guidance = SimpleNamespace(append_once=MagicMock(return_value=SimpleNamespace(guidance_id="guid-1")))
    store = SimpleNamespace(
        threads=SimpleNamespace(load_report=lambda _tid: (SimpleNamespace(status="active", channel_bindings=()), None)),
        guidance=guidance,
        wakes=wakes,
        session_pair_rate=SimpleNamespace(
            recent=lambda *_a, **_k: [],
            record=MagicMock(),
            count=lambda *_a: 0,
        ),
    )
    monkeypatch.setattr(
        "agent_py_agent.agent.conversation.session_pair_rate.pair_limit_reached",
        lambda *_a: False,
    )
    monkeypatch.setattr(
        "agent_py_agent.agent.conversation.session_pair_rate.record_pair_message",
        MagicMock(),
    )
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_provider="local", owner_kind="main", owner_id="main"),
        conversation_store=store,
    )
    ctx = SimpleNamespace(agent=agent, conversation_id="thread-a")
    msg = slash_commands._tell_message(ctx, "thread-b", "hello")
    assert "已耐久排队到 thread-b（guid-1）" in msg
    assert "唤醒目标会话时失败" in msg
    assert "请勿重复发送" in msg
    assert "消息没有投递" not in msg

    guidance.append_once.side_effect = OSError(errno.ENOSPC, "disk full")
    err_msg = slash_commands._tell_message(ctx, "thread-b", "hello")
    assert "写入目标会话消息箱失败" in err_msg and "消息没有投递" in err_msg

    lines: list[str] = []
    gw_ctx = SimpleNamespace(
        agent=SimpleNamespace(
            gateway_client_only=True,
            request_memory=lambda **_k: {"ok": False, "error_code": "GATEWAY_UNAVAILABLE"},
        ),
        conversation_id="s1",
        print_line=lines.append,
        memory_limit=5,
    )
    slash_commands._handle_memory_command("/memory", gw_ctx, False)
    assert "无法连接 Gateway 服务" in lines[-1] and "GATEWAY_UNAVAILABLE" in lines[-1]


def test_tui_crash_renderer_tool_preview_menus_and_navigation(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. tui._print_tui_failure readable crash message without raw str(error)
    printed: list[str] = []
    monkeypatch.setattr(tui, "_cprint", printed.append)
    app = SimpleNamespace(_my_agent_exit_diagnostic={"request_id": "req-crash-1"})
    tui._print_tui_failure(app, exit_code=2, error=ValueError("secret-crash-text"))
    crash_output = "\n".join(printed)
    assert "ValueError" in crash_output and "退出码 2" in crash_output
    assert "--plain" in crash_output and "req-crash-1" in crash_output
    assert "secret-crash-text" not in crash_output and "恢复：" not in crash_output

    # 2. tui_view_model + tui_block_renderer failed JSON extraction & localized Failed
    store = TuiStateStore()
    seq = TuiEventSequencer("w4b-tool", clock=lambda: 10.0)
    store.publish(
        seq.emit(
            "tool_failed",
            "failed",
            "tool:req:1:0",
            {
                "tool": "read_file",
                "ok": False,
                "output": json.dumps(
                    {
                        "error": "目标文件不存在",
                        "next_action": "请确认文件路径",
                        "effect_outcome": "not_started",
                    },
                    ensure_ascii=False,
                ),
            },
        )
    )
    block = store.snapshot().stable_blocks[0]
    assert "目标文件不存在" in block.detail
    assert "请确认文件路径" in block.detail
    assert "未产生副作用" in block.detail

    store.publish(seq.emit("tool_failed", "failed", "tool:req:1:1", {"tool": "run_command", "detail": ""}))
    empty_failed_block = store.snapshot().stable_blocks[1]
    assert _tool_status_text(empty_failed_block) == "执行失败（无详细输出）"

    # Compact label includes Chinese reason + error_code
    store.publish(
        seq.emit(
            "conversation_compaction_started",
            "started",
            "compact:req:1",
            {"generation": 1, "percent": 5, "stage": "preparing"},
        )
    )
    store.publish(
        seq.emit(
            "conversation_compaction_failed",
            "failed",
            "compact:req:1",
            {"generation": 1, "percent": 5, "stage": "failed", "error_code": "COMPACT_OSERROR"},
        )
    )
    compact_block = store.snapshot().stable_blocks[2]
    assert "恢复记录读取或校验失败" in _compact_terminal_label(compact_block)
    assert "COMPACT_OSERROR" in _compact_terminal_label(compact_block)

    # 3. Menus distinguish Gateway vs local and read vs write
    gw_model_err = _request_data_sync(
        SimpleNamespace(
            gateway_client_only=True,
            request_models=MagicMock(side_effect=TimeoutError("gw timeout")),
        ),
        "s1",
        "list",
        {},
    )
    assert "Gateway 读取模型列表失败" in gw_model_err["message"]
    assert "TimeoutError" in gw_model_err["message"]

    perm_read_err = request_permissions(
        SimpleNamespace(
            gateway_client_only=True,
            request_permissions=MagicMock(side_effect=OSError(errno.EPERM, "perm")),
        ),
        "s1",
        "get",
    )
    assert "Gateway 读取权限模式失败" in perm_read_err["message"] and "F4" in perm_read_err["message"]

    # 4. Background agent lifecycle formatter & navigation localization
    c_msg, n_msg = _format_bg_lifecycle_failure(
        "后台Agent 暂停",
        {"error": {"code": "CONFLICT", "message": "修订版本已过期"}, "effect_outcome": "not_started"},
    )
    assert "修订版本已过期" in c_msg and "尚未更改后台代理状态" in n_msg

    nav_runtime = TuiRuntime("nav-w4b")
    nav = TuiAgentNavigationState(nav_runtime)
    nav._publish_business_activity(
        "seat-1",
        nav_runtime,
        {
            "coverage": "partial",
            "tools": [
                {
                    "run_id": "r1",
                    "attempt_id": "a1",
                    "operation_id": "op1",
                    "tool_name": "write_file",
                    "status": "FAILED",
                    "executed": False,
                    "effect_outcome": "not_started",
                    "error": {"code": "TOOL_PERMISSION_DENIED", "message": "拒绝写入"},
                }
            ],
        },
    )
    rendered = "\n".join(
        "".join(text for _style, text in line)
        for line in render_tui_snapshot(nav_runtime.store.snapshot(), TuiRenderContext(width=120)).transcript_lines
    )
    assert "覆盖：部分" in rendered
    assert "未产生外部副作用" in rendered
    assert "coverage=unknown" not in rendered


def test_p1_1_non_rich_feishu_retry_notice_never_leaks_endpoints_or_raw_bodies(tmp_path: Path) -> None:
    """P1-1 真实生产者端到端：non-rich Feishu chunk 实时发布脱敏结构化重试进度，且绝不泄露 URL/IP/HTML。"""
    from email.message import Message

    from agent_py_agent.agent.agent_core.provider_transient_auto_resume import (
        _emit_retry_notice,
        _RetryNotice,
    )
    from agent_py_agent.agent.backends.gateway_helpers import (
        GatewayRequest,
        _runtime_http_error,
        _runtime_network_error,
    )
    from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter

    chunk_path = tmp_path / "feishu.chunks.jsonl"
    writer = BufferedChunkStreamWriter(chunk_path, rich_transcript=False, delivery_channel="feishu")
    writer.set_verbose_level("stream")

    req = GatewayRequest(
        api_base="https://llm-gw.corp-internal.example:8443/v1",
        api_key="sk-secret-key",
        path="/responses",
        payload={},
        headers={},
        timeout=30.0,
    )
    net_exc = _runtime_network_error(ConnectionResetError(errno.ECONNRESET, "reset by peer"), req)
    rate_exc = _runtime_http_error(
        urllib.error.HTTPError(
            "https://llm-gw.corp-internal.example:8443/v1/responses",
            429,
            "Too Many Requests",
            Message(),
            io.BytesIO(b"rate limit exceeded from upstream 198.51.100.42"),
        )
    )
    http_502_exc = _runtime_http_error(
        urllib.error.HTTPError(
            "http://llm-gw.corp-internal.example:8080/v1/responses",
            502,
            "Bad Gateway",
            Message(),
            io.BytesIO(
                b"<html><body>upstream 198.51.100.42:9000 (llm-pool-7.corp-internal.example) unreachable</body></html>"
            ),
        )
    )
    _emit_retry_notice(writer, _RetryNotice(attempt=1, total=3, delay=2.0, error=net_exc))
    _emit_retry_notice(writer, _RetryNotice(attempt=2, total=3, delay=4.0, error=rate_exc))
    _emit_retry_notice(writer, _RetryNotice(attempt=3, total=3, delay=8.0, error=http_502_exc))
    writer.close()

    raw_rows = chunk_path.read_text(encoding="utf-8").splitlines()
    events, cursor = _project_public_progress_rows(raw_rows, channel="feishu", next_cursor=len(raw_rows))
    assert cursor == len(raw_rows)
    retry_events = [ev for ev in events if ev.get("kind") == "runtime_progress"]
    assert len(retry_events) == 3

    rendered_lines = [_render_gateway_progress(ev) for ev in retry_events]
    assert all(line.strip() for line in rendered_lines)
    assert "自动重连" in rendered_lines[0] and "模型回合 1/3" in rendered_lines[0]
    assert "HTTP 429" in rendered_lines[1] and "模型回合 2/3" in rendered_lines[1]
    assert "HTTP 502" in rendered_lines[2] and "模型回合 3/3" in rendered_lines[2]

    combined = "\n".join(raw_rows) + "\n" + json.dumps(retry_events, ensure_ascii=False) + "\n" + "\n".join(rendered_lines)
    for forbidden in (
        "http://",
        "https://",
        "url=",
        "host=",
        "error=",
        "198.51.100.42",
        "corp-internal.example",
        "<html>",
        "<body>",
        "reset by peer",
        "sk-secret-key",
    ):
        assert forbidden not in combined

    # 即使构造带脏 text / reason 的结构化 retry/queue 事件，非私有通道也只从白名单字段重建安全中文文本
    dirty_structured = [
        json.dumps(
            {
                "kind": "runtime_progress",
                "verbose_level": "normal",
                "text": (
                    "error=https://llm-gw.corp-internal.example:8443/v1/responses "
                    "host=llm-pool-7.corp-internal.example 198.51.100.42:9000"
                ),
                "retry": {
                    "scope": "transport",
                    "attempt": 2,
                    "total": 3,
                    "wait_seconds": 3.0,
                    "http_status": 502,
                    "error_type": "ProviderTransientError",
                    "reason": "url=https://llm-gw.corp-internal.example:8443 198.51.100.42",
                },
            },
            ensure_ascii=False,
        )
    ]
    projected, _ = _project_public_progress_rows(dirty_structured, channel="feishu", next_cursor=1)
    assert len(projected) == 1
    rendered = _render_gateway_progress(projected[0])
    combined_dirty = json.dumps(projected, ensure_ascii=False) + "\n" + rendered
    for forbidden in (
        "http://",
        "https://",
        "url=",
        "host=",
        "error=",
        "198.51.100.42",
        "corp-internal.example",
        "<html>",
    ):
        assert forbidden not in combined_dirty
    assert "HTTP 502" in projected[0]["text"] and "连接 2/3" in projected[0]["text"]

    # 本地私有通道仍保持原有可见行为
    local_events, _ = _project_public_progress_rows(raw_rows, channel="chat", next_cursor=len(raw_rows))
    assert any(ev.get("kind") == "runtime_progress" for ev in local_events)


def test_p1_2_non_admin_feishu_receives_calm_max_tokens_notice() -> None:
    """P1-2 端到端：非管理员 Feishu 用户读取 _public_result 后仍可触发温和 max-tokens 长度提示。"""
    non_admin_access = _ResultAccessContext(
        request_id="req-feishu-max-tokens",
        user_id="ou_regular_feishu_user",
        permission=SimpleNamespace(can_access_all_users=False),
    )
    server = SimpleNamespace(agent=None)
    public_body = _archived_result_body(
        server,
        non_admin_access,
        {
            "id": "req-feishu-max-tokens",
            "ok": True,
            "status": "done",
            "turn_end_reason": "max-tokens",
            "response": "截断前已完成部分总结。",
            "error_code": "",
        },
    )
    assert public_body["turn_end_reason"] == "max-tokens"
    notices = _calm_im_turn_notices(public_body)
    assert any("长度限制" in item for item in notices)

    manager = ChannelManager(gateway_port=8420)
    manager._reply_poll_client.credentials = SimpleNamespace(headers=lambda: {})
    pending = PendingGatewayReply(
        "req-feishu-max-tokens",
        "feishu",
        "ou_regular_feishu_user",
        "om_1",
        conversation_id="oc_1",
    )
    with patch(
        "agent_py_agent.agent.adapter.manager.open_authenticated_request",
        return_value=_ok_http_response(public_body),
    ):
        delivered = manager._poll_gateway_once(pending, interval=0.0)
    assert delivered is not None
    assert "截断前已完成部分总结。" in delivered
    assert "提示：本次模型响应达到长度限制，回复可能不完整。" in delivered
    assert not delivered.startswith("错误")

    # 即使仅保留 runtime_status/runtime_reason 或出现非法 turn_end_reason，公开结果也保持安全闭合枚举
    inferred_public = _public_result(
        {
            "id": "req-inferred",
            "ok": True,
            "status": "done",
            "runtime_status": "unfinished",
            "runtime_reason": "MODEL_RESPONSE_TRUNCATED",
            "response": "部分回复",
        }
    )
    assert inferred_public["turn_end_reason"] == "max-tokens"
    assert any("长度限制" in item for item in _calm_im_turn_notices(inferred_public))

    unsafe_public = _public_result(
        {
            "id": "req-unsafe-enum",
            "ok": True,
            "status": "done",
            "turn_end_reason": "raw exception trace",
            "response": "ok",
        }
    )
    assert "turn_end_reason" not in unsafe_public
