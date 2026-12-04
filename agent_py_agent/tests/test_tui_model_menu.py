"""模型菜单通过真实 prompt_toolkit 按键验证；不代替真机 TUI + MiniMax 验收。"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from agent_py_agent.agent.conversation.model_execution_scope import execute_local_model_operation
from agent_py_agent.agent.settings.model_profiles import model_profiles_path, read_model_profiles
from agent_py_agent.cli.chat_parts import tui_model_menu
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_ui_setup import make_tui_app
from agent_py_agent.tests.test_model_profiles import add
from agent_py_agent.tests.test_thread_model_selection import host_with_store
from agent_py_agent.tests.test_tui_decision_menu import visible, wait_app, wait_dialog_ready
from agent_py_agent.tests.test_tui_prompt_toolkit_pipe import _app_params


# LLM: 只在模型配置读写线程里多等 delay 秒，返回值不变；_request_data 按调用时的模块属性取 _request_data_sync。
# 函数用途: 让模型菜单的读写变慢，证明测试按界面与落盘状态等待，而不是赌固定时长够用。
def slow_model_requests(monkeypatch, delay):
    if not delay:
        return
    original = tui_model_menu._request_data_sync

    def slow(*args, **kwargs):
        time.sleep(delay)
        return original(*args, **kwargs)

    monkeypatch.setattr(tui_model_menu, "_request_data_sync", slow)


@pytest.mark.parametrize("delay", [0.0, 0.5], ids=["fast", "slow_io"])
def test_tui_menu_add_select_cancel_and_secret_history(tmp_path, monkeypatch, delay):
    from agent_py_agent.agent.settings import model_provider_network as network

    slow_model_requests(monkeypatch, delay)
    # 目录接口只给模型名、不给上下文：勾选框会多出一栏统一上下文，填 96000。
    monkeypatch.setattr(network, "get_json", lambda request: {"data": [{"id": "MiniMax-M2.7"}]})

    async def scenario():
        runtime = TuiRuntime("models")
        runtime.publish_session(version="0.3.0", model="deployment-model", workspace=str(tmp_path))
        params = _app_params(tmp_path, runtime)
        host = host_with_store(tmp_path)
        params.agent.home_paths = host.home_paths
        params.agent.config = host.config
        params.agent.conversation_store = host.conversation_store
        host.config.session_workspace = str(tmp_path / "sessions")
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=DummyOutput()):
                app = make_tui_app(params)
                runner = asyncio.create_task(app.run_async())
                try:
                    await wait_app(app, lambda: app.is_running, "TUI 启动")
                    pipe.send_text("/model\r")
                    await wait_dialog_ready(app, "模型配置 /model", "/model 打开模型菜单")
                    assert app._my_agent_model_menu_active
                    assert len(app._my_agent_model_float_container.floats) == 1
                    pipe.send_bytes(b"\r")  # 顶层第 1 项「新增模型」
                    await wait_dialog_ready(app, "新增模型 · 选择类型", "进入选择类型")
                    pipe.send_bytes(b"\x1b[B\r")  # Anthropic
                    await wait_dialog_ready(app, "新增模型 · 填写连接", "进入填写连接")
                    pipe.send_text("https://example.test/anthropic\tonly-private-secret")
                    await wait_app(app, lambda: "only-private-secret" in visible(app), "地址和密钥都已填入")
                    pipe.send_text("\t\r")  # Tab 到「拉取模型列表」
                    await wait_dialog_ready(app, "选择要添加的模型（可多选）", "拉到列表后出现勾选框")
                    pipe.send_bytes(b" ")
                    await asyncio.sleep(0.05)
                    pipe.send_bytes(b"\t\x01\x0b")  # 到统一上下文栏并清空
                    pipe.send_text("96000\t\r")  # 「添加」
                    # 保存在线程里确认成功后才回到主菜单并显示结果，所以看到结果时配置必须已经落盘。
                    await wait_dialog_ready(app, "已添加 1 个模型：MiniMax-M2.7", "保存后回到模型菜单")
                    data = read_model_profiles(model_profiles_path(host.home_paths))
                    assert len(data["profiles"]) == 1
                    row = next(iter(data["profiles"].values()))
                    assert data["providers"][row["provider_id"]]["api_key"] == "only-private-secret"
                    assert row["model_context_window_tokens"] == 96000
                    assert row["model_backend"] == "anthropic_compatible"
                    # 新增不等于选中：仍是 default，而 default 已不再投影部署 AgentConfig 的模型，显示为未配置。
                    assert runtime.store.snapshot().selected_model_name == "未配置模型（/model 配置）"
                    pipe.send_bytes(b"\x1b[B\r")  # 顶层第 2 项「选择模型」
                    await wait_dialog_ready(app, "对话模型（本会话", "打开选择模型二级菜单")
                    pipe.send_bytes(b"\r")  # 对话模型
                    await wait_dialog_ready(app, "当前会话模型 · 不影响其他 TUI / IM 会话", "打开当前会话模型列表")
                    pipe.send_bytes(b"\x1b[B\r")
                    await wait_dialog_ready(app, "本会话已选择 MiniMax-M2.7", "选择后回到模型菜单")
                    data = read_model_profiles(model_profiles_path(host.home_paths))
                    assert data["selected"] == "default"
                    assert execute_local_model_operation(host, params.current_session_id, "list", {})["selected"] != "default"
                    assert runtime.store.snapshot().selected_model_name == "MiniMax-M2.7"
                    assert host.config.model_name == "deployment-model"
                    pipe.send_bytes(b"\x1b")
                    await wait_app(app, lambda: not app._my_agent_model_menu_active, "Esc 关闭模型菜单")
                    assert params.jobs.empty() and not params.stop_event.is_set()
                    history_files = list(tmp_path.rglob("input_history"))
                    assert all("only-private-secret" not in path.read_text() for path in history_files)
                    assert all("only-private-secret" not in block.text for block in runtime.store.snapshot().stable_blocks)
                finally:
                    app.exit()
                    await runner
    asyncio.run(scenario())


@pytest.mark.parametrize("gateway", [False, True])
def test_saved_model_label_refresh_does_not_change_execution_or_history(tmp_path, gateway):
    from agent_py_agent.cli.chat_parts.tui_model_menu import refresh_model_selection

    host = host_with_store(tmp_path)
    profile_id, _ = add(host, model_name="qwen-test")
    execute_local_model_operation(host, "saved-choice", "select", {"profile_id": profile_id})
    source = host if not gateway else SimpleNamespace(
        gateway_client_only=True,
        request_models=lambda *, session_id, operation, payload: execute_local_model_operation(host, session_id, operation, payload),
    )
    runtime = TuiRuntime("saved-choice")
    runtime.publish_session(version="0.3.0", model="deployment-model", workspace="workspace")
    runtime.enqueue_prompt("hello", "你好", queued=False)
    before = runtime.store.snapshot()
    refresh_model_selection(source, "saved-choice", runtime)
    after = runtime.store.snapshot()
    assert after.selected_model_name == "qwen-test"
    assert after.stable_blocks == before.stable_blocks
    assert after.status == before.status
    assert host.config.model_name == "deployment-model"
    stopped = threading.Event()
    stopped.set()
    execute_local_model_operation(host, "saved-choice", "select", {"profile_id": "default"})
    refresh_model_selection(source, "saved-choice", runtime, stopped)
    assert runtime.store.snapshot().selected_model_name == "qwen-test"
    refresh_model_selection(source, "saved-choice", runtime)
    # 选回 default 时没有可用的 owner 默认模型，不再回显部署模型名。
    assert runtime.store.snapshot().selected_model_name == "未配置模型（/model 配置）"


def test_model_refresh_failure_keeps_last_confirmed_display():
    from agent_py_agent.cli.chat_parts.tui_model_menu import refresh_model_selection

    runtime = TuiRuntime("unavailable")
    runtime.publish_model_selection("confirmed-model")
    source = SimpleNamespace(gateway_client_only=True, request_models=lambda **kwargs: {"ok": False})
    refresh_model_selection(source, "unavailable", runtime)
    assert runtime.store.snapshot().selected_model_name == "confirmed-model"
    assert "尚未同步" in runtime.notice()


def test_revoked_selection_does_not_keep_misleading_deployment_banner():
    from agent_py_agent.cli.chat_parts.tui_model_menu import _publish_selection

    runtime = TuiRuntime("revoked")
    runtime.publish_model_selection("deployment-model")
    _publish_selection(runtime, {"ok": True, "selection_available": False, "warning": "原模型已撤销"})
    assert "不可用" in runtime.store.snapshot().selected_model_name
    assert "撤销" in runtime.notice()


def test_manage_action_refreshes_revoked_current_model(monkeypatch):
    from agent_py_agent.cli.chat_parts import tui_model_menu, tui_provider_menu

    calls = []

    async def manage(app, agent, session):
        calls.append(("logout", session))
        return "已退出登录"

    async def request(app, agent, session, operation):
        calls.append((operation, session))
        return {"ok": True, "selected": "oauth", "selection_available": False, "warning": "账号已退出"}

    monkeypatch.setattr(tui_provider_menu, "manage_models", manage)
    monkeypatch.setattr(tui_model_menu, "_request", request)
    runtime = TuiRuntime("logout-selection")
    runtime.publish_model_selection("signed-in-model")
    result = asyncio.run(tui_model_menu._run_model_action(None, None, "logout-selection", runtime, "manage"))
    assert result == "已退出登录"
    assert calls == [("logout", "logout-selection"), ("list", "logout-selection")]
    assert "不可用" in runtime.store.snapshot().selected_model_name
    assert "退出" in runtime.notice()


@pytest.mark.parametrize("width", [58, 120])
def test_current_model_renders_in_frozen_welcome_after_selection(tmp_path, width):
    from agent_py_agent.cli.chat_parts.tui_interaction import TuiInteractionState
    from agent_py_agent.cli.chat_parts.tui_transcript import TuiTranscriptModeState
    from agent_py_agent.cli.chat_parts.tui_ui_setup import _make_render_context_factory
    from agent_py_agent.cli.chat_parts.tui_view import TuiFrameProvider

    runtime = TuiRuntime("render-selection")
    runtime.publish_session(version="0.3.0", model="", workspace="workspace")
    mode = TuiTranscriptModeState()
    mode.enter(runtime.store.snapshot())
    params = _app_params(tmp_path, runtime)
    params.agent.config.model_name = ""
    factory = _make_render_context_factory(params, TuiInteractionState(), mode)
    provider = TuiFrameProvider(runtime.store, factory, transcript_state=mode)
    before = "\n".join("".join(text for _, text in row) for row in provider.frame(width).transcript_lines)
    assert "待确认" in before and "不可用" not in before
    assert tui_model_menu._publish_selection(runtime, {
        "ok": True, "selected": "qwen", "selection_available": False,
    })
    unavailable = "\n".join("".join(text for _, text in row) for row in provider.frame(width).transcript_lines)
    assert "模型不可用" in unavailable and "待确认" not in unavailable
    assert tui_model_menu._publish_selection(runtime, {
        "ok": True, "selected": "qwen", "selection_available": True,
        "profiles": [{"id": "qwen", "model_name": "qwen-test"}],
    })
    after = "\n".join("".join(text for _, text in row) for row in provider.frame(width).transcript_lines)
    assert "qwen-test" in after and "模型不可用" not in after and "待确认" not in after


@pytest.mark.parametrize(("kind", "field", "schema"), [
    ("context_usage_updated", "context_usage", "model_visible_context_usage.v1"),
    ("model_metrics_updated", "model_metrics", "model_runtime_metrics.v1"),
])
def test_current_turn_telemetry_backfills_welcome_without_overwriting_selection(kind, field, schema):
    from agent_py_agent.cli.chat_parts.tui_runtime import _consume_gateway_turn_event

    runtime = TuiRuntime("telemetry-model")
    runtime.publish_session(version="test", model="", workspace="workspace")
    runtime.publish_conversation_reset("old-thread")
    old = runtime.begin_turn("old-request")
    runtime.publish_conversation_reset("current-thread")
    current = runtime.begin_turn("current-request")

    def message(model, thread):
        return {"kind": kind, "thread_id": thread,
                field: {"schema": schema, "model_name": model, "thread_id": thread}}

    _consume_gateway_turn_event(old, message("retired-model", "old-thread"))
    assert runtime.store.snapshot().selected_model_name == ""
    _consume_gateway_turn_event(current, message("observed-model", "current-thread"))
    assert runtime.store.snapshot().selected_model_name == "observed-model"
    assert not tui_model_menu._publish_selection(runtime, {
        "ok": True, "selection_scope": "owner_default", "selected": "default", "selection_available": False,
    })
    assert runtime.store.snapshot().selected_model_name == "observed-model"
    runtime.publish_model_selection("selected-model", revision=2)
    _consume_gateway_turn_event(current, message("observed-model", "current-thread"))
    assert runtime.store.snapshot().selected_model_name == "selected-model"
    runtime.publish_conversation_reset("new-thread")
    assert runtime.publish_model_selection("retired-model", revision=9, thread_id="current-thread") is None
    assert runtime.publish_model_selection("new-model", revision=1) is not None
    assert runtime.store.snapshot().selected_model_name == "new-model"


@pytest.mark.parametrize(("operation", "bound"), [("select", False), ("select", True), ("set_default", False)])
def test_menu_selection_requires_thread_and_revision_from_listing(monkeypatch, operation, bound):
    from agent_py_agent.agent.gateway_parts.session_setting_control import model_selection_payload
    from agent_py_agent.cli.chat_parts.tui_control_delivery import TuiControlOperationEntry

    row = {"id": "profile", "model_name": "current-model", "model_backend": "test", "api_base": "",
           "model_context_window_tokens": 1024}
    listing = {"ok": True, "selection_scope": "thread" if bound else "owner_default", "selected": row["id"],
               "profiles": [row], **({"thread_id": "thread-current", "selection_revision": 2} if bound else {})}
    writes = []

    async def request(app, agent, session_id, requested_operation, payload=None):
        if requested_operation == "list":
            return listing
        writes.append((requested_operation, payload))
        return listing

    async def dialog(*args, **kwargs):
        return row["id"]

    async def save(app, agent, session_id, runtime, payload):
        entry = TuiControlOperationEntry("id", "/model profile", "model", model_payload=payload)
        recovered = TuiControlOperationEntry.from_dict(entry.to_dict())
        scope = SimpleNamespace(metadata={"model_payload": recovered.model_payload})
        command = SimpleNamespace(operation="select")
        writes.append(("select", model_selection_payload(scope, command, row)))
        legacy = {key: value for key, value in payload.items() if key != "expected_thread_id"}
        recovered = TuiControlOperationEntry.from_dict({**entry.to_dict(), "model_payload": legacy})
        assert model_selection_payload(SimpleNamespace(metadata={"model_payload": recovered.model_payload}), command, row) == legacy
        return listing

    monkeypatch.setattr(tui_model_menu, "_request", request)
    monkeypatch.setattr(tui_model_menu, "_dialog", dialog)
    monkeypatch.setattr(tui_model_menu, "save_selection", save)
    runtime = TuiRuntime("menu-selection")
    result = asyncio.run(tui_model_menu._select_model(None, None, "menu-selection", runtime, operation=operation))
    if operation == "set_default":
        assert writes == [("set_default", {"profile_id": row["id"]})]
    elif bound:
        assert writes == [("select", {"profile_id": row["id"], "expected_thread_id": "thread-current",
                                      "expected_revision": 2})]
    else:
        assert not writes and "重新打开" in result


def test_auth_escape_cancels_login_without_interrupting_agent(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_parts import tui_model_auth

    calls = []

    async def request(app, agent, session, operation, payload):
        calls.append(operation)
        return {"ok": True, "status": "pending", "attempt_id": "attempt", "interval": 60,
                "verification_uri": "https://example.test/device", "user_code": "TEST-CODE"}

    async def data(agent, session, operation, payload):
        calls.append(operation)
        assert payload["attempt_id"] == "attempt"
        return {"ok": True, "status": "signed_out"}

    monkeypatch.setattr(tui_model_auth, "_request", request)
    monkeypatch.setattr(tui_model_auth, "_request_data", data)
    monkeypatch.setattr(tui_model_auth, "open_browser", lambda url: False)

    async def scenario():
        runtime = TuiRuntime("auth-cancel")
        params = _app_params(tmp_path, runtime)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app = make_tui_app(params)
            runner = asyncio.create_task(app.run_async())
            try:
                await wait_app(app, lambda: app.is_running, "TUI 启动")
                login = asyncio.create_task(tui_model_auth._login(app, params.agent, "auth-cancel", "account"))
                await wait_dialog_ready(app, None, "登录对话框出现且可按键")
                pipe.send_bytes(b"\x1b")
                result = await asyncio.wait_for(login, 2)
                assert "已取消" in result and calls == ["auth_start", "auth_cancel"]
                assert not app._my_agent_model_float_container.floats
                assert params.jobs.empty() and not params.stop_event.is_set()
                assert all("TEST-CODE" not in block.text for block in runtime.store.snapshot().stable_blocks)
            finally:
                app.exit()
                await runner

    asyncio.run(scenario())


def test_startup_model_read_retries_busy_and_preserves_newer_selection(monkeypatch):
    runtime = TuiRuntime("busy-selection")
    calls = []
    busy = {"ok": False, "error_code": "MODEL_METADATA_BUSY", "retryable": True}

    def request(*, session_id, operation, payload):
        calls.append((session_id, operation))
        if len(calls) < 3:
            return busy
        runtime.publish_model_selection("newer-model", revision=7)
        return {"ok": True, "selected": "p", "selection_available": True,
                "selection_revision": 6, "profiles": [{"id": "p", "model_name": "older-model"}]}

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    source = SimpleNamespace(gateway_client_only=True, request_models=request)
    tui_model_menu.refresh_model_selection(source, "busy-selection", runtime)
    assert calls == [("busy-selection", "list")] * 3
    assert runtime.store.snapshot().selected_model_name == "newer-model"


@pytest.mark.parametrize("code, retryable, expected", [("MODEL_METADATA_BUSY", True, 8),
                                                       ("AUTH_DENIED", False, 1),
                                                       ("MODEL_METADATA_BUSY", False, 1)])
def test_startup_model_read_is_bounded_and_does_not_retry_denial(monkeypatch, code, retryable, expected):
    calls = []

    def request(**kwargs):
        calls.append(kwargs["operation"])
        return {"ok": False, "error_code": code, "retryable": retryable}

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    tui_model_menu.refresh_model_selection(SimpleNamespace(gateway_client_only=True, request_models=request),
                                            "bounded", TuiRuntime("bounded"))
    assert calls == ["list"] * expected


def test_startup_busy_read_stops_during_wait_without_republishing():
    runtime = TuiRuntime("stop-busy")
    runtime.publish_model_selection("confirmed", revision=5)
    calls = []

    class Stop:
        def is_set(self):
            return False

        def wait(self, seconds):
            return True

    def request(**kwargs):
        calls.append(kwargs)
        return {"ok": False, "error_code": "MODEL_METADATA_BUSY", "retryable": True}

    tui_model_menu.refresh_model_selection(SimpleNamespace(gateway_client_only=True, request_models=request),
                                            "stop-busy", runtime, Stop())
    assert len(calls) == 1 and runtime.store.snapshot().selected_model_name == "confirmed"


def test_startup_late_model_response_cannot_cross_new_conversation():
    runtime = TuiRuntime("reset-selection")
    entered, release = threading.Event(), threading.Event()

    def request(**kwargs):
        entered.set()
        assert release.wait(3)
        return {"ok": True, "selected": "p", "selection_available": True,
                "selection_revision": 99, "profiles": [{"id": "p", "model_name": "old-thread-model"}]}

    source = SimpleNamespace(gateway_client_only=True, request_models=request)
    worker = threading.Thread(target=tui_model_menu.refresh_model_selection,
                              args=(source, "reset-selection", runtime))
    worker.start()
    try:
        assert entered.wait(3)
        runtime.publish_conversation_reset("new-thread")
        runtime.publish_model_selection("new-thread-model", revision=1)
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()
    assert runtime.store.snapshot().selected_model_name == "new-thread-model"
