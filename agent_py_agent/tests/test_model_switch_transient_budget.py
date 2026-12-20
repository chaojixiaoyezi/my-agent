"""验证 /model 控制操作在连续瞬时 IO 预算过期与投影读期限到期时继续按既有退避完成切换。"""

from __future__ import annotations

import json
import threading
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import store_threads
from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts.owner_conversation_store import (
    owner_conversation_store,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.settings import model_profiles
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli.chat_parts import (
    control_runtime,
    plain,
    tui_actions,
    tui_control_delivery,
)
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.tests.test_model_profiles import Host, add

_TRANSIENT_FAILURE_COUNT = 120


class _InProcessControlHandler:
    def __init__(self, method: str, path: str, body: dict | None, headers: dict[str, str]):
        self.command = method
        self.path = path
        self._body = body
        self.headers = headers
        self.client_address = ("127.0.0.1", 18420)
        self._auth_middleware = None
        self.close_connection = False
        self.status = 0
        self.response_body: dict = {}
        self.wfile = BytesIO()

    def _read_json(self):
        return self._body

    def _send_json(self, status: int, payload: dict) -> None:
        self.status = status
        self.response_body = payload

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, _key: str, _value: str) -> None:
        pass

    def end_headers(self) -> None:
        pass


def _build_gateway_and_client(tmp_path):
    host = Host(tmp_path)
    base_home = home_paths(tmp_path)
    owner = OwnerIdentity.local_main()
    host.home_paths = home_paths_with_owner(
        base_home,
        resolve_owner_home(base_home.root, owner),
    )
    host.conversation_store = owner_conversation_store(
        host,
        host.home_paths,
        initialize=True,
    )
    profile_id, _ = add(
        host,
        model_name="qwen3.6-35b-a3b",
        model_context_window_tokens=210000,
    )
    paths = gateway_paths_from_root(host.home_paths.root)
    server = SimpleNamespace(agent=host, paths=paths, plugin_event_hub=None)

    def post_json(path: str, payload: dict, *, timeout: float):
        assert path == "/control" and timeout > 0
        handler = _InProcessControlHandler(
            "POST",
            path,
            payload,
            {
                "Content-Type": "application/json",
                "X-User-Id": "local-agent",
                "X-Channel": "chat",
            },
        )
        with gateway_io.gateway_request_deadline_scope(10.0, http=True):
            http_handlers.handle_control(handler, server)
        if not handler.response_body and handler.wfile.getvalue():
            handler.response_body = json.loads(handler.wfile.getvalue().decode("utf-8"))
        return handler.status, handler.response_body

    def get_json(path: str, *, timeout: float, conversation_id: str):
        assert path.startswith("/control-status/") and timeout > 0
        handler = _InProcessControlHandler(
            "GET",
            path,
            None,
            {
                "X-User-Id": "local-agent",
                "X-Channel": "chat",
                "X-Conversation-Id": conversation_id,
            },
        )
        with gateway_io.gateway_request_deadline_scope(10.0, http=True):
            http_handlers.handle_control_status(handler, server)
        if not handler.response_body and handler.wfile.getvalue():
            handler.response_body = json.loads(handler.wfile.getvalue().decode("utf-8"))
        return handler.status, handler.response_body

    client_agent = SimpleNamespace(
        config=SimpleNamespace(gateway_port=18420),
        home_paths=host.home_paths,
        post_gateway_json=post_json,
        get_gateway_json=get_json,
    )
    return host, paths, client_agent, profile_id


def _install_fake_clock(monkeypatch):
    now = [1_000_000.0]
    waits: list[float] = []

    def sleep(delay: float) -> None:
        waits.append(delay)
        now[0] += delay

    fake_time = SimpleNamespace(
        time=lambda: now[0],
        monotonic=lambda: now[0],
        sleep=sleep,
    )
    monkeypatch.setattr(control_runtime, "time", fake_time)
    monkeypatch.setattr(tui_control_delivery, "time", fake_time)
    return now, waits


def _inject_transient_failures(monkeypatch, site: str, count: int, factory):
    remaining = [count]
    if site == "model_catalog":
        original = model_profiles.read_model_profiles

        def patched_read_profiles(path):
            if remaining[0] > 0:
                remaining[0] -= 1
                raise factory()
            return original(path)

        monkeypatch.setattr(model_profiles, "read_model_profiles", patched_read_profiles)
    elif site == "thread_store":
        original = store_threads.read_json_object_report

        def patched_read_object(path, *, context):
            if remaining[0] > 0:
                remaining[0] -= 1
                raise factory()
            return original(path, context=context)

        monkeypatch.setattr(store_threads, "read_json_object_report", patched_read_object)
    elif site == "control_receipt":
        original = gateway_io.write_private_json_file_atomic_no_newline_unlocked

        def patched_write_unlocked(path, payload, **kwargs):
            if "control_operations" in path.parts and remaining[0] > 0:
                remaining[0] -= 1
                raise factory()
            return original(path, payload, **kwargs)

        monkeypatch.setattr(
            gateway_io,
            "write_private_json_file_atomic_no_newline_unlocked",
            patched_write_unlocked,
        )
    else:
        raise AssertionError(f"unexpected site: {site}")
    return remaining


@pytest.mark.parametrize("site", ["model_catalog", "thread_store", "control_receipt"])
def test_plain_gateway_model_switch_survives_transient_io_budget_expiry(tmp_path, monkeypatch, capsys, site):
    host, _paths, client_agent, profile_id = _build_gateway_and_client(tmp_path)
    _now, waits = _install_fake_clock(monkeypatch)
    remaining = _inject_transient_failures(
        monkeypatch,
        site,
        _TRANSIENT_FAILURE_COUNT,
        lambda: BlockingIOError("local IO resource budget expired"),
    )

    cfg = SimpleNamespace(
        agent=client_agent,
        user="/model 1",
        args=SimpleNamespace(memory_limit=10),
        runtime_inject=[],
        prompt_files=[],
        use_gateway=True,
        state_lock=nullcontext(),
        is_running_ref=[False],
        pending_jobs_ref=[0],
        running_prompt_ref=[""],
        running_started_at_ref=[0.0],
        current_session_id="plain-window-01",
        running_request_id_ref=[""],
        local_run_ref=[None],
    )
    assert plain._handle_shared_slash_command(cfg) is True

    lines = capsys.readouterr().out.strip().splitlines()
    full_output = "\n".join(lines)
    assert "已停止自动重试" not in full_output, full_output
    assert "本次操作未生效" not in full_output, full_output
    assert remaining[0] == 0, full_output
    assert sum(waits) > control_runtime.CONTROL_RETRY_WINDOW_SECONDS
    assert sum("本地读写资源暂时不足，本次操作尚未生效。系统将自动重试" in line for line in lines) == 1
    assert "本会话已选择 qwen3.6-35b-a3b，上下文 210000 tokens。" in lines[-1], full_output

    thread = host.conversation_store.threads.resolve(
        channel="chat",
        channel_conversation_id="plain-window-01",
        channel_user_id="local-agent",
    )
    assert thread is not None
    assert thread.model_profile_id == profile_id
    assert thread.model_selection_source == "explicit"


def test_plain_gateway_model_switch_survives_projection_read_deadline(tmp_path, monkeypatch, capsys):
    host, _paths, client_agent, profile_id = _build_gateway_and_client(tmp_path)
    _now, waits = _install_fake_clock(monkeypatch)
    remaining = _inject_transient_failures(
        monkeypatch,
        "model_catalog",
        _TRANSIENT_FAILURE_COUNT,
        lambda: ProjectionReadUnavailableError(
            "PROJECTION_READ_UNAVAILABLE: projection_read_deadline",
            reason="projection_read_deadline",
            retryable=True,
            effect_outcome="not_started",
        ),
    )

    cfg = SimpleNamespace(
        agent=client_agent,
        user="/model 1",
        args=SimpleNamespace(memory_limit=10),
        runtime_inject=[],
        prompt_files=[],
        use_gateway=True,
        state_lock=nullcontext(),
        is_running_ref=[False],
        pending_jobs_ref=[0],
        running_prompt_ref=[""],
        running_started_at_ref=[0.0],
        current_session_id="plain-window-02",
        running_request_id_ref=[""],
        local_run_ref=[None],
    )
    assert plain._handle_shared_slash_command(cfg) is True

    lines = capsys.readouterr().out.strip().splitlines()
    full_output = "\n".join(lines)
    assert "已停止自动重试" not in full_output, full_output
    assert "无法读取或保存模型配置" not in full_output, full_output
    assert remaining[0] == 0, full_output
    assert sum(waits) > control_runtime.CONTROL_RETRY_WINDOW_SECONDS
    assert "本会话已选择 qwen3.6-35b-a3b，上下文 210000 tokens。" in lines[-1], full_output

    thread = host.conversation_store.threads.resolve(
        channel="chat",
        channel_conversation_id="plain-window-02",
        channel_user_id="local-agent",
    )
    assert thread is not None and thread.model_profile_id == profile_id


def test_tui_reconciler_model_switch_survives_transient_io_budget_expiry(tmp_path, monkeypatch):
    host, paths, client_agent, profile_id = _build_gateway_and_client(tmp_path)
    now, _waits = _install_fake_clock(monkeypatch)
    remaining = _inject_transient_failures(
        monkeypatch,
        "model_catalog",
        _TRANSIENT_FAILURE_COUNT,
        lambda: BlockingIOError("local IO resource budget expired"),
    )

    monkeypatch.setattr(
        tui_control_delivery.TuiControlOperationReconciler,
        "_ensure_worker_started",
        lambda _self: None,
    )
    runtime = TuiRuntime("tui-window-01")
    notices: list[str] = []
    console_lines: list[str] = []
    monkeypatch.setattr(runtime, "set_notice", lambda text, **_kw: notices.append(text))
    monkeypatch.setattr(runtime, "write_console", lambda text: console_lines.append(text))

    stop_event = threading.Event()
    params = SimpleNamespace(
        tui_runtime=runtime,
        agent=client_agent,
        use_gateway=True,
        paths=paths,
        current_session_id="tui-window-01",
        stop_event=stop_event,
        assistant_outputs=[],
    )
    reconciler = tui_actions._ensure_control_operation_reconciler(params)
    entry = tui_control_delivery.TuiControlOperationEntry(
        message_id="tui-model-msg-1",
        command_text="/model 1",
        command_kind="model",
    )
    reconciler.enqueue(entry)

    start_time = now[0]
    for _step in range(200):
        rows = tui_control_delivery._lane_entries(reconciler._read_entries(), True)
        if not rows:
            break
        row = rows[0]
        now[0] = max(now[0], row.next_attempt_at)
        reconciler._reconcile_one(row)

    assert not any("已停止重试" in item or "已停止自动重试" in item for item in (*notices, *console_lines)), (notices, console_lines)
    assert remaining[0] == 0, (notices, console_lines)
    assert now[0] - start_time > control_runtime.CONTROL_RETRY_WINDOW_SECONDS
    assert not reconciler._read_entries()
    assert sum("本地读写资源暂时不足，本次操作尚未生效。系统将自动重试" in item for item in notices) == 1
    assert any("本会话已选择 qwen3.6-35b-a3b，上下文 210000 tokens。" in line for line in console_lines), console_lines

    thread = host.conversation_store.threads.resolve(
        channel="chat",
        channel_conversation_id="tui-window-01",
        channel_user_id="local-agent",
    )
    assert thread is not None and thread.model_profile_id == profile_id
