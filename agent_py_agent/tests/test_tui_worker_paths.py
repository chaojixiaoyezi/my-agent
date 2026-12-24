from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from hashlib import sha256
from types import SimpleNamespace

import pytest

from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_worker import (
    _build_turn_inject,
    _tui_prepare_gateway_job,
    _tui_update_running_state,
    _worker_history_context,
)
from agent_py_agent.cli.chat_parts.tui_worker_paths import _gateway_outcome


def test_gateway_tui_worker_import_does_not_load_full_runtime() -> None:
    script = (
        "import sys; import agent_py_agent.cli.chat_parts.tui_worker; "
        "forbidden = {"
        "'agent_py_agent.agent.core', "
        "'agent_py_agent.cli.common', "
        "'agent_py_agent.agent.gateway_parts.request_worker'"
        "}; loaded = forbidden.intersection(sys.modules); "
        "assert not loaded, sorted(loaded)"
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_gateway_running_state_never_exposes_local_job_id_as_exact_turn() -> None:
    cfg = SimpleNamespace(
        state_lock=threading.Lock(),
        pending_jobs_ref=[1],
        is_running_ref=[False],
        running_prompt_ref=[""],
        running_request_id_ref=["old"],
        running_started_at_ref=[0.0],
        use_gateway=True,
    )

    _tui_update_running_state(
        cfg,
        SimpleNamespace(user="first", request_id="chat-local", gateway_request_id=""),
    )

    assert cfg.running_request_id_ref == [""]
    assert cfg.is_running_ref == [True]
    assert cfg.pending_jobs_ref == [0]

    cfg.pending_jobs_ref[0] = 1
    _tui_update_running_state(
        cfg,
        SimpleNamespace(
            user="queued",
            request_id="gwreq-existing",
            gateway_request_id="gwreq-existing",
        ),
    )
    assert cfg.running_request_id_ref == ["gwreq-existing"]


def test_gateway_job_is_durably_submitted_before_running_snapshot(monkeypatch) -> None:
    calls: list[tuple[str, list[str]]] = []
    cfg = SimpleNamespace(
        use_gateway=True,
        build_history_context=lambda: "must not be injected by thin client",
    )
    job = SimpleNamespace(input_media=(),
        request_id="chat-local",
        gateway_request_id="",
        inject=["runtime rule"],
        inject_complete=False,
    )

    def submit(_cfg, submitted_job, turn_inject):
        calls.append((submitted_job.request_id, list(turn_inject)))
        submitted_job.gateway_request_id = "gwreq-canonical"

    monkeypatch.setattr(
        "agent_py_agent.cli.chat_parts.tui_worker_paths._submit_new_gateway_job",
        submit,
    )

    _tui_prepare_gateway_job(cfg, job)

    assert job.gateway_request_id == "gwreq-canonical"
    assert calls[0][0] == "chat-local"
    assert calls[0][1][0] == "runtime rule"


@pytest.mark.parametrize("late_status", [
    202, 503, "truncated", "quit", "pending", "denied", "consumed", "gone", "lane-busy",
    "terminal-hot", "terminal-sealed", "terminal-result-denied", "terminal-result-mismatch",
    "terminal-projection", "terminal-bound",
])
def test_thin_tui_initial_gateway_job_carries_client_workspace(tmp_path, monkeypatch, late_status) -> None:
    """正式HTTP提交前显示登记已完成；原项目cwd/roots沿宿主准备后持久化。"""
    from dataclasses import replace

    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import http_handlers
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPHandler,
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import archive_request, claim_request
    from agent_py_agent.agent.gateway_parts.request_http_client import (
        GatewayAskSubmissionUnconfirmed,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.cli.chat_parts.plain_state import ChatJob
    from agent_py_agent.cli.chat_parts.tui_worker_paths import (
        _submit_new_gateway_job,
        _worker_gateway_path,
    )

    project = tmp_path / "project"
    project.mkdir()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    host = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path/"home"), model_backend="echo"), project)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=host))
    server.start()
    client = SimpleNamespace(
        config=replace(
            host.config,
            gateway_port=server.server.server_address[1],
            **({"gateway_submission_timeout_cap_seconds": 0.35} if late_status == "gone" else {}),
        ),
        home_paths=host.home_paths,
        gateway_client_only=True,
        root=project,
        workspace_roots=[project],
    )
    cfg = SimpleNamespace(
        agent=client,
        paths=paths,
        current_session_id="session-project",
        stop_event=threading.Event(),
        tui_runtime=TuiRuntime("session-project"),
    )
    prepare_request = http_handlers._prepare_http_gateway_input
    send_json = GatewayHTTPHandler._send_json
    replies = []
    terminal_case = isinstance(late_status, str) and late_status.startswith("terminal-")
    terminal_text = "原请求的最终回复"
    result_reads = []
    request_headers = []
    workspace = {
        "cwd": str(project.resolve()),
        "roots": [str(project.resolve())],
    }

    def reply(handler, status, body):
        if terminal_case:
            token = handler.headers.get("X-Gateway-Token")
            request_headers.append((
                handler.headers.get("X-User-Id"), handler.headers.get("X-Channel"),
                sha256(token.encode()).digest() if token else None,
            ))
        if handler.command == "GET" and handler.path.startswith("/result/"):
            result_reads.append((handler.path, status))
            if late_status == "terminal-result-denied":
                return send_json(handler, 403, {"request_id": body["id"]})
            if late_status == "terminal-result-mismatch":
                return send_json(handler, 200, {**body, "id": f"{body['id']}-other"})
            return send_json(handler, status, body)
        replies.append((handler.command, handler.path, status))
        if handler.command == "POST" and handler.path == "/ask" and status == 202:
            if terminal_case:
                from agent_py_agent.agent.gateway_parts.input_delivery_service import (
                    reconcile_gateway_input_request,
                )
                from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
                from agent_py_agent.agent.gateway_parts.recovery import (
                    mark_gateway_terminal_projection_complete,
                )
                from agent_py_agent.agent.user_space import kept_files
                from agent_py_agent.tests._kept_view import kept_exists, kept_text

                request_id = body["request_id"]
                request_path = paths.inbox / f"{request_id}.json"
                assert json.loads(kept_text(request_path))["workspace"] == workspace
                paths.processing.mkdir(parents=True, exist_ok=True)
                assert claim_request(paths, request_path) is not None
                terminal_response = {
                    "id": request_id, "ok": True, "status": "done",
                    "ended_at": time.time(), "response": terminal_text,
                }
                archive = archive_request(
                    paths, paths.processing / request_path.name, paths.done, request_id,
                    terminal_response=terminal_response,
                )
                assert archive.disposition.value == "committed"
                assert reconcile_gateway_input_request(
                    paths, request_id=request_id, conversation_store=None, target_terminal=True,
                ) == "terminal_unknown"
                if late_status in {"terminal-projection", "terminal-sealed"}:
                    write_json_file_atomic(paths.responses / request_path.name, terminal_response)
                    mark_gateway_terminal_projection_complete(paths, request_id, terminal_response)
                if late_status == "terminal-sealed":
                    from agent_py_agent.agent.gateway_parts import owner_retention
                    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
                    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import (
                        standalone_lifecycle_guard,
                    )
                    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import (
                        _old_birth,
                        _write_stop_fact,
                    )

                    _, identity = _old_birth(True)
                    _write_stop_fact(paths, identity=identity)
                    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
                        assert drained
                        sealed = owner_retention.seal_gateway_receipts_slice(
                            paths, before=time.time() + 1, max_entries=8, max_ms=1000,
                        )
                    assert sealed["errors"] == [] and sealed["sealed_requests"] == 1, sealed
                    assert not kept_exists(archive.terminal_path)
                if late_status == "terminal-projection":
                    assert kept_exists(paths.responses / request_path.name)
                    if kept_files.active_ref(archive.terminal_path) is not None:
                        kept_files.remove(archive.terminal_path)
                    else:
                        archive.terminal_path.unlink()
            if late_status == "truncated" or terminal_case:
                handler.close_connection = True
                handler.send_response(202)
                handler.send_header("Content-Length", "128")
                handler.end_headers()
                handler.wfile.write(b'{"request_id":')
                return None
            if late_status == "quit":
                cfg.stop_event.set()
            if late_status != 202:
                return send_json(handler, 503, {"error_code": "GATEWAY_LOCK_BUSY"})
        if handler.command == "GET" and status == 200:
            if terminal_case:
                assert body["input_state"] == "terminal_unknown"
                if late_status == "terminal-bound":
                    return send_json(handler, 200, {**body, "target_turn_id": "other-turn"})
            if late_status == "gone":
                return send_json(handler, 404, {"request_id": body["request_id"]})
            if late_status == "lane-busy" and len(replies) <= 6:
                return send_json(handler, 503, {"error_code": "INPUT_STATUS_UNAVAILABLE"})
            if late_status == "denied":
                return send_json(handler, 403, {"request_id": body["request_id"]})
            if late_status in {"pending", "consumed"}:
                return send_json(handler, 200, dict(body, input_state=late_status, disposition="active_turn_input"))
        return send_json(handler, status, body)

    monkeypatch.setattr(GatewayHTTPHandler, "_send_json", reply)

    def inspect_before_admission(target, scope, payload):
        assert payload["id"] in cfg.tui_runtime._owned_gateway_requests
        assert job.gateway_request_id == ""
        assert "on_request_allocated" not in payload
        return prepare_request(target, scope, payload)

    monkeypatch.setattr(http_handlers, "_prepare_http_gateway_input", inspect_before_admission)
    job = ChatJob(input_media=(),
        user="创建项目",
        request_id="chat-workspace",
        inject=[],
        prompt_files=[],
        save=True,
        show_prompt=False,
        resume_context=None,
        tool_approval=True,
        rich_transcript=True,
        tui_streaming=True,
        gateway_request_id="",
    )

    try:
        error_type = {
            "quit": InterruptedError,
            "denied": PermissionError,
            "consumed": GatewayAskSubmissionUnconfirmed,
            "gone": GatewayAskSubmissionUnconfirmed,
            "terminal-result-denied": PermissionError,
            "terminal-result-mismatch": ValueError,
            "terminal-projection": GatewayAskSubmissionUnconfirmed,
            "terminal-bound": GatewayAskSubmissionUnconfirmed,
        }.get(late_status)
        if error_type is None:
            request_id, _chunk_path, _terminal_path = _submit_new_gateway_job(cfg, job, [])
        else:
            with pytest.raises(error_type):
                _submit_new_gateway_job(cfg, job, [])
            request_id, = cfg.tui_runtime._owned_gateway_requests
    finally:
        server.stop()

    assert job.gateway_request_id == (request_id if error_type is None else "")
    assert replies[0] == ("POST", "/ask", 202)
    status_reads = replies[1:]
    assert status_reads == [("GET", f"/input-status/{request_id}", 200)] * len(status_reads)
    if terminal_case:
        assert len(status_reads) == 1
        if late_status == "terminal-bound":
            assert result_reads == []
        else:
            assert result_reads == [(f"/result/{request_id}", 404 if late_status == "terminal-projection" else 200)]
        assert len(request_headers) == 2 + len(result_reads)
        assert all(headers == request_headers[0] for headers in request_headers)
        assert all(request_headers[0])
        from agent_py_agent.tests._kept_view import kept_exists

        assert not kept_exists(paths.inbox / f"{request_id}.json")
        assert not kept_exists(paths.processing / f"{request_id}.json")
    elif late_status == "gone":
        assert 1 <= len(status_reads) <= 2
    else:
        assert len(status_reads) == (6 if late_status == "lane-busy" else int(late_status not in {202, "quit"}))
    if not terminal_case:
        from agent_py_agent.tests._kept_view import kept_glob, kept_text

        payload = json.loads(kept_text(paths.inbox / f"{request_id}.json"))
        assert payload["workspace"] == workspace
        assert [path.stem for path in kept_glob(paths.inbox, "*.json")] == [request_id]
        assert payload["client_capabilities"] == {
            "tool_approval": True, "rich_transcript": True, "tui_streaming": True,
            "chunk_replay_protocol": "sealed_v1",
        }
    if late_status == 503:
        paths.processing.mkdir(parents=True, exist_ok=True)
        assert claim_request(paths, paths.inbox / f"{request_id}.json") is not None
        archive = archive_request(
            paths, paths.processing / f"{request_id}.json", paths.done, request_id,
            terminal_response={"id": request_id, "ok": True, "response": "原请求的最终回复"},
        )
        assert archive.disposition.value == "committed"
    if late_status == 503 or terminal_case and error_type is None:
        ctx, _runtime = _context()
        ctx.cfg.agent = client
        ctx.cfg.args = SimpleNamespace(gateway_timeout=1)
        ctx.cfg.paths = paths
        ctx.cfg.running_request_id_ref = [""]
        ctx.job = job
        ctx.turn_adapter = SimpleNamespace(
            configure_gateway_permission_sink=lambda _sink: None,
            clear_gateway_permission_sink=lambda: None,
            on_gateway_event=lambda _event: None,
        )
        reply, _recorded, summary = _worker_gateway_path(ctx)
        assert summary.ok and reply == terminal_text
        assert ctx.cfg.running_request_id_ref == [request_id]


@pytest.mark.parametrize("network_transport", [False, True])
def test_terminal_result_probe_respects_transport_timeout_floor(monkeypatch, network_transport):
    from agent_py_agent.agent.gateway_parts import request_http_client
    from agent_py_agent.cli.chat_parts import gateway_client

    agent = SimpleNamespace()
    request_id = "original-request"
    clock = SimpleNamespace(now=10.0)
    calls = []

    def input_status(timeout):
        calls.append(("input", timeout))
        clock.now += 0.04
        return 200, {"request_id": request_id, "input_state": "terminal_unknown", "target_turn_id": ""}

    def read_input(_agent, _identity, _request_id, *, timeout):
        assert _request_id == request_id
        return input_status(timeout)

    def read_result(_agent, _identity, _request_id, *, timeout):
        assert _request_id == request_id
        calls.append(("result", timeout))
        return 200, {"id": request_id}

    def network_get(method, path, *, total_deadline_seconds):
        assert (method, path) == ("GET", f"/input-status/{request_id}")
        return input_status(total_deadline_seconds)

    network = SimpleNamespace(request_json=network_get) if network_transport else None
    monkeypatch.setattr(gateway_client, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(gateway_client, "network_gateway_observer", lambda _agent: network)
    monkeypatch.setattr(request_http_client, "gateway_submission_timeout", lambda _agent: 0.1)
    monkeypatch.setattr(request_http_client, "get_local_gateway_input_status", read_input)
    monkeypatch.setattr(request_http_client, "get_local_gateway_result", read_result)

    if network_transport:
        with pytest.raises(request_http_client.GatewayAskSubmissionUnconfirmed):
            gateway_client.probe_gateway_input_status(agent, request_id, stop_event=threading.Event())
        assert calls == [("input", pytest.approx(0.1))]
    else:
        gateway_client.probe_gateway_input_status(agent, request_id, stop_event=threading.Event())
        assert calls == [("input", pytest.approx(0.1)), ("result", pytest.approx(0.06))]


def test_display_registration_failure_does_not_submit_a_request(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")

    def fail(_request_id):
        raise RuntimeError("display registration failed")

    with pytest.raises(RuntimeError, match="display registration failed"):
        submit_gateway_ask(paths, params=GatewayAskParams(prompt="普通消息"), on_request_allocated=fail)
    assert list(paths.inbox.glob("*.json")) == []


def test_attached_gateway_job_registers_display_without_resubmitting():
    runtime = TuiRuntime("session")
    cfg = SimpleNamespace(use_gateway=True, tui_runtime=runtime)
    _tui_prepare_gateway_job(cfg, SimpleNamespace(gateway_request_id="gwreq-existing"))
    assert runtime._owned_gateway_requests == {"gwreq-existing"}


@pytest.mark.parametrize("submitted", [True, False])
@pytest.mark.parametrize("terminal_ready", [True, False])
def test_durable_gateway_job_keeps_receipt_across_gateway_restart(tmp_path, monkeypatch, submitted, terminal_ready):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli.chat_parts import gateway_client, tui_worker_paths

    ctx, _runtime = _context()
    ctx.cfg.paths = gateway_paths_from_root(tmp_path / "gateway")
    ctx.cfg.running_request_id_ref = [""]
    ctx.cfg.args = SimpleNamespace(gateway_timeout=1)
    ctx.cfg.agent = None
    monkeypatch.delenv("MY_AGENT_TUI_NETWORK", raising=False)
    monkeypatch.delenv("MY_AGENT_GATEWAY_URL", raising=False)
    ctx.job.gateway_request_id = "gwreq-existing" if submitted else ""
    ctx.turn_inject = []
    cleared = []
    ctx.turn_adapter = SimpleNamespace(
        configure_gateway_permission_sink=lambda _sink: None,
        clear_gateway_permission_sink=lambda: cleared.append(True), on_gateway_event=lambda _event: None,
    )
    polls = []

    def poll(request):
        polls.append(request.terminal_path)
        return {"ok": True, "response": "原请求的最终回复"} if terminal_ready else None

    monkeypatch.setattr(gateway_client, "check_gateway_alive", lambda _paths: False)
    monkeypatch.setattr(gateway_client, "poll_gateway_chunks", poll)
    monkeypatch.setattr(tui_worker_paths, "_submit_new_gateway_job", lambda *_args: pytest.fail("不能重复入队"))
    if not submitted:
        with pytest.raises(RuntimeError, match="gateway 已停止"):
            tui_worker_paths._worker_gateway_path(ctx)
        assert not polls
    elif not terminal_ready:
        monkeypatch.setattr(tui_worker_paths, "_CONFIRM_REPLY_SECONDS", 0)
        text, _, summary = tui_worker_paths._worker_gateway_path(ctx)
        assert not text and summary.outcome_unknown and not summary.error
    else:
        text, _recorded, summary = tui_worker_paths._worker_gateway_path(ctx)
        assert text == "原请求的最终回复" and summary.ok
    if submitted:
        assert polls == [ctx.cfg.paths.terminal / "gwreq-existing.json"]
        assert ctx.cfg.running_request_id_ref == ["gwreq-existing"]
        assert cleared == [True]


def test_complete_queued_inject_does_not_append_chat_style_twice() -> None:
    from agent_py_agent.cli.chat_parts.chat_style import CHAT_RESPONSE_STYLE_INJECT

    completed = ["runtime rule", CHAT_RESPONSE_STYLE_INJECT]

    assert _build_turn_inject(
        completed,
        "",
        inject_complete=True,
    ) == completed


def _context(*, show_prompt: bool = False):
    runtime = TuiRuntime("session-worker-path")
    cfg = SimpleNamespace(
        state_lock=threading.Lock(),
        last_token_estimate_ref=[0],
        tui_runtime=runtime,
        stop_event=threading.Event(),
    )
    return SimpleNamespace(cfg=cfg, job=SimpleNamespace(show_prompt=show_prompt)), runtime


def test_gateway_outcome_returns_one_structured_final_without_printing() -> None:
    ctx, runtime = _context()
    response = {
        "ok": True,
        "response": "streamed final",
        "current_context_token_estimate": 42,
        "tool_rounds": 2,
    }

    text, recorded, summary = _gateway_outcome(ctx, response)

    assert text == "streamed final"
    assert recorded is False
    assert summary.response_text == "streamed final"
    assert summary.context_tokens == 42
    assert summary.tool_rounds == 2
    assert ctx.cfg.last_token_estimate_ref == [42]
    assert runtime.store.snapshot().stable_blocks == ()


def test_gateway_outcome_user_stop_is_typed_and_silent() -> None:
    ctx, _runtime = _context()
    response = {
        "ok": True,
        "status": "interrupted",
        "error_code": "INTERRUPTED",
        "response": "当前任务已停止。",
    }

    text, recorded, summary = _gateway_outcome(ctx, response)

    assert text == ""
    assert recorded is False
    assert summary.interrupted is True
    assert summary.response_text == ""


@pytest.mark.parametrize("fields", [
    {"turn_end_reason": "max-tokens"},
    {"runtime_status": "unfinished", "runtime_reason": "MODEL_RESPONSE_TRUNCATED"},
])
def test_gateway_truncated_reply_is_preserved_with_visible_failure(fields):
    ctx, runtime = _context()
    text, recorded, summary = _gateway_outcome(ctx, {"ok": True, "response": "接下来准备", **fields})
    assert text == "接下来准备" and recorded is False
    assert summary.ok is True and summary.error == "" and "长度限制" in summary.notice
    adapter = runtime.begin_turn("truncated")
    adapter.finalize(summary)
    snapshot = runtime.store.snapshot()
    assert snapshot.status.phase == "idle"
    assert snapshot.status.completion["status"] == "completed"
    assert any(block.text == text for block in snapshot.stable_blocks)
    assert any(block.role == "system" and "长度限制" in block.text for block in snapshot.stable_blocks)
    assert not any(block.role == "error" for block in snapshot.stable_blocks)
    assert not snapshot.has_active_work


def test_length_notice_does_not_parse_response_or_override_explicit_completion():
    from agent_py_agent.cli.chat_parts.tui_worker_paths import _model_length_error

    assert _model_length_error({"response": "MODEL_RESPONSE_TRUNCATED", "runtime_status": "ok"}) == ""
    assert _model_length_error({"turn_end_reason": "completed", "runtime_reason": "MODEL_RESPONSE_TRUNCATED"}) == ""
    assert "长度限制" in _model_length_error(SimpleNamespace(runtime_status="unfinished", runtime_reason="MODEL_RESPONSE_TRUNCATED"))


def test_empty_truncated_reply_ends_working_without_fake_assistant_body():
    from agent_py_agent.agent.gateway_parts.request_errors import (
        gateway_model_response_error_projection,
    )

    ctx, runtime = _context()
    adapter = runtime.begin_turn("empty-truncated")
    response = gateway_model_response_error_projection(SimpleNamespace(
        response="", runtime_status="unfinished", runtime_reason="MODEL_RESPONSE_TRUNCATED",
    ))
    text, recorded, summary = _gateway_outcome(ctx, response)
    assert text == "" and not recorded and not summary.ok
    assert summary.error == "回复太长没能写完，已有工具操作和历史保留；想接着做就回复“继续”，想换模型就直接说想用哪个。"
    adapter.finalize(summary)
    snapshot = runtime.store.snapshot()
    assert not snapshot.has_active_work
    assert not any(block.role == "assistant" for block in snapshot.stable_blocks)
    assert any("已有工具操作和历史保留" in block.text for block in snapshot.stable_blocks)


def test_provider_tool_argument_error_preserves_public_body_and_stops_working():
    from agent_py_agent.agent.gateway_parts.request_errors import (
        gateway_model_response_error_projection,
    )

    ctx, runtime = _context()
    adapter = runtime.begin_turn("tool-argument-error")
    adapter.write_model("已读取本地记录。")
    response = dict(response="已读取本地记录。", runtime_status="error",
                    runtime_reason="MODEL_TOOL_ARGUMENTS_INVALID", runtime_source="model_provider",
                    turn_end_reason="error")
    response.update(gateway_model_response_error_projection(response))
    text, recorded, summary = _gateway_outcome(ctx, response)
    assert text == "已读取本地记录。" and not recorded and not summary.ok
    assert "参数不完整或格式无效" in summary.error
    adapter.finalize(summary)
    snapshot = runtime.store.snapshot()
    assert not snapshot.has_active_work
    assert sum(block.role == "assistant" and block.text == text for block in snapshot.stable_blocks) == 1
    assert any("本次调用未执行" in block.text for block in snapshot.stable_blocks)


def test_gateway_outcome_without_typed_code_uses_safe_generic_error() -> None:
    ctx, _runtime = _context()

    text, recorded, summary = _gateway_outcome(
        ctx,
        {"ok": False, "error": "provider unavailable"},
    )

    assert (text, recorded) == ("", False)
    assert summary.ok is False
    assert summary.error == "任务处理失败，已有操作可能已生效；可以告诉我需要核对什么，请不要重复提交。"


def test_gateway_outcome_prefers_channel_neutral_user_error() -> None:
    ctx, _runtime = _context()

    _text, _recorded, summary = _gateway_outcome(
        ctx,
        {
            "ok": False,
            "error_code": "PROVIDER_REQUEST_REJECTED",
            "error": "ProviderRequestRejectedError: internal detail",
            "user_error": "模型服务拒绝了当前配置。",
        },
    )

    assert summary.error == "模型服务拒绝了当前配置。"
    assert "internal detail" not in summary.error


def test_gateway_outcome_show_prompt_routes_through_runtime_console() -> None:
    ctx, runtime = _context(show_prompt=True)

    _gateway_outcome(
        ctx,
        {"ok": True, "prompt": "final prompt", "response": "answer"},
    )

    blocks = runtime.store.snapshot().stable_blocks
    assert len(blocks) == 1
    assert "final prompt" in blocks[0].text


def test_gateway_worker_does_not_duplicate_client_history_context() -> None:
    calls: list[str] = []
    gateway_cfg = SimpleNamespace(
        use_gateway=True,
        build_history_context=lambda: calls.append("gateway") or "旧历史",
    )
    direct_cfg = SimpleNamespace(
        use_gateway=False,
        build_history_context=lambda: calls.append("direct") or "旧历史",
    )

    assert _worker_history_context(gateway_cfg) == ""
    assert _worker_history_context(direct_cfg) == "旧历史"
    assert calls == ["direct"]


@pytest.mark.parametrize("code,detail", [
    ("COMPACT_RECOVERY_EXHAUSTED", "会话无法再缩短"),
    ("COMPACT_SOURCE_EMPTY", "会话无法再缩短"),
    ("COMPACT_CANDIDATE_TOO_LARGE", "压缩未完成"),
])
def test_compact_failure_public_response_reaches_tui_with_safe_action(code, detail):
    from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
    from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message

    ctx, runtime = _context()
    public = _public_result({"ok": False, "status": "failed", "error_code": code,
                             "error": "private internal trace", "user_error": gateway_client_error_message(code)})
    text, recorded, summary = _gateway_outcome(ctx, public)
    # Plain words for every user: the turn stopped, records are kept, earlier steps may already have taken effect,
    # so do not resend. No model switching, diagnostics or commands.
    assert public["error_code"] == code and detail in summary.error
    assert "之前的操作可能已生效" in summary.error and "请不要重复提交" in summary.error
    assert not any(word in summary.error for word in ("切换", "/model", "诊断", "模型容量"))
    assert "private" not in summary.error and "会话记录当前不可用" not in summary.error
    assert not summary.ok and not text and not recorded
    adapter = runtime.begin_turn("compact-failed")
    adapter.finalize(summary)
    assert any(detail in block.text for block in runtime.store.snapshot().stable_blocks)
