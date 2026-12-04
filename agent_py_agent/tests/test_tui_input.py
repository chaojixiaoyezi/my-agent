# LLM: 键绑定替身只隔离副作用；真实非阻塞和 outbox 锁争用另由集成用例检验。
# 模块用途: 回归输入、精确控制目标、鼠标模式兼容键与持久化后显示的 TUI 合同。
from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, replace
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.widgets import TextArea

from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
from agent_py_agent.cli.chat_parts import tui_actions, tui_clipboard, tui_keybindings
from agent_py_agent.cli.chat_parts.chat_style import CHAT_RESPONSE_STYLE_INJECT
from agent_py_agent.cli.chat_parts.plain_state import ChatJob
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext
from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer
from agent_py_agent.cli.chat_parts.tui_input import (
    QUEUE_EDIT_PLACEHOLDER,
    TuiCompletion,
    TuiCompletionMenuControl,
    TuiInputCompleter,
    TuiQueuedPlaceholderProcessor,
    apply_selected_completion,
    move_completion_selection,
    move_input_cursor_by_wrapped_rows,
    restore_queued_prompts,
)
from agent_py_agent.cli.chat_parts.tui_interaction import TuiInteractionState
from agent_py_agent.cli.chat_parts.tui_keybindings import _normalize_bracketed_paste
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_transcript import TuiTranscriptModeState
from agent_py_agent.cli.chat_parts.tui_view import make_tui_transcript_view
from agent_py_agent.tests._gateway_stub import plugin_command_responder
from agent_py_agent.tests.support.ci_authenticated_gateway import seed_gateway_credential


# LLM: 测试显式提供服务端执行 DTO，不把本地 running/job 或 activity 当作执行证据。
# 函数用途: 为纯 TUI 交互测试发布一个合成的实际执行快照，不启动线程或请求模型。
def _publish_execution(runtime, turn_id, *, kind="request"):
    from agent_py_agent.agent.gateway_parts.execution_target import GatewayExecutionTarget

    runtime.publish_execution_target(GatewayExecutionTarget("thread-test", kind, turn_id, "claim-test").to_dict())


def test_plugin_namespace_completion_only_edits_without_path_scan(tmp_path, monkeypatch) -> None:
    from agent_py_agent.cli.chat_parts import tui_input

    scan = MagicMock(side_effect=AssertionError("插件命名空间不能扫描文件"))
    monkeypatch.setattr(tui_input, "_path_candidates", scan)
    completer = TuiInputCompleter(tmp_path)
    candidates = list(completer.get_completions(Document("/plug"), CompleteEvent()))
    assert {item.text for item in candidates} == {"/plugins ", "/plugins@", "/plugins#"}, "能力包入口 /plugins# 也在斜杠菜单里"
    assert all(item.enter_action == "apply" for item in candidates)
    namespace = next(item for item in candidates if item.text == "/plugins@")
    assert namespace.append_space is False
    assert next(item for item in candidates if item.text == "/plugins#").append_space is False
    buffer = Buffer()
    buffer.set_document(Document("/plug"), bypass_readonly=True)
    buffer.complete_state = CompletionState(buffer.document, [namespace], complete_index=0)
    assert apply_selected_completion(buffer) is namespace
    assert buffer.text == "/plugins@"
    assert list(completer.get_completions(Document("/plugins@Demo"), CompleteEvent())) == []
    assert list(completer.get_completions(Document("/plugins#drama-scenes"), CompleteEvent())) == []
    scan.assert_not_called()


# LLM: G3 回归用例共用同一次 TUI 提交装配；把 setup 收成一个不可变载荷，避免每个用例重复十几行、
#   也避免测试函数参数超过 4 个。改动提交路径、认证事实或假 Gateway 协议时同步检查这里。
# 用途: 保存一次“插件提交”测试所需的输入框、参数、事件、假 Gateway 和输出收集器。
@dataclass(frozen=True)
class _PluginSubmitSetup:
    event: object
    params: object
    runtime: object
    input_area: object
    output: list
    blocked: object
    stub: object
    background_before: bool


# LLM: setup 的宿主输入收成一个不可变载体，避免 helper 参数超过 4 个；模式/开关随用例参数变化。
# 用途: 保存一次插件提交测试的临时目录、补丁器、假 Gateway、运行模式和网关开关。
@dataclass(frozen=True)
class _PluginSubmitHost:
    tmp_path: object
    monkeypatch: object
    stub: object
    mode: str = "idle"
    use_gateway: bool = True


# LLM: 只装配冻结对象与假 Gateway，不提交、不读真实配置；凭据根隔离在 tmp_path，避免读到宿主凭据。
# 函数用途: 为插件提交用例准备输入框、params、假 Gateway 与输出收集器；调用方按正负例决定是否生成凭据。
def _plugin_submit_setup(host: _PluginSubmitHost, text: str) -> _PluginSubmitSetup:
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    from agent_py_agent.cli.chat_parts import control_runtime, tui

    tmp_path, monkeypatch, stub, mode, use_gateway = (host.tmp_path, host.monkeypatch, host.stub,
                                                      host.mode, host.use_gateway)
    input_area = TextArea(multiline=True)
    input_area.text = text
    output: list[str] = []
    blocked = MagicMock(side_effect=AssertionError("命令错误不能进入执行或普通输入"))
    monkeypatch.setattr(tui, "_cprint", output.append)
    monkeypatch.setattr(control_runtime, "execute_chat_control", blocked)
    for name in ("_tui_submit_active_turn_input", "_tui_enqueue_job",
                 "_tui_submit_agent_input", "_dispatch_agent_interrupt"):
        monkeypatch.setattr(tui_keybindings, name, blocked)
    monkeypatch.setattr(tui_keybindings, "_agent_navigation_snapshot", lambda _params:
                        SimpleNamespace(active_run_id="child-1" if mode == "child" else "", terminal=False))
    runtime = TuiRuntime("plugin-input")
    if mode == "background":
        runtime.update_background_activity(
            1, {"main_activity": {"task_id": "goal-task-1", "phase": "running"}},
        )
    background_before = runtime.has_active_background_task()
    paths = home_paths(tmp_path)
    owner = resolve_owner_home(tmp_path)
    agent = SimpleNamespace(config=replace(AgentConfig(), gateway_port=stub.port), home_paths=paths,
                            conversation_store=ConversationStore(owner.home_dir / "conversations", initialize=False),
                            effective_workspace_root=tmp_path)
    params = SimpleNamespace(media_importing=False,
        input_area=input_area, interaction_state=TuiInteractionState(), tui_runtime=runtime,
        agent=agent, args=SimpleNamespace(memory_limit=5), runtime_inject=[], prompt_files=[],
        use_gateway=use_gateway,
        paths=SimpleNamespace(root=tmp_path, processing=tmp_path / "gateway" / "processing"),
        state_lock=threading.Lock(),
        is_running_ref=[mode == "foreground"], pending_jobs_ref=[0], running_prompt_ref=["正在核对"],
        running_request_id_ref=["goal-task-1" if mode == "background" else "req-1"],
        running_started_at_ref=[0.0], shutting_down_ref=[False], stop_event=threading.Event(),
        assistant_outputs=[], current_session_id="session-1",
        control_operation_reconciler=SimpleNamespace(enqueue=blocked),
        exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0], escape_armed_text_ref=[""],
        local_run_ref=[None])
    event = SimpleNamespace(app=SimpleNamespace(exit=blocked, invalidate=lambda: None, create_background_task=asyncio.run))
    return _PluginSubmitSetup(event, params, runtime, input_area, output, blocked, stub, background_before)


@pytest.mark.parametrize("use_gateway", [False, True])
@pytest.mark.parametrize("mode", ["idle", "foreground", "background", "child"])
@pytest.mark.parametrize("raw_message", [
    ('/plugins@Demo run --path "中文 a" -- -x | literal', "当前目录没有"),
    ("/plugins help install", "用法：/plugins install <source>"),
    ("/plugins help configure", "用法：/plugins configure"),
    ("/plugins list --bad", "未声明的选项"),
    ('/plugins install "未闭合', "引号尚未闭合"),
])
def test_plugin_submit_uses_real_dispatch_without_chat_guidance_or_stop(
    tmp_path, monkeypatch, gateway_stub_factory, use_gateway, mode, raw_message,
) -> None:
    raw, message = raw_message
    from agent_py_agent.agent.plugin_command_service import read_plugin_catalog
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    snapshot = read_plugin_catalog(OwnerIdentity.local_main(), channel="chat", conversation_id="session-1")

    # 凭据与 HTTP 均走真实实现；假 Gateway 仅替代服务端插件响应，不能凭无令牌请求宣称分派成功。
    def respond(path, headers, payload):
        assert path == "/client/plugins"
        assert headers.get("X-Gateway-Token"), "正例必须携带当前隔离宿主凭据"
        assert headers.get("X-User-Id") == "local-agent" and headers.get("X-Channel") == "chat"
        if payload and payload.get("interactive"):
            assert payload["plugin_request_id"]
        return plugin_command_responder(lambda: snapshot)(path, headers, payload)

    stub = gateway_stub_factory(respond)
    seed_gateway_credential(tmp_path)
    setup = _plugin_submit_setup(_PluginSubmitHost(tmp_path, monkeypatch, stub, mode, use_gateway), raw)

    tui_keybindings._submit_input_area(setup.event, setup.params)

    assert len(setup.output) == 1 and message in setup.output[0]
    if use_gateway:
        assert stub.requests, "Gateway 提交必须真实到达假 Gateway"
    else:
        assert not stub.requests
    setup.blocked.assert_not_called()
    assert not setup.params.stop_event.is_set() and setup.params.pending_jobs_ref == [0]
    assert setup.params.local_run_ref == [None]
    assert setup.params.is_running_ref == [mode == "foreground"]
    assert setup.runtime.has_active_background_task() == setup.background_before == (mode == "background")
    assert setup.runtime.store.snapshot().queued_inputs == ()
    assert setup.input_area.text == ""


def test_plugin_submit_refuses_without_local_credential(
    tmp_path, monkeypatch, gateway_stub_factory,
) -> None:
    """缺少本机凭据必须拒绝，不能恢复已经退休的无凭据发送分支。"""
    from agent_py_agent.cli.chat_parts.plugin_command_client import PluginCommandClient

    receipts = []
    original = PluginCommandClient.command

    def observe(client, *args, **kwargs):
        result = original(client, *args, **kwargs)
        receipts.append(result)
        return result

    monkeypatch.setattr(PluginCommandClient, "command", observe)
    stub = gateway_stub_factory(lambda *_: pytest.fail("无凭据不能发送 HTTP"))
    setup = _plugin_submit_setup(_PluginSubmitHost(tmp_path, monkeypatch, stub), "/plugins help install")

    tui_keybindings._submit_input_area(setup.event, setup.params)

    assert len(receipts) == 1 and not receipts[0]["ok"] and receipts[0]["state"] == "rejected"
    assert receipts[0]["error_code"] == "LOCAL_CLIENT_CREDENTIAL_MISSING"
    assert len(setup.output) == 1 and "LOCAL_CLIENT_CREDENTIAL_MISSING" in setup.output[0]
    assert not stub.requests
    setup.blocked.assert_not_called()
    assert not setup.params.stop_event.is_set() and setup.params.pending_jobs_ref == [0]
    assert setup.params.local_run_ref == [None] and setup.params.is_running_ref == [False]
    assert setup.runtime.store.snapshot().queued_inputs == ()
    assert setup.input_area.text == ""


def _job(request_id: str, text: str) -> ChatJob:
    return ChatJob(
        user=text,
        show_prompt=False,
        inject=[],
        prompt_files=[],
        request_id=request_id,
        display_text=text,
    )


def test_restore_queued_prompts_drains_real_queue_and_merges_draft() -> None:
    runtime = TuiRuntime("queue-restore")
    runtime.enqueue_prompt("running", "one", queued=False)
    runtime.begin_turn("running")
    jobs: Queue[ChatJob] = Queue()
    for request_id, text in (("queued-1", "two"), ("queued-2", "three")):
        runtime.enqueue_prompt(request_id, text, queued=True)
        jobs.put(_job(request_id, text))
    pending = [2]

    restored = restore_queued_prompts(
        jobs=jobs,
        runtime=runtime,
        state_lock=threading.Lock(),
        pending_jobs_ref=pending,
        current_text="draft",
        current_cursor=2,
    )

    assert restored is not None
    assert restored.text == "two\nthree\ndraft"
    assert restored.cursor_position == len("two\nthree\n") + 2
    assert restored.request_ids == ("queued-1", "queued-2")
    assert jobs.empty()
    assert jobs.unfinished_tasks == 0
    assert pending == [0]
    assert runtime.store.snapshot().queued_inputs == ()


def test_escape_queue_restore_uses_same_canonical_queue_path() -> None:
    runtime = TuiRuntime("queue-escape")
    jobs: Queue[ChatJob] = Queue()
    runtime.enqueue_prompt("queued-1", "queued", queued=True)
    jobs.put(_job("queued-1", "queued"))
    input_area = TextArea(multiline=True)
    input_area.text = "draft"
    pending = [1]
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        jobs=jobs,
        tui_runtime=runtime,
        state_lock=threading.Lock(),
        pending_jobs_ref_for_enqueue=pending,
        interaction_state=TuiInteractionState(),
    )

    assert tui_keybindings._restore_editable_queue(params) is True

    assert input_area.text == "queued\ndraft"
    assert pending == [0]
    assert runtime.store.snapshot().queued_inputs == ()


def test_escape_stops_focused_child_and_ctrl_g_back_only_navigates(monkeypatch) -> None:
    input_area = TextArea(multiline=True)
    app = SimpleNamespace(invalidate_calls=0)
    app.invalidate = lambda: setattr(app, "invalidate_calls", app.invalidate_calls + 1)
    snapshot = SimpleNamespace(
        active_run_id="child-a",
        terminal=False,
    )
    back_calls: list[bool] = []
    navigation = SimpleNamespace(
        snapshot=lambda: snapshot,
        back=lambda: back_calls.append(True) or True,
    )
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        agent_navigation=navigation,
        exit_armed_at_ref=[0.0],
        eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )
    stopped: list[str] = []
    monkeypatch.setattr(
        tui_keybindings,
        "_dispatch_agent_interrupt",
        lambda _event, _params, run_id: stopped.append(run_id),
    )

    event = SimpleNamespace(app=app)
    tui_keybindings._handle_escape_keybinding(event, params)
    assert stopped == ["child-a"]
    assert back_calls == []

    tui_keybindings._handle_agent_back_keybinding(event, params)
    assert back_calls == [True]
    assert stopped == ["child-a"]


def test_empty_enter_opens_selected_goal_editor_without_submitting_prompt(monkeypatch) -> None:
    import asyncio

    from agent_py_agent.cli.chat_parts import tui_goal_editor

    root = TuiRuntime("goal-enter-input")
    navigation = TuiAgentNavigationState(root)
    navigation.update_goal_rows(
        [
            {
                "goal_id": "goal-one",
                "name": "持续验证",
                "objective": "验证 TUI",
                "status": "active",
            }
        ]
    )
    assert navigation.move_selection(1) is True
    submitted: list[bool] = []
    monkeypatch.setattr(
        tui_keybindings,
        "_submit_input_area",
        lambda _event, _params: submitted.append(True),
    )
    invalidated: list[bool] = []
    opened = []

    async def open_editor(_app, editor_params):
        opened.append(editor_params.agent_navigation.selected_goal()["goal_id"])

    monkeypatch.setattr(tui_goal_editor, "open_goal_editor", open_editor)
    params = SimpleNamespace(media_importing=False,
        input_area=TextArea(multiline=True),
        agent_navigation=navigation,
        exit_armed_at_ref=[0.0],
        eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )
    event = SimpleNamespace(
        app=SimpleNamespace(invalidate=lambda: invalidated.append(True), create_background_task=asyncio.run),
    )

    tui_keybindings._handle_enter_keybinding(event, params)

    assert submitted == []
    assert invalidated == []
    assert opened == ["goal-one"]
    snapshot = navigation.snapshot()
    assert snapshot.active_run_id == ""
    assert snapshot.expanded_goal_id == ""


def test_terminal_child_reject_clears_unsent_draft_before_parent_navigation() -> None:
    root_runtime = TuiRuntime("terminal-child-input")
    child_runtime = TuiRuntime("terminal-child-input:child-a")
    input_area = TextArea(multiline=True)
    input_area.text = "请继续补充终态子代理结果"
    invalidations: list[bool] = []
    navigation = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(
            active_run_id="child-a",
            terminal=True,
        ),
        active_runtime=lambda: child_runtime,
    )
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        interaction_state=TuiInteractionState(),
        agent_navigation=navigation,
        tui_runtime=root_runtime,
        exit_armed_at_ref=[0.0],
        eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )
    event = SimpleNamespace(
        app=SimpleNamespace(invalidate=lambda: invalidations.append(True)),
    )

    tui_keybindings._submit_input_area(event, params)

    assert input_area.text == ""
    assert child_runtime.notice() == (
        "这个子代理已经结束，当前页面只读；Ctrl+G 返回父代理"
    )
    assert root_runtime.store.snapshot().queued_inputs == ()
    assert invalidations == [True]


# LLM: 使用与生产一致的异步入队接口，仍核对精确 compact 控制身份。
# 函数用途: 检验 Esc 定向停止当前手动压缩。
def test_escape_targets_active_manual_compact_control_message() -> None:
    runtime = TuiRuntime("manual-compact-escape")
    runtime.publish_manual_compact_started("compact-control-1")
    captured: list[object] = []

    # LLM: 此替身不证明磁盘或线程性能。
    # 类用途: 收集键绑定提交的控制消息。
    class Reconciler:
        # LLM: 同生产非阻塞入口签名，保留消息与回调顺序检查。
        # 函数用途: 接纳测试消息并模拟持久成功。
        def enqueue_background(self, entry, on_persisted_before_dispatch=None) -> None:
            captured.append(entry)
            if on_persisted_before_dispatch is not None:
                on_persisted_before_dispatch(entry)

    app = SimpleNamespace(invalidate=lambda: None)
    params = SimpleNamespace(media_importing=False,
        input_area=TextArea(multiline=True),
        agent_navigation=None,
        tui_runtime=runtime,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        pending_jobs_ref=[0],
        running_request_id_ref=[""],
        control_operation_reconciler=Reconciler(),
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )

    tui_keybindings._handle_escape_keybinding(SimpleNamespace(app=app), params)

    assert len(captured) == 1
    assert captured[0].command_kind == "stop"
    assert captured[0].expected_turn_id == ""
    assert captured[0].target_control_message_id == "compact-control-1"


# LLM: 不以本地 worker 空闲推断后台任务已结束。
# 函数用途: 检验 Esc 使用服务端精确后台任务身份。
def test_escape_stops_canonical_background_task_while_local_worker_is_idle() -> None:
    runtime = TuiRuntime("background-escape")
    _publish_execution(runtime, "task-background", kind="task")
    runtime.update_background_activity(1, {"main_activity": {"phase": "waiting"}})
    captured: list[object] = []

    # LLM: 只替代接纳，不改变目标断言。
    # 类用途: 捕获后台停止消息。
    class Reconciler:
        # LLM: 不伪造业务完成结果。
        # 函数用途: 记录提交目标。
        def enqueue_background(self, entry, on_persisted_before_dispatch=None) -> None:
            del on_persisted_before_dispatch
            captured.append(entry)

    app = SimpleNamespace(invalidate_calls=0)
    app.invalidate = lambda: setattr(app, "invalidate_calls", app.invalidate_calls + 1)
    params = SimpleNamespace(media_importing=False,
        input_area=TextArea(multiline=True),
        agent_navigation=None,
        tui_runtime=runtime,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        pending_jobs_ref=[0],
        running_request_id_ref=[""],
        control_operation_reconciler=Reconciler(),
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )

    tui_keybindings._handle_escape_keybinding(SimpleNamespace(app=app), params)

    assert len(captured) == 1
    assert captured[0].command_kind == "stop"
    assert captured[0].command_text == "/stop"
    assert captured[0].expected_turn_id == "task-background"
    assert app.invalidate_calls == 1


def test_queued_placeholder_is_display_only() -> None:
    runtime = TuiRuntime("placeholder")
    runtime.enqueue_prompt("queued", "two", queued=True)
    processor = TuiQueuedPlaceholderProcessor(runtime)
    transformation = processor.apply_transformation(
        SimpleNamespace(
            lineno=0,
            document=Document(""),
            fragments=[("", "")],
        )
    )
    assert transformation.fragments[-1] == ("class:tui-placeholder", QUEUE_EDIT_PLACEHOLDER)
    assert Document("").text == ""


def test_input_completer_uses_structured_commands_and_one_level_paths(tmp_path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "draft.md").write_text("fixture", encoding="utf-8")
    completer = TuiInputCompleter(tmp_path)

    command = list(completer.get_completions(Document("/st"), None))
    assert [item.text for item in command] == ["/status ", "/stop "]
    assert [item.display_text for item in command] == ["/status", "/stop"]
    paths = list(completer.get_completions(Document("@d"), None))
    assert [item.text for item in paths] == ["@docs/", "@draft.md"]
    prompt_file = list(completer.get_completions(Document("/prompt-file dr"), None))
    assert [item.text for item in prompt_file] == ["draft.md"]


@pytest.mark.parametrize("text", ["", " ", "   ", "\t", "\n", " \t\n ", "\u3000", "\u00a0", "@docs ", "@docs\n"])
def test_input_completer_blank_or_completed_token_never_scans_paths(tmp_path, monkeypatch, text) -> None:
    import asyncio

    from agent_py_agent.cli.chat_parts import tui_input

    def unexpected_scan(*args):
        pytest.fail("空白或已结束的引用不应触发目录补全")

    monkeypatch.setattr(tui_input, "_path_candidates", unexpected_scan)
    completer = TuiInputCompleter(tmp_path)
    document = Document(text)
    event = CompleteEvent(text_inserted=True)
    assert list(completer.get_completions(document, event)) == []

    async def collect():
        return [item async for item in completer.get_completions_async(document, event)]

    assert asyncio.run(collect()) == []


# 09-30 用户反馈：/model 没打完时下拉里高亮着候选，打完就没了。完整命令的候选文本自带结尾空格，
# prompt_toolkit 不再把它当作"接受后文本不变"的唯一候选丢掉；Tab 接受后仍是 "/model "。
@pytest.mark.parametrize("typed", ["/mo", "/model"])
def test_fully_typed_command_keeps_its_completion_highlighted(tmp_path, typed, monkeypatch) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from agent_py_agent.cli.chat_parts import rendering
    from agent_py_agent.cli.chat_parts.tui_ui_setup import make_tui_app
    from agent_py_agent.tests.test_tui_decision_menu import wait_app
    from agent_py_agent.tests.test_tui_prompt_toolkit_pipe import _app_params

    # 工厂登记的是本临时app的全局输出资源；pytest撤销时恢复进入前身份，不能把后续plain正文吞入已退出app。
    monkeypatch.setattr(rendering, "_TUI_OUTPUT_SINK", rendering._TUI_OUTPUT_SINK)

    def shown(buffer):
        return [item.display_text for item in getattr(buffer.complete_state, "completions", ())]

    async def scenario():
        params = _app_params(tmp_path, TuiRuntime("complete-highlight"))
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app = make_tui_app(params)
            runner = asyncio.create_task(app.run_async())
            try:
                await wait_app(app, lambda: app.is_running and app.render_counter > 0, "TUI 起跑并画出首帧")
                buffer = app.current_buffer
                pipe.send_text(typed)
                await wait_app(app, lambda: buffer.text == typed and shown(buffer) == ["/model"], "下拉里高亮 /model")
                menu = TuiCompletionMenuControl(buffer).create_content(80, 6)
                assert menu.get_line(0)[0][0] == "class:tui-completion-selected"
                pipe.send_bytes(b"\t")
                await wait_app(app, lambda: buffer.text == "/model " and not shown(buffer), "Tab 接受后是 /model 加一个空格")
                assert params.jobs.empty()
            finally:
                app.exit()
                await runner

    asyncio.run(scenario())


def test_input_completer_respects_cursor_and_keeps_explicit_empty_path_query(tmp_path) -> None:
    (tmp_path / "docs").mkdir()
    completer = TuiInputCompleter(tmp_path)
    assert list(completer.get_completions(Document("   @docs", cursor_position=2), None)) == []
    for text in ("@", "看一下 @", "\n@d"):
        assert [item.text for item in completer.get_completions(Document(text), None)] == ["@docs/"]
    assert [item.text for item in completer.get_completions(Document("/prompt-file "), None)] == ["docs/"]


def test_completion_menu_selects_first_without_editing_document() -> None:
    buffer = Buffer()
    original = Document("/", cursor_position=1)
    buffer.set_document(original, bypass_readonly=True)
    completions = [
        TuiCompletion(
            "/goal",
            start_position=-1,
            display="/goal",
            display_meta="Show goal status",
            kind="command",
        ),
        TuiCompletion(
            "/btw",
            start_position=-1,
            display="/btw",
            display_meta="Steer the current turn",
            kind="command",
        ),
    ]
    buffer.complete_state = CompletionState(original, completions=completions)
    control = TuiCompletionMenuControl(buffer)

    content = control.create_content(80, 6)

    assert buffer.text == "/"
    assert buffer.complete_state.complete_index == 0
    assert content.get_line(0)[0][0] == "class:tui-completion-selected"
    assert content.get_line(0)[0][1].startswith("  /goal")
    assert "bg:" not in content.get_line(0)[0][0]
    assert content.get_line(1)[0][0] == "class:tui-completion"


def test_completion_navigation_and_accept_keep_one_buffer_state() -> None:
    buffer = Buffer()
    original = Document("/", cursor_position=1)
    buffer.set_document(original, bypass_readonly=True)
    completions = [
        TuiCompletion(
            "/help",
            start_position=-1,
            display="/help",
            display_meta="Show help",
            kind="command",
            enter_action="submit",
            append_space=True,
        ),
        TuiCompletion(
            "/status",
            start_position=-1,
            display="/status",
            display_meta="Show status",
            kind="command",
            enter_action="submit",
            append_space=True,
        ),
    ]
    buffer.complete_state = CompletionState(original, completions=completions)

    assert move_completion_selection(buffer, -1) is completions[-1]
    assert buffer.text == "/"
    accepted = apply_selected_completion(buffer)

    assert accepted is completions[-1]
    assert buffer.text == "/status "
    assert buffer.complete_state is None


def test_up_down_moves_across_soft_wrapped_rows_before_history() -> None:
    buffer = Buffer()
    buffer.set_document(Document("abcdefghij", cursor_position=1), bypass_readonly=True)

    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=1) is True
    assert buffer.cursor_position == 5
    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=1) is True
    assert buffer.cursor_position == 9
    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=1) is False
    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=-1) is True
    assert buffer.cursor_position == 5


def test_empty_down_returns_detached_transcript_live_before_agent_selection() -> None:
    input_area = TextArea(multiline=True)
    end_calls: list[bool] = []
    selection_moves: list[int] = []
    redraws: list[bool] = []
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        transcript_area=SimpleNamespace(
            is_following=lambda: False,
            end=lambda: end_calls.append(True),
        ),
        transcript_follow_ref=[False],
        agent_navigation=SimpleNamespace(
            move_selection=lambda delta: selection_moves.append(delta) or True,
        ),
        exit_armed_at_ref=[1.0],
        eof_armed_at_ref=[1.0],
        escape_armed_at_ref=[1.0],
        escape_armed_text_ref=[""],
    )
    event = SimpleNamespace(
        arg=1,
        app=SimpleNamespace(invalidate=lambda: redraws.append(True)),
    )

    tui_keybindings._handle_down_keybinding(event, params)

    assert end_calls == [True]
    assert selection_moves == []
    assert params.transcript_follow_ref == [True]
    assert params.exit_armed_at_ref == [0.0]
    assert redraws == [True]


def test_empty_down_at_live_tail_still_selects_child_agent() -> None:
    input_area = TextArea(multiline=True)
    end_calls: list[bool] = []
    selection_moves: list[int] = []
    redraws: list[bool] = []
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        transcript_area=SimpleNamespace(
            is_following=lambda: True,
            end=lambda: end_calls.append(True),
        ),
        transcript_follow_ref=[True],
        agent_navigation=SimpleNamespace(
            move_selection=lambda delta: selection_moves.append(delta) or True,
        ),
        exit_armed_at_ref=[1.0],
        eof_armed_at_ref=[1.0],
        escape_armed_at_ref=[1.0],
        escape_armed_text_ref=[""],
    )
    event = SimpleNamespace(
        arg=1,
        app=SimpleNamespace(invalidate=lambda: redraws.append(True)),
    )

    tui_keybindings._handle_down_keybinding(event, params)

    assert end_calls == []
    assert selection_moves == [1]
    assert params.transcript_follow_ref == [True]
    assert params.exit_armed_at_ref == [0.0]
    assert redraws == [True]


def test_wrapped_cursor_navigation_uses_terminal_width_for_cjk() -> None:
    buffer = Buffer()
    buffer.set_document(Document("甲乙丙丁", cursor_position=1), bypass_readonly=True)

    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=1) is True
    assert buffer.cursor_position == 3
    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=-1) is True
    assert buffer.cursor_position == 1


def test_wrapped_cursor_treats_exact_line_fill_as_next_visual_row() -> None:
    buffer = Buffer()
    buffer.set_document(Document("abcd", cursor_position=4), bypass_readonly=True)

    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=-1) is True
    assert buffer.cursor_position == 0
    assert move_input_cursor_by_wrapped_rows(buffer, width=4, delta=1) is True
    assert buffer.cursor_position == 4


def test_bracketed_paste_normalization_strips_terminal_controls() -> None:
    assert _normalize_bracketed_paste("a\r\nb\t\x1b[31mred\x1b[0m") == "a\nb    red"


def test_ctrl_v_replaces_selected_input_from_application_clipboard(monkeypatch) -> None:
    import asyncio

    from agent_py_agent.cli.chat_parts import tui_media_clipboard

    monkeypatch.setattr(tui_media_clipboard, "clipboard_image", lambda: None)
    from prompt_toolkit.clipboard import InMemoryClipboard

    buffer = Buffer(complete_while_typing=False)
    buffer.text = "旧正文"
    buffer.cursor_position = 0
    buffer.start_selection()
    buffer.cursor_position = len(buffer.text)
    input_area = SimpleNamespace(buffer=buffer)
    clipboard = InMemoryClipboard()
    clipboard.set_text("新\r\n正文")
    invalidations: list[bool] = []
    app = SimpleNamespace(clipboard=clipboard, invalidate=lambda: invalidations.append(True), create_background_task=asyncio.run)
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        interaction_state=TuiInteractionState(),
        exit_armed_at_ref=[0.0],
        eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )

    tui_keybindings._handle_clipboard_paste(SimpleNamespace(app=app), params)

    assert buffer.text == "新\n正文"
    assert buffer.selection_state is None
    assert invalidations == [True]


def test_submit_expands_hidden_paste_but_keeps_placeholder_for_display(monkeypatch) -> None:
    interaction = TuiInteractionState()
    visible = interaction.register_text_paste("one\ntwo\nthree\nfour")
    input_area = TextArea(multiline=True)
    input_area.text = visible
    captured: dict[str, object] = {}
    monkeypatch.setattr(tui_keybindings, "_handle_command_params", lambda _params, _text: None)
    monkeypatch.setattr(tui_keybindings, "_tui_handle_command", lambda **_kwargs: False)
    monkeypatch.setattr(
        tui_keybindings,
        "_tui_submit_active_turn_input",
        lambda _params, _text, *, display_text: False,
    )
    monkeypatch.setattr(
        tui_keybindings,
        "_tui_enqueue_job",
        lambda _params, text, *, display_text=None: captured.update(
            text=text,
            display_text=display_text,
        ),
    )
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        interaction_state=interaction,
        exit_armed_at_ref=[0.0],
        eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )
    event = SimpleNamespace(app=SimpleNamespace(exit=lambda: None))

    tui_keybindings._submit_input_area(event, params)

    assert captured == {
        "text": "one\ntwo\nthree\nfour",
        "display_text": "[Pasted text #1 +3 lines]",
    }
    assert input_area.text == ""
    assert interaction.capture_draft("", 0).pasted_text_refs == ()


def test_successful_submit_repins_transcript_before_enqueue(monkeypatch) -> None:
    input_area = TextArea(multiline=True)
    input_area.text = "继续检查真实结果"
    captured: dict[str, object] = {}
    transcript_area = SimpleNamespace(end_calls=0)
    transcript_area.end = lambda: setattr(
        transcript_area,
        "end_calls",
        transcript_area.end_calls + 1,
    )
    monkeypatch.setattr(tui_keybindings, "_handle_command_params", lambda _params, _text: None)
    monkeypatch.setattr(tui_keybindings, "_tui_handle_command", lambda **_kwargs: False)
    monkeypatch.setattr(
        tui_keybindings,
        "_tui_submit_active_turn_input",
        lambda _params, _text, *, display_text: False,
    )
    monkeypatch.setattr(
        tui_keybindings,
        "_tui_enqueue_job",
        lambda _params, text, *, display_text=None: captured.update(
            text=text,
            display_text=display_text,
        ),
    )
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        transcript_area=transcript_area,
        transcript_follow_ref=[False],
        interaction_state=TuiInteractionState(),
        exit_armed_at_ref=[0.0],
        eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0],
        escape_armed_text_ref=[""],
    )

    tui_keybindings._submit_input_area(
        SimpleNamespace(app=SimpleNamespace(exit=lambda: None)),
        params,
    )

    assert captured == {
        "text": "继续检查真实结果",
        "display_text": "继续检查真实结果",
    }
    assert transcript_area.end_calls == 1
    assert params.transcript_follow_ref == [True]


# LLM: 真实锁争用另有用例，仍保留原精确消息与显示断言。
# 函数用途: 核对 btw 绑定精确回合并显示为待投递。
def test_gateway_btw_enters_durable_control_outbox_with_exact_turn() -> None:
    runtime = TuiRuntime("control-submit")
    _publish_execution(runtime, "gwreq-exact")
    captured: list[object] = []

    # LLM: 此处只隔离持久接纳，不声称性能。
    # 类用途: 收集精确插话控制消息。
    class Reconciler:
        # LLM: 与生产非阻塞入口同签名。
        # 函数用途: 记录插话并模拟持久完成。
        def enqueue_background(self, entry, on_persisted_before_dispatch=None) -> None:
            captured.append(entry)
            if on_persisted_before_dispatch is not None:
                on_persisted_before_dispatch(entry)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[True],
        running_request_id_ref=["gwreq-exact"],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(
        params,
        "/btw 先检查现有结果",
    )
    assert len(captured) == 1
    entry = captured[0]
    assert entry.command_kind == "steer"
    assert entry.command_text == "/btw 先检查现有结果"
    assert entry.expected_turn_id == "gwreq-exact"
    assert entry.message_id.startswith("control-")
    pending = runtime.store.snapshot().pending_steers
    assert [(item.message_id, item.text) for item in pending] == [
        (entry.message_id, "先检查现有结果")
    ]


@pytest.mark.parametrize("text", ["/btw 先核对已有结果", "/stop"])
def test_control_composer_ack_only_clears_the_same_edit(text) -> None:
    async def exercise():
        pending = []
        runtime = TuiRuntime("control-draft-ack")
        _publish_execution(runtime, "gwreq-exact")
        area = TextArea(text=text, multiline=True)
        params = SimpleNamespace(
            input_area=area, interaction_state=TuiInteractionState(), tui_runtime=runtime,
            media_importing=False, use_gateway=True, state_lock=threading.Lock(), is_running_ref=[True],
            control_operation_reconciler=SimpleNamespace(
                enqueue_background=lambda entry, callback: pending.append((entry, callback)),
            ),
            exit_armed_at_ref=None, eof_armed_at_ref=None, escape_armed_at_ref=None, escape_armed_text_ref=None,
        )
        event = SimpleNamespace(app=SimpleNamespace(loop=asyncio.get_running_loop(), invalidate=lambda: None))
        tui_keybindings._handle_enter_keybinding(event, params)
        tui_keybindings._handle_enter_keybinding(event, params)
        assert len(pending) == 1
        assert area.text == text
        assert "已排队" not in runtime.notice()
        assert runtime.store.snapshot().pending_steers == ()

        # 即使正文完全相同，中间编辑也让旧回执失去清空资格。
        area.text = text + "再改"
        area.text = text
        entry, saved = pending[0]
        saved(entry)
        await asyncio.sleep(0)
        assert area.text == text
        assert "已排队" in runtime.notice()

        tui_keybindings._handle_enter_keybinding(event, params)
        next_entry, saved = pending[1]
        assert next_entry.message_id != entry.message_id
        saved(next_entry)
        await asyncio.sleep(0)
        assert area.text == ""

    asyncio.run(exercise())


# LLM: 界面发布仍只发生在持久回调里。
# 函数用途: 验证 goal 命令持久后显示与去重。
def test_gateway_goal_command_is_visible_only_after_durable_enqueue() -> None:
    runtime = TuiRuntime("control-goal-visible")
    captured: list[object] = []

    # LLM: 下方原断言继续约束持久后显示。
    # 类用途: 模拟 goal 的持久接纳。
    class Reconciler:
        # LLM: 明确要求回调，缺失时测试失败。
        # 函数用途: 记录消息后模拟持久成功。
        def enqueue_background(self, entry, on_persisted_before_dispatch=None) -> None:
            captured.append(entry)
            assert on_persisted_before_dispatch is not None
            on_persisted_before_dispatch(entry)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        running_request_id_ref=[""],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    command = "/goal 1d 底座验证 验证所有 TUI 交互"
    assert tui_actions._tui_submit_control_operation(params, command)
    assert captured[0].command_kind == "goal"
    snapshot = runtime.store.snapshot()
    assert [
        block.text for block in snapshot.stable_blocks if block.role == "user"
    ] == [command]
    assert snapshot.queued_inputs == ()
    assert snapshot.pending_steers == ()

    # 同一持久消息的回调重放只保留一条显示块，不能重复执行或刷屏。
    assert runtime.publish_control_command_input(captured[0].message_id, command) is False


def test_expand_parser_accepts_documented_explicit_last() -> None:
    from agent_py_agent.cli.chat_parts.slash_commands import parse_expand_target

    assert parse_expand_target("/expand") == "last"
    assert parse_expand_target("/expand last") == "last"
    assert parse_expand_target("/expand 2") == "2"
    assert parse_expand_target("/expand unknown") is None


# LLM: 接纳不等于持久成功；压缩动画由持久回调触发。
# 函数用途: 回归手动压缩起始显示时序。
def test_gateway_manual_compact_starts_visible_progress_after_durable_enqueue() -> None:
    runtime = TuiRuntime("control-compact-submit")
    captured: list[object] = []

    # LLM: 真正后台持久化由独立集成用例验证。
    # 类用途: 提供确定性的压缩持久回调。
    class Reconciler:
        # LLM: 保留原回调与进度断言。
        # 函数用途: 接纳压缩并模拟持久成功。
        def enqueue_background(self, entry, on_persisted_before_dispatch=None) -> None:
            captured.append(entry)
            assert on_persisted_before_dispatch is not None
            on_persisted_before_dispatch(entry)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        running_request_id_ref=[""],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(params, "/compact")
    assert captured[0].command_kind == "compact"
    active = runtime.store.snapshot().active_blocks
    assert len(active) == 1
    assert active[0].role == "compact"
    assert active[0].metadata["percent"] == 0
    assert active[0].metadata["indeterminate"] is True


def test_gateway_manual_compact_rejects_active_task_before_animation() -> None:
    for foreground_active, background_active in ((True, False), (False, True)):
        runtime = TuiRuntime(
            f"control-compact-active-{foreground_active}-{background_active}"
        )
        if background_active:
            runtime.update_background_activity(
                1,
                {"main_activity": {"phase": "waiting"}},
            )

        class Reconciler:
            def enqueue(self, _entry, *, on_persisted_before_dispatch=None) -> None:
                del on_persisted_before_dispatch
                raise AssertionError("active task must not persist manual compact")

        params = SimpleNamespace(media_importing=False,
            use_gateway=True,
            state_lock=threading.Lock(),
            is_running_ref=[foreground_active],
            running_request_id_ref=["gwreq-active" if foreground_active else ""],
            tui_runtime=runtime,
            control_operation_reconciler=Reconciler(),
        )

        assert tui_actions._tui_submit_control_operation(params, "/compact")
        snapshot = runtime.store.snapshot()
        assert all(block.role != "compact" for block in snapshot.active_blocks)
        assert all(block.role != "compact" for block in snapshot.stable_blocks)
        assert any(
            block.role == "system" and "当前任务仍在运行" in block.text
            for block in snapshot.stable_blocks
        )


def test_gateway_manual_compact_fast_terminal_cannot_overtake_start() -> None:
    runtime = TuiRuntime("control-compact-fast-terminal")

    class Reconciler:
        def enqueue_background(self, entry, on_persisted_before_dispatch=None) -> None:
            assert on_persisted_before_dispatch is not None
            on_persisted_before_dispatch(entry)
            runtime.publish_manual_compact_terminal(entry.message_id, succeeded=True)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        running_request_id_ref=[""],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(params, "/compact")
    snapshot = runtime.store.snapshot()
    assert snapshot.active_blocks == ()
    assert all(
        item.get("code") != "COMPACT_TERMINAL_WITHOUT_START"
        for item in snapshot.diagnostics
    )


def test_gateway_manual_compact_noop_closes_without_failure(tmp_path) -> None:
    runtime = TuiRuntime("control-compact-noop")
    stop_event = threading.Event()
    stop_event.set()
    params = SimpleNamespace(media_importing=False,
        agent=SimpleNamespace(),
        use_gateway=True,
        current_session_id="session-noop",
        paths=SimpleNamespace(root=tmp_path),
        stop_event=stop_event,
        tui_runtime=runtime,
        control_operation_reconciler=None,
    )
    reconciler = tui_actions._ensure_control_operation_reconciler(params)
    entry = SimpleNamespace(
        message_id="control-compact-noop",
        command_kind="compact",
    )
    runtime.publish_manual_compact_started(entry.message_id)

    reconciler.on_complete(
        entry,
        ConversationControlResult(
            "compact",
            True,
            "当前会话还没有可压缩的历史。",
        ),
    )

    snapshot = runtime.store.snapshot()
    assert snapshot.active_blocks == ()
    assert snapshot.status.compact_count == 0
    assert all(block.role != "compact" for block in snapshot.stable_blocks)
    assert any(
        block.role == "system" and "还没有可压缩的历史" in block.text
        for block in snapshot.stable_blocks
    )


def test_gateway_context_uses_current_tui_snapshot_without_control_request() -> None:
    runtime = TuiRuntime("control-context-local-snapshot")
    turn = runtime.begin_turn("gwreq-context")
    assert turn.write_context_usage(
        {
            "schema": "model_visible_context_usage.v1",
            "estimated": True,
            "context_window_tokens": 128_000,
            "compact_trigger_tokens": 115_200,
            "current_tokens": 42_100,
            "prompt_tokens": 8_700,
            "messages_tokens": 16_000,
            "runtime_guidance_tokens": 400,
            "tool_schema_tokens": 17_000,
            "protocol": "native",
        }
    )

    class Reconciler:
        def enqueue(self, _entry) -> None:
            raise AssertionError("/context must not create a second Gateway estimate")

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[True],
        running_request_id_ref=["gwreq-context"],
        tui_runtime=runtime,
        agent_navigation=None,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(params, "/context")
    snapshot = runtime.store.snapshot()
    assert snapshot.status.context_usage is not None
    reports = [block.text for block in snapshot.stable_blocks if block.role == "system"]
    assert len(reports) == 1
    assert "42,100 / 128,000 tokens（32.9%）" in reports[0]
    assert "对话与工具消息：16,000 tokens" in reports[0]


def test_gateway_memory_command_runs_outside_input_thread(monkeypatch) -> None:
    runtime = TuiRuntime("memory-command")
    targets: list[object] = []
    handled: list[object] = []
    invalidations: list[bool] = []

    class FakeThread:
        def __init__(self, *, target, name, daemon):
            assert name == "my-agent-tui-memory-command"
            assert daemon is True
            targets.append(target)

        def start(self) -> None:
            return None

    monkeypatch.setattr(tui_actions.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        tui_actions,
        "_handle_command_params",
        lambda _params, text: ("command", text),
    )
    monkeypatch.setattr(
        tui_actions,
        "_tui_handle_command",
        lambda *, params: handled.append(params) or True,
    )
    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        agent=SimpleNamespace(gateway_client_only=True),
        tui_runtime=runtime,
    )
    event = SimpleNamespace(
        app=SimpleNamespace(invalidate=lambda: invalidations.append(True)),
    )

    assert tui_actions._tui_submit_gateway_memory_command(
        event,
        params,
        "/remember 不阻塞输入",
    )
    assert handled == []
    assert "正在保存记忆" in runtime.notice()

    targets[0]()

    assert handled == [("command", "/remember 不阻塞输入")]
    assert invalidations == [True]


def test_gateway_stop_is_not_sent_before_exact_turn_is_bound() -> None:
    runtime = TuiRuntime("control-submitting")

    class Reconciler:
        def enqueue(self, _entry) -> None:
            raise AssertionError("an unbound stop must not be persisted or sent")

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[True],
        running_request_id_ref=[""],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(params, "/interrupt")
    assert "当前没有可精确绑定的运行回合" in runtime.notice()


# LLM: 无前台时保留后台查找语义，不能借用其它回合。
# 函数用途: 检验无前台的停止仍走原控制投递。
def test_gateway_stop_without_foreground_turn_targets_background_task() -> None:
    runtime = TuiRuntime("control-background-task")
    captured: list[object] = []

    # LLM: 只实现调用方需要的非阻塞接纳接口。
    # 类用途: 收集停止控制消息。
    class Reconciler:
        # LLM: 不产生业务完成回执。
        # 函数用途: 记录停止提交。
        def enqueue_background(self, entry, _on_persisted) -> None:
            captured.append(entry)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        running_request_id_ref=[""],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(params, "/stop")
    assert len(captured) == 1
    assert captured[0].command_kind == "stop"
    assert captured[0].expected_turn_id == ""


# LLM: 只读查询不应出现修改成功提示。
# 函数用途: 检验异步接纳仍保持只读提示语义。
def test_gateway_status_does_not_show_mutating_confirmation_notice() -> None:
    runtime = TuiRuntime("control-status-no-confirmation")
    captured: list[object] = []

    # LLM: 同生产非阻塞接口，不假造完成通知。
    # 类用途: 捕获状态查询提交。
    class Reconciler:
        # LLM: 仅记录调用，不修改 runtime notice。
        # 函数用途: 接纳只读状态查询。
        def enqueue_background(self, entry) -> None:
            captured.append(entry)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[False],
        running_request_id_ref=[""],
        tui_runtime=runtime,
        control_operation_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_control_operation(params, "/status")
    assert len(captured) == 1
    assert captured[0].command_kind == "status"
    assert runtime.notice() == ""


def test_gateway_stop_completion_is_stable_transcript_feedback(tmp_path) -> None:
    runtime = TuiRuntime("control-stop-stable-feedback")
    stop_event = threading.Event()
    stop_event.set()
    params = SimpleNamespace(media_importing=False,
        agent=SimpleNamespace(),
        use_gateway=True,
        current_session_id="session-stop",
        paths=SimpleNamespace(root=tmp_path),
        stop_event=stop_event,
        tui_runtime=runtime,
        control_operation_reconciler=None,
    )
    reconciler = tui_actions._ensure_control_operation_reconciler(params)
    entry = SimpleNamespace(message_id="control-stop-one", command_kind="stop")

    reconciler.on_complete(
        entry,
        ConversationControlResult(
            "stop",
            True,
            "停止请求已接收，正在收口。",
        ),
    )

    assert any(
        block.role == "system" and "停止请求已接收" in block.text
        for block in runtime.store.snapshot().stable_blocks
    )


@pytest.mark.parametrize("foreground", [True, False])
def test_running_gateway_submit_uses_active_turn_receipt_instead_of_job_queue(foreground) -> None:
    runtime = TuiRuntime("active-turn-submit")
    target = "gwreq-active-submit" if foreground else "goal-task-background"
    _publish_execution(runtime, target, kind="request" if foreground else "task")
    if not foreground:
        runtime.update_background_activity(1, {"main_activity": {"task_id": target, "phase": "running"}})
    captured: dict[str, object] = {}

    class Agent:
        def request_active_turn_input(self, *_args, **_kwargs):
            raise AssertionError("transport belongs to the reconciler")

    class Reconciler:
        def enqueue(self, entry) -> None:
            captured["entry"] = entry

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[foreground],
        running_request_id_ref=["gwreq-active-submit"],
        runtime_inject=["遵守项目规则"],
        prompt_files=["spec.md"],
        args=SimpleNamespace(no_save=True, resume_context=True),
        agent=Agent(),
        current_session_id="session-active",
        tui_runtime=runtime,
        stop_event=threading.Event(),
        active_input_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_active_turn_input(
        params,
        "继续原任务并改成 JSON",
        display_text="继续原任务并改成 JSON",
    ) is True
    snapshot = runtime.store.snapshot()
    assert [item.text for item in snapshot.pending_steers] == ["继续原任务并改成 JSON"]
    entry = captured["entry"]
    assert entry.text == "继续原任务并改成 JSON"
    assert entry.message_id.startswith("steer-")
    assert entry.expected_turn_id == target
    options = entry.execution_options
    assert options.inject == ("遵守项目规则",)
    assert options.cli_chat_style is True
    payload = options.to_payload()
    assert payload["inject"] == ["遵守项目规则", CHAT_RESPONSE_STYLE_INJECT]
    assert payload["client_capabilities"]["cli_chat_style"] is True
    assert type(options).from_payload(payload) == options
    assert entry.execution_options.prompt_files == ("spec.md",)
    assert entry.execution_options.save is False
    assert entry.execution_options.resume_context is True
    assert entry.execution_options.tool_approval is True
    assert entry.execution_options.rich_transcript is True


def test_display_activity_cannot_replace_execution_binding() -> None:
    runtime = TuiRuntime("background-input-target")
    _publish_execution(runtime, "real-task", kind="task")
    runtime.update_background_activity(1, {"main_activity": {"task_id": "goal-task", "phase": "running"}})
    assert runtime.execution_target()["turn_id"] == "real-task"
    runtime.update_background_activity(0, {"main_activity": {"task_id": "goal-task", "phase": "done"}})
    assert runtime.execution_target()["turn_id"] == "real-task"
    runtime.publish_execution_target(None)
    assert runtime.execution_target() is None


def test_child_input_stays_queued_until_exact_provider_consumption(monkeypatch) -> None:
    runtime = TuiRuntime("child-input-queued")
    submitted: list[dict[str, object]] = []

    class Agent:
        def request_agent_guidance(self, session_id, **kwargs):
            submitted.append({"session_id": session_id, **kwargs})
            return {
                "ok": True,
                "delivery": "queued",
                "status": "pending",
                "operation_id": kwargs["message_id"],
            }

    invalidations: list[bool] = []
    app = SimpleNamespace(invalidate=lambda: invalidations.append(True))
    params = SimpleNamespace(media_importing=False,
        agent=Agent(),
        current_session_id="session-child-input",
        stop_event=threading.Event(),
        tui_runtime=runtime,
        agent_navigation=None,
    )
    monkeypatch.setattr(
        tui_actions.threading.Thread,
        "start",
        lambda worker: worker.run(),
    )

    for text in ("第一条用户插话", "第二条用户插话"):
        tui_actions._tui_submit_agent_input(
            SimpleNamespace(app=app),
            params,
            run_id="child-a",
            text=text,
            display_text=text,
        )

    pending = runtime.store.snapshot()
    assert [item.text for item in pending.pending_steers] == [
        "第一条用户插话",
        "第二条用户插话",
    ]
    assert not [block for block in pending.stable_blocks if block.role == "user"]
    assert runtime.notice() == "已排队给当前子代理：第二条用户插话"
    assert [item["message"] for item in submitted] == [
        "第一条用户插话",
        "第二条用户插话",
    ]

    message_ids = [str(item["message_id"]) for item in submitted]
    request_id = "bg-agent:child-a:attempt-a"
    assert runtime.publish_background_transcript_events(
        [
            {
                "schema": "background_transcript_event.v1",
                "seq": 1,
                "task_id": "child-a",
                "request_id": request_id,
                "kind": "active_turn_input_consumed",
                "phase": "completed",
                "block_id": f"{request_id}:active-input:1",
                "payload": {"client_message_ids": message_ids},
            }
        ]
    ) == 1
    consumed = runtime.store.snapshot()
    assert consumed.pending_steers == ()
    assert [block.text for block in consumed.stable_blocks if block.role == "user"] == [
        "第一条用户插话",
        "第二条用户插话",
    ]
    assert invalidations


def test_reattached_child_replays_consumed_user_message_without_local_pending() -> None:
    runtime = TuiRuntime("child-input-replay")
    request_id = "bg-agent:child-a:attempt-a"

    assert runtime.publish_background_transcript_events(
        [
            {
                "schema": "background_transcript_event.v1",
                "seq": 1,
                "task_id": "child-a",
                "request_id": request_id,
                "kind": "active_turn_input_consumed",
                "phase": "completed",
                "block_id": f"{request_id}:active-input:1",
                "payload": {
                    "client_message_ids": ["agent-steer-replay"],
                    "messages": [
                        {
                            "message_id": "agent-steer-replay",
                            "text": "至少读取两个核心源码文件。",
                            "truncated": False,
                        }
                    ],
                },
            }
        ]
    ) == 1

    snapshot = runtime.store.snapshot()
    assert snapshot.pending_steers == ()
    assert [block.text for block in snapshot.stable_blocks if block.role == "user"] == [
        "至少读取两个核心源码文件。"
    ]


def test_active_input_outbox_v1_migration_records_tui_execution_defaults() -> None:
    from agent_py_agent.cli.chat_parts.tui_input_delivery import (
        TuiActiveInputOutboxEntry,
    )

    entry = TuiActiveInputOutboxEntry.from_dict(
        {
            "message_id": "steer-legacy",
            "expected_turn_id": "gwreq-active",
            "text": "旧等待消息",
            "display_text": "旧等待消息",
        }
    )

    assert entry.options_migrated_from_v1 is True
    assert entry.execution_options.save is True
    assert entry.execution_options.tool_approval is True
    assert entry.execution_options.rich_transcript is True
    assert entry.to_dict()["options_migration"] == "v1_tui_defaults"


@pytest.mark.parametrize("known_request_id", ["", "gwreq-original"])
def test_legacy_outbox_restart_keeps_literal_inject_order_and_exact_ingress(tmp_path, monkeypatch, known_request_id):
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        ActiveTurnInputResult,
    )
    from agent_py_agent.cli.chat_parts.tui_input_delivery import (
        TuiActiveInputReconciler,
        tui_active_input_outbox_path,
    )
    from agent_py_agent.cli.chat_parts.tui_worker import _worker_turn_inject

    session_id = "legacy-active-session"
    outbox = tui_active_input_outbox_path(tmp_path, session_id)
    outbox.parent.mkdir(parents=True)
    literal_inject = ["第一条用户注入", CHAT_RESPONSE_STYLE_INJECT, "第二条用户注入"]
    original_options = {
        "inject": literal_inject, "prompt_files": ["original.md"], "input_media": [], "save": False,
        "include_prompt": False, "resume_context": True,
        "client_capabilities": {"tool_approval": True, "rich_transcript": True},
    }
    outbox.write_text(json.dumps({
        "schema_version": "tui_active_input_outbox.v2",
        "entries": {"steer-old": {
            "message_id": "steer-old", "expected_turn_id": "gwreq-original-turn",
            "expected_execution": None, "text": "旧补充原文", "display_text": "旧补充原文",
            "execution_options": original_options, "request_id": known_request_id,
            "attempts": 2, "next_attempt_at": 0,
        }},
    }, ensure_ascii=False), encoding="utf-8")
    calls = []

    class Agent:
        def request_active_turn_input(self, session, **kwargs):
            calls.append(("POST", session, kwargs))
            return ActiveTurnInputResult(ActiveTurnInputDelivery.QUEUED, request_id="gwreq-original")

        def request_active_turn_input_status(self, request_id):
            calls.append(("GET", request_id))
            return ActiveTurnInputResult(ActiveTurnInputDelivery.QUEUED, request_id=request_id)

    # 驱动真实恢复和单条对账，避免后台线程时序影响测试。
    monkeypatch.setattr(TuiActiveInputReconciler, "_ensure_worker_started", lambda self: None)
    params = SimpleNamespace(
        agent=Agent(), tui_runtime=TuiRuntime(session_id), current_session_id=session_id,
        paths=SimpleNamespace(root=tmp_path), stop_event=threading.Event(),
        jobs=Queue(), pending_jobs_ref_for_enqueue=[0], state_lock=threading.Lock(),
        runtime_inject=["重启后的选项"], prompt_files=["other.md"], args=SimpleNamespace(),
    )
    reconciler = tui_actions._ensure_active_input_reconciler(params)
    entry, = reconciler._read_entries().values()
    assert entry.execution_options.inject == tuple(literal_inject)
    assert entry.execution_options.cli_chat_style is False
    assert entry.execution_options.to_payload() == original_options
    assert not entry.options_migrated_from_v1

    reconciler._reconcile_one(entry)

    if known_request_id:
        assert calls == [("GET", known_request_id)]
    else:
        assert calls == [("POST", session_id, {
            "message": "旧补充原文", "message_id": "steer-old", "expected_turn_id": "gwreq-original-turn",
            "execution_options": entry.execution_options,
        })]
    job = params.jobs.get_nowait()
    assert params.jobs.empty() and reconciler._read_entries() == {}
    assert job.gateway_request_id == "gwreq-original"
    assert job.inject_complete and not job.cli_chat_style
    assert job.inject == literal_inject and job.prompt_files == ["original.md"]
    assert _worker_turn_inject(
        SimpleNamespace(use_gateway=False, build_history_context=lambda: ""), job,
    ) == literal_inject


def test_unknown_active_turn_delivery_keeps_receipt_and_starts_same_id_reconciliation(
) -> None:
    runtime = TuiRuntime("active-turn-unknown")
    _publish_execution(runtime, "gwreq-active-unknown")
    persisted: dict[str, object] = {}

    class Agent:
        def request_active_turn_input(self, *_args, **_kwargs):
            raise AssertionError("transport belongs to the reconciler")

    class Reconciler:
        def enqueue(self, entry) -> None:
            persisted["entry"] = entry
    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[True],
        running_request_id_ref=["gwreq-active-unknown"],
        runtime_inject=["原始注入"],
        prompt_files=["original.md"],
        args=SimpleNamespace(no_save=True, resume_context=True),
        agent=Agent(),
        current_session_id="session-active",
        tui_runtime=runtime,
        stop_event=threading.Event(),
        active_input_reconciler=Reconciler(),
    )

    assert tui_actions._tui_submit_active_turn_input(
        params,
        "网络慢时不能重复排队",
        display_text="网络慢时不能重复排队",
    ) is True
    pending = runtime.store.snapshot().pending_steers
    assert len(pending) == 1
    entry = persisted["entry"]
    assert entry.message_id == pending[0].message_id
    assert entry.expected_turn_id == "gwreq-active-unknown"


@pytest.mark.parametrize("broken_tail", [None, "missing", "wrong"], ids=["typed", "missing-tail", "wrong-tail"])
def test_reconciliation_queues_once_only_after_explicit_rejection(monkeypatch, tmp_path, broken_tail) -> None:
    from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        ActiveTurnInputResult,
    )

    runtime = TuiRuntime("active-turn-rejected")
    _publish_execution(runtime, "gwreq-ended")
    jobs: Queue[ChatJob] = Queue()

    class Agent:
        def request_active_turn_input(self, *_args, **_kwargs):
            return ActiveTurnInputResult(ActiveTurnInputDelivery.REJECTED)

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[True],
        running_request_id_ref=["gwreq-ended"],
        pending_jobs_ref_for_enqueue=[0],
        runtime_inject=["原始注入"],
        prompt_files=["original.md"],
        args=SimpleNamespace(no_save=True, resume_context=True),
        jobs=jobs,
        tui_runtime=runtime,
        current_session_id="session-active",
        stop_event=threading.Event(),
        agent=Agent(),
        paths=SimpleNamespace(root=tmp_path),
        active_input_reconciler=None,
    )
    monkeypatch.setattr(tui_actions, "ACTIVE_TURN_RETRY_INITIAL_SECONDS", 0.05)

    raw_inject = [] if broken_tail == "missing" else ["原始注入"]
    options = None
    if broken_tail is not None:
        if broken_tail == "wrong":
            raw_inject.append("另一条用户注入")
        payload = GatewayAskExecutionOptions(
            inject=tuple(raw_inject), prompt_files=("original.md",), save=False,
            resume_context=True, tool_approval=True, rich_transcript=True,
        ).to_payload()
        payload["client_capabilities"]["cli_chat_style"] = True
        options = GatewayAskExecutionOptions.from_payload(payload)
        assert options.cli_chat_style and not options.cli_chat_style_projection_valid
        assert options.inject == tuple(raw_inject) and options.to_payload() == payload
    assert tui_actions._tui_submit_active_turn_input(
        params,
        "原回合结束后排队",
        display_text="原回合结束后排队",
        execution_options=options,
    )
    deadline = time.time() + 2.0
    while jobs.empty() and time.time() < deadline:
        time.sleep(0.01)

    assert runtime.store.snapshot().pending_steers == ()
    assert jobs.qsize() == 1
    queued_job = jobs.get_nowait()
    assert queued_job.user == "原回合结束后排队"
    from agent_py_agent.cli.chat_parts.tui_worker import _worker_turn_inject

    assert queued_job.inject == raw_inject
    if broken_tail is None:
        assert queued_job.cli_chat_style is True
    assert queued_job.inject_complete is True
    expected_inject = raw_inject if broken_tail is not None else [*raw_inject, CHAT_RESPONSE_STYLE_INJECT]
    assert _worker_turn_inject(
        SimpleNamespace(use_gateway=False, build_history_context=lambda: ""), queued_job,
    ) == expected_inject
    assert queued_job.prompt_files == ["original.md"]
    assert queued_job.save is False
    assert queued_job.resume_context is True
    assert queued_job.tool_approval is True
    assert queued_job.rich_transcript is True
    assert params.pending_jobs_ref_for_enqueue == [1]
    params.stop_event.set()


@pytest.mark.parametrize("outcome", ["completed", "failed", "interrupted"])
@pytest.mark.parametrize("timing,expected", [
    ({"duration_seconds": 6.0, "started_at": 100.0, "ended_at": 106.0},
     {"duration_seconds": 6.0, "started_at": 100.0, "ended_at": 106.0}),
    ({"duration_seconds": None, "started_at": 100.0, "ended_at": 106.0},
     {"started_at": 100.0, "ended_at": 106.0}),
    ({"duration_seconds": 0.0}, {"duration_seconds": 0.0}),
    ({"duration_seconds": None, "started_at": None, "ended_at": None}, None),
    ({}, None),
])
def test_gateway_outcome_preserves_structured_timing(outcome, timing, expected) -> None:
    from agent_py_agent.cli.chat_parts.tui_worker_paths import _gateway_outcome

    response = {"ok": outcome != "failed", "response": "处理结果", **timing}
    if outcome == "failed":
        response["user_error"] = "请求失败"
    elif outcome == "interrupted":
        response.update(status="interrupted", error_code="INTERRUPTED")
    ctx = SimpleNamespace(job=SimpleNamespace(show_prompt=False),
        cfg=SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0]))

    _text, _recorded, summary = _gateway_outcome(ctx, response)

    assert summary.gateway_timing == expected


@pytest.mark.parametrize("gateway_timing", [
    {"duration_seconds": 6.0},
    {"started_at": 100.0, "ended_at": 106.0},
])
def test_gateway_queued_active_input_attaches_exact_next_turn_without_resubmit(
    monkeypatch,
    tmp_path,
    gateway_timing,
) -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        ActiveTurnInputResult,
    )
    from agent_py_agent.cli.chat_parts.tui_block_renderer import fragments_text, render_tui_snapshot
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiTurnSummary
    from agent_py_agent.cli.chat_parts.tui_worker_paths import _gateway_outcome

    runtime = TuiRuntime("active-turn-server-queued")
    runtime.enqueue_prompt("gwreq-ending", "上一轮", queued=False)
    runtime.begin_turn("gwreq-ending")
    _publish_execution(runtime, "gwreq-ending")
    jobs: Queue[ChatJob] = Queue()

    class Agent:
        def request_active_turn_input(self, *_args, **_kwargs):
            return ActiveTurnInputResult(
                ActiveTurnInputDelivery.QUEUED,
                request_id="gwreq-next-turn",
                disposition="queued",
            )

    params = SimpleNamespace(media_importing=False,
        use_gateway=True,
        state_lock=threading.Lock(),
        is_running_ref=[True],
        running_request_id_ref=["gwreq-ending"],
        pending_jobs_ref_for_enqueue=[0],
        runtime_inject=[],
        prompt_files=[],
        args=SimpleNamespace(no_save=False, resume_context=None),
        jobs=jobs,
        tui_runtime=runtime,
        current_session_id="session-next-turn",
        stop_event=threading.Event(),
        agent=Agent(),
        paths=SimpleNamespace(root=tmp_path),
        active_input_reconciler=None,
    )
    monkeypatch.setattr(tui_actions, "ACTIVE_TURN_RETRY_INITIAL_SECONDS", 0.05)

    assert tui_actions._tui_submit_active_turn_input(
        params,
        "当前回合来不及就直接进入下一回合",
        display_text="当前回合来不及就直接进入下一回合",
    )
    deadline = time.time() + 2.0
    while jobs.empty() and time.time() < deadline:
        time.sleep(0.01)

    assert jobs.qsize() == 1
    queued_job = jobs.get_nowait()
    assert queued_job.request_id == "gwreq-next-turn"
    assert queued_job.gateway_request_id == "gwreq-next-turn"
    assert queued_job.client_message_id.startswith("steer-")
    assert queued_job.inject_complete is True
    assert runtime.store.snapshot().pending_steers == ()
    assert params.pending_jobs_ref_for_enqueue == [1]
    params.stop_event.set()

    # 接回任务只观察 Gateway；不伪造本地接受时间，完成必须使用服务端计时。
    assert queued_job.request_id not in runtime.completions.clocks
    runtime.complete_turn("gwreq-ending", TuiTurnSummary(response_text="上一轮完成"))
    runtime.begin_turn(queued_job.request_id)
    ctx = SimpleNamespace(job=queued_job,
        cfg=SimpleNamespace(state_lock=params.state_lock, last_token_estimate_ref=[0], tui_runtime=runtime))
    _text, _recorded, summary = _gateway_outcome(ctx, {"ok": True, "response": "下一轮完成", **gateway_timing})
    runtime.complete_turn(queued_job.request_id, summary)
    snapshot = runtime.store.snapshot()
    assert snapshot.status.completion["elapsed_seconds"] == 6.0
    assert snapshot.status.completion["source"] == "gateway"
    frame = render_tui_snapshot(snapshot, TuiRenderContext(width=180))
    transcript = "\n".join(fragments_text(line) for line in frame.transcript_lines)
    assert transcript.count("✻ Worked for 6s") == 1
    assert "Worked for 未知" not in transcript


# 类用途: 提交时只拿到入口编号（结果未知），状态查询给出“最终未确认”的假 Gateway 客户端，并记录查询次数。
class _UnconfirmedGatewayAgent:
    def __init__(self) -> None:
        self.status_calls: list[str] = []

    # 函数用途: 首次提交只返回稳定入口编号，投递结果未知。
    def request_active_turn_input(self, *_args, **_kwargs):
        from agent_py_agent.cli.chat_client_context import (
            ActiveTurnInputDelivery,
            ActiveTurnInputResult,
        )

        return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN, request_id="gwreq-msg-unconfirmed",
                                     disposition="active_turn_input")

    # 函数用途: 状态查询返回服务端 terminal_unknown 解出的最终未确认。
    def request_active_turn_input_status(self, request_id):
        from agent_py_agent.cli.chat_client_context import (
            ActiveTurnInputDelivery,
            ActiveTurnInputResult,
        )

        self.status_calls.append(request_id)
        return ActiveTurnInputResult(ActiveTurnInputDelivery.UNCONFIRMED, request_id=request_id,
                                     disposition="active_turn_input")


# 函数用途: 组一份主回合运行中的 TUI 按键参数，供活动回合插话对账测试使用。
def _running_turn_params(agent, runtime: TuiRuntime, jobs: Queue, root) -> SimpleNamespace:
    _publish_execution(runtime, "gwreq-active")
    return SimpleNamespace(media_importing=False, use_gateway=True, state_lock=threading.Lock(),
                           is_running_ref=[True], running_request_id_ref=["gwreq-active"],
                           pending_jobs_ref_for_enqueue=[0], runtime_inject=[], prompt_files=[],
                           args=SimpleNamespace(no_save=False, resume_context=None), jobs=jobs,
                           tui_runtime=runtime, current_session_id="session-unconfirmed",
                           stop_event=threading.Event(), agent=agent, paths=SimpleNamespace(root=root),
                           active_input_reconciler=None)


def test_terminal_unknown_active_input_stops_polling_and_shows_final_state(
    monkeypatch,
    tmp_path,
) -> None:
    from agent_py_agent.cli.chat_parts.tui_input_delivery import tui_active_input_outbox_path

    runtime, jobs, agent = TuiRuntime("active-turn-unconfirmed"), Queue(), _UnconfirmedGatewayAgent()
    params = _running_turn_params(agent, runtime, jobs, tmp_path)
    monkeypatch.setattr(tui_actions, "ACTIVE_TURN_RETRY_INITIAL_SECONDS", 0.05)

    text = "这条插话最后没有得到模型确认"
    assert tui_actions._tui_submit_active_turn_input(params, text, display_text=text)
    deadline = time.time() + 3.0
    while runtime.store.snapshot().pending_steers and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.4)  # 终态之后不能再查询

    system = [block.text for block in runtime.store.snapshot().stable_blocks if block.role == "system"]
    assert runtime.store.snapshot().pending_steers == ()
    assert any("未获模型确认" in line and "不会自动重发" in line for line in system)
    assert agent.status_calls == ["gwreq-msg-unconfirmed"]
    outbox = json.loads(tui_active_input_outbox_path(tmp_path, "session-unconfirmed").read_text(encoding="utf-8"))
    assert outbox["entries"] == {}
    assert jobs.empty() and params.pending_jobs_ref_for_enqueue == [0]  # 不排队、不重发
    params.stop_event.set()


def test_ctrl_c_with_transcript_selection_copies_before_interrupt(monkeypatch) -> None:
    copied: list[str] = []
    runtime = TuiRuntime("selection-copy")
    app = SimpleNamespace(invalidate=lambda: None)
    params = SimpleNamespace(media_importing=False,
        input_area=TextArea(multiline=True),
        transcript_area=SimpleNamespace(selected_text=lambda: "selected output"),
        tui_runtime=runtime,
    )
    monkeypatch.setattr(
        tui_keybindings,
        "_write_selection_clipboard",
        lambda _application, text, *, notify: (copied.append(text), notify("正在复制…")),
    )

    tui_keybindings._handle_ctrl_c_keybinding(SimpleNamespace(app=app), params)

    assert copied == ["selected output"]
    assert runtime.notice() == "正在复制…"


def test_ctrl_c_copies_input_selection_without_clearing_highlight(monkeypatch) -> None:
    copied: list[str] = []
    runtime = TuiRuntime("input-selection-copy")
    input_area = TextArea(multiline=True)
    input_area.text = "复制中文正文"
    input_area.buffer.cursor_position = 0
    input_area.buffer.start_selection()
    input_area.buffer.cursor_position = 4
    app = SimpleNamespace(invalidate=lambda: None)
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        transcript_area=SimpleNamespace(selected_text=lambda: "transcript"),
        tui_runtime=runtime,
    )
    monkeypatch.setattr(
        tui_keybindings,
        "_write_selection_clipboard",
        lambda _application, text, *, notify: (copied.append(text), notify("正在复制…")),
    )

    tui_keybindings._handle_ctrl_c_keybinding(SimpleNamespace(app=app), params)

    assert copied == ["复制中文"]
    assert input_area.buffer.selection_state is not None
    assert runtime.notice() == "正在复制…"


def test_ctrl_t_toggles_todo_view_without_editing_input() -> None:
    redraws: list[bool] = []
    interaction = TuiInteractionState()
    input_area = TextArea(multiline=True)
    input_area.text = "保留当前输入"
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        interaction_state=interaction,
        exit_armed_at_ref=[1.0],
        eof_armed_at_ref=[1.0],
        escape_armed_at_ref=[1.0],
        escape_armed_text_ref=["保留当前输入"],
    )
    event = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: redraws.append(True)))

    tui_keybindings._handle_ctrl_t_keybinding(event, params)

    assert interaction.snapshot().todos_expanded is True
    assert input_area.text == "保留当前输入"
    assert params.exit_armed_at_ref == [0.0]
    assert params.eof_armed_at_ref == [0.0]
    assert params.escape_armed_at_ref == [0.0]
    assert params.escape_armed_text_ref == [""]
    assert redraws == [True]


def test_ctrl_o_freezes_current_child_runtime_instead_of_root() -> None:
    root = TuiRuntime("ctrl-o-root")
    root.enqueue_prompt("root-prompt", "主代理正文", queued=False)
    navigation = TuiAgentNavigationState(root)
    navigation.update_rows(
        "",
        [
            {
                "run_id": "child-a",
                "parent_run_id": "",
                "name": "worker-a",
                "status": "RUNNING",
                "description": "短标题",
            }
        ],
    )
    navigation.move_selection(1)
    navigation.enter_selected()
    navigation.apply_agent_view(
        "child-a",
        {
            "ok": True,
            "agent": {
                "run_id": "child-a",
                "parent_run_id": "",
                "name": "worker-a",
                "status": "RUNNING",
                "description": "短标题",
                "goal": "子代理完整派工正文",
            },
            "terminal": False,
            "children": [],
            "task_progress_items": [],
            "transcript_events": [],
            "event_cursor": 0,
            "final_response": "",
        },
    )
    transcript_state = TuiTranscriptModeState()
    focused: list[object] = []
    transcript_area = make_tui_transcript_view(
        navigation.active_runtime().store,
        lambda width: TuiRenderContext(width=width),
        transcript_state=transcript_state,
    )
    params = SimpleNamespace(media_importing=False,
        tui_runtime=root,
        agent_navigation=navigation,
        transcript_state=transcript_state,
        transcript_area=transcript_area,
    )
    event = SimpleNamespace(
        app=SimpleNamespace(
            layout=SimpleNamespace(focus=lambda target: focused.append(target)),
            invalidate=lambda: None,
        )
    )

    tui_keybindings._handle_ctrl_o_keybinding(event, params)

    frozen = transcript_state.snapshot_for_render(root.store.snapshot())
    assert transcript_state.snapshot().active is True
    assert any(
        block.role == "user" and block.text == "子代理完整派工正文"
        for block in frozen.stable_blocks
    )
    assert all("主代理正文" not in block.text for block in frozen.stable_blocks)
    assert transcript_area.modal_control.is_following() is False
    assert focused == [transcript_area.modal_window]


# LLM: 调用真实鼠标模式处理器，验证两个方向的通知保留旧前缀并提示兼容键；输入和会话不能被切换动作改写。
# 函数用途: 核对模式切换、反馈和原输入保护。
def test_f6_toggles_native_copy_and_tui_mouse_without_touching_input() -> None:
    redraws: list[bool] = []
    interaction = TuiInteractionState()
    runtime = TuiRuntime("mouse-mode")
    input_area = TextArea(multiline=True)
    input_area.text = "保留输入"
    params = SimpleNamespace(media_importing=False,
        input_area=input_area,
        interaction_state=interaction,
        tui_runtime=runtime,
        agent_navigation=None,
        exit_armed_at_ref=[1.0],
        eof_armed_at_ref=[1.0],
        escape_armed_at_ref=[1.0],
        escape_armed_text_ref=["保留输入"],
    )
    event = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: redraws.append(True)))

    tui_keybindings._handle_f6_mouse_keybinding(event, params)

    assert interaction.snapshot().mouse_capture_enabled is False
    assert "原生复制模式：终端拖选/右键；历史用 PgUp/Ctrl+Home，F6 恢复滚轮" in runtime.notice()
    assert "Shift+F6" in runtime.notice() and "Esc+M" in runtime.notice()
    assert input_area.text == "保留输入"
    assert params.exit_armed_at_ref == [0.0]
    assert redraws == [True]

    tui_keybindings._handle_f6_mouse_keybinding(event, params)

    assert interaction.snapshot().mouse_capture_enabled is True
    assert "滚轮模式：滚轮浏览，拖选松手/右键复制；F6 切原生复制" in runtime.notice()
    assert "Shift+F6" in runtime.notice() and "Esc+M" in runtime.notice()
    assert input_area.text == "保留输入"
    assert redraws == [True, True]


# LLM: 查真实快捷键表并包装而不替换模式处理器，证明三个入口都执行同一切换且不修改输入。
# 函数用途: 回归 F6、macOS Shift+F6 的 F14 和 Esc+M 的双向切换。
@pytest.mark.parametrize("keys", [("f6",), ("f14",), ("escape", "m")])
def test_native_mode_alias_bindings_share_toggle_handler(monkeypatch, keys) -> None:
    runtime = TuiRuntime("mouse-mode-alias")
    input_area = TextArea(text="保留输入", multiline=True)
    params = SimpleNamespace(input_area=input_area, transcript_area=None, use_gateway=False,
                             interaction_state=TuiInteractionState(), tui_runtime=runtime, agent_navigation=None,
                             exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
                             escape_armed_at_ref=[0.0], escape_armed_text_ref=[""])
    handler = MagicMock(wraps=tui_keybindings._handle_f6_mouse_keybinding)
    monkeypatch.setattr(tui_keybindings, "_handle_f6_mouse_keybinding", handler)
    bindings = tui_keybindings._tui_create_keybindings(params).get_bindings_for_keys(keys)
    assert len(bindings) == 1, f"兼容按键未绑定到统一入口：{keys}"
    event = SimpleNamespace(app=SimpleNamespace(invalidate=MagicMock()))
    for enabled in (False, True):
        bindings[0].handler(event)
        assert params.interaction_state.snapshot().mouse_capture_enabled is enabled
        assert input_area.text == "保留输入"
    assert handler.call_count == 2
    handler.assert_called_with(event, params)
    assert event.app.invalidate.call_count == 2


# LLM: 通过真实 parser、Application 与鼠标 filter 观察终端字节；同时覆盖帮助的 Esc 优先级，不模拟物理键或系统拦截。
# 函数用途: 验证三种终端序列在聊天与帮助中都能切换，不吞草稿或提交请求。
@pytest.mark.parametrize("help_open", [False, True], ids=["chat", "help"])
@pytest.mark.parametrize("sequence", [b"\x1b[17~", b"\x1b[26~", b"\x1bm"], ids=["F6", "Shift-F6-F14", "Esc-M"])
def test_native_mode_terminal_sequences_toggle_mouse_filter(tmp_path, monkeypatch, sequence, help_open) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from agent_py_agent.cli.chat_parts import rendering
    from agent_py_agent.cli.chat_parts.tui_ui_setup import make_tui_app
    from agent_py_agent.tests.test_tui_decision_menu import visible, wait_app
    from agent_py_agent.tests.test_tui_prompt_toolkit_pipe import _app_params

    monkeypatch.setattr(rendering, "_TUI_OUTPUT_SINK", rendering._TUI_OUTPUT_SINK)

    # LLM: 按状态而非固定睡眠等待，每个终端序列都跑完整 parser/filter 往返并等待 Application 退出。
    # 函数用途: 执行保留草稿的实际输入管道场景。
    async def scenario():
        runtime = TuiRuntime("mouse-mode-wire")
        params = _app_params(tmp_path, runtime)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app = make_tui_app(params)
            runner = asyncio.create_task(app.run_async())
            try:
                await wait_app(app, lambda: app.is_running and app.render_counter > 0, "原生模式测试首帧")
                draft = "" if help_open else "保留草稿"
                pipe.send_text("?" if help_open else draft)
                await wait_app(app, lambda: "F6 切换原生复制/滚轮" in visible(app) if help_open else
                               app.current_buffer.text == draft, "帮助打开或回读原始草稿")
                for enabled in (False, True):
                    pipe.send_bytes(sequence)
                    await wait_app(app, lambda: app.mouse_support() is enabled, "鼠标模式实际切换")
                    assert ("滚轮模式" if enabled else "原生复制模式") in runtime.notice()
                    assert app.current_buffer.text == draft
                    assert params.jobs.empty()
                if help_open:
                    assert "F6 切换原生复制/滚轮" in visible(app)
                    pipe.send_bytes(b"\x1b")
                    await wait_app(app, lambda: "F6 切换原生复制/滚轮" not in visible(app), "单独 Esc 仍关闭帮助")
            finally:
                app.exit()
                await runner

    asyncio.run(scenario())


# LLM: 读取真实帮助渲染结果而非常量；保留旧 F6 文案，兼容说明在宽窄布局都必须可发现。
# 函数用途: 回归帮助面板中两个替代按键的可见性。
@pytest.mark.parametrize("width", [60, 100, 180])
def test_native_mode_help_shows_terminal_fallbacks(width) -> None:
    from agent_py_agent.cli.chat_parts.tui_block_renderer import fragments_text, render_tui_snapshot

    frame = render_tui_snapshot(TuiRuntime("mouse-help").store.snapshot(), TuiRenderContext(width=width, help_open=True))
    text = fragments_text(frame.footer)
    assert "F6 切换原生复制/滚轮" in text
    assert "Shift+F6" in text and "Esc+M" in text


# LLM: 走真实 KeyProcessor 验证前缀消歧；只隔离原 Esc 取消副作用，模式切换仍调用真实处理器。
# 函数用途: 防止权限、历史、帮助和正文浏览中的单 Esc 抢走 Esc+M。
@pytest.mark.parametrize("registration,active,escape_handler", [
    ("_register_permission_bindings", "permission_active", "_cancel_permission"),
    ("_register_chat_bindings", "history_search_active", "_accept_history_search"),
    ("_register_help_bindings", "help_open", "_close_help"),
    ("_register_transcript_bindings", "transcript_navigation", "_exit_transcript_mode"),
    ("_register_transcript_bindings", "transcript_search_active", "_cancel_transcript_search"),
])
def test_native_mode_meta_prefix_does_not_dispatch_modal_escape(monkeypatch, registration, active, escape_handler) -> None:
    from prompt_toolkit.filters import Always, Condition, Never
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPress, KeyProcessor
    from prompt_toolkit.keys import Keys

    params = SimpleNamespace(input_area=TextArea(), interaction_state=TuiInteractionState(),
                             tui_runtime=TuiRuntime("mouse-modal"), agent_navigation=None,
                             exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
                             escape_armed_at_ref=[0.0], escape_armed_text_ref=[""])
    values = {name: Never() for name in tui_keybindings._TuiBindingFilters.__dataclass_fields__}
    values[active] = Always()
    filters = tui_keybindings._TuiBindingFilters(**values)
    escape_seen = asyncio.Event()
    cancelled = MagicMock(side_effect=lambda *_args: escape_seen.set())
    monkeypatch.setattr(tui_keybindings, escape_handler, cancelled)
    kb = KeyBindings()
    args = [kb, params, filters]
    if registration == "_register_chat_bindings":
        args.extend((Keys, Condition))
    elif registration == "_register_help_bindings":
        args.append(Condition)
    getattr(tui_keybindings, registration)(*args)
    kb.add("escape", "m")(lambda event: tui_keybindings._handle_f6_mouse_keybinding(event, params))

    # LLM: 在事件循环中运行原处理器以支持其前缀超时机制，不创建或调用真实审批客户端。
    # 函数用途: 验证组合键不误取消，单独 Esc 在消歧后仍派发原动作。
    async def scenario():
        processor = KeyProcessor(kb)
        for enabled in (False, True):
            processor.feed_multiple([KeyPress(Keys.Escape), KeyPress("m")])
            processor.process_keys()
            assert params.interaction_state.snapshot().mouse_capture_enabled is enabled
        cancelled.assert_not_called()
        processor.feed(KeyPress(Keys.Escape))
        processor.process_keys()
        await asyncio.wait_for(escape_seen.wait(), timeout=3.0)
        cancelled.assert_called_once()

    asyncio.run(scenario())


# LLM: 打开真实Goal浮层并使用Application的真实合并KeyProcessor；只隔离Goal HTTP读取和停止副作用，不替换按键注册。
# 函数用途: 验证Goal模态中鼠标快捷键不误停、不吞草稿，单Esc消歧后仍派发原动作。
@pytest.mark.parametrize('keys', [('f6',), ('f14',), ('escape', 'm')])
def test_wp15_goal_modal_mouse_keys_and_single_escape(monkeypatch, keys) -> None:
    from prompt_toolkit.application import Application, create_app_session
    from prompt_toolkit.application.current import set_app
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.key_binding.key_processor import KeyPress
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import FloatContainer, HSplit, Layout
    from prompt_toolkit.output import DummyOutput

    from agent_py_agent.cli.chat_parts import tui_goal_editor
    from agent_py_agent.tests.test_tui_decision_menu import wait_app

    stopped = MagicMock()
    monkeypatch.setattr(tui_keybindings, '_handle_escape_keybinding', stopped)
    monkeypatch.setattr(tui_goal_editor, '_request_goal', lambda *_args: {
        'ok': True, 'goal': {'revision': 1, 'objective': '保留Goal草稿'}})

    # LLM: 必须启动真实Application，否则is_done会让KeyProcessor跳过输入；异常时取消编辑协程并回收应用，不掩盖断言。
    # 函数用途: 运行带消歧超时的Goal键盘往返场景。
    async def scenario():
        params = SimpleNamespace(input_area=TextArea(text='保留聊天草稿'), transcript_area=None, use_gateway=False,
            interaction_state=TuiInteractionState(), tui_runtime=TuiRuntime('goal-mouse'),
            agent=object(), current_session_id='session', agent_navigation=SimpleNamespace(
                selected_goal=lambda: {'goal_id': 'goal-1'}, snapshot=lambda: SimpleNamespace(active_run_id='', active_name='主代理')),
            exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0], escape_armed_at_ref=[0.0], escape_armed_text_ref=[''])
        host = FloatContainer(content=HSplit([params.input_area]), floats=[])
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app = Application(layout=Layout(host), key_bindings=tui_keybindings._tui_create_keybindings(params))
            app._my_agent_model_float_container = host
            app.timeoutlen = 0.03
            with set_app(app):
                await wp15_goal_keys_in_app(app, params)

    # LLM: 真实运行事件循环后再输入；只检查原Esc动作派发，不把隔离后的停止spy当真实Goal生命周期结果。
    # 函数用途: 操作Goal模态并保证失败时完整回收编辑任务和Application。
    async def wp15_goal_keys_in_app(app, params):
        runner = asyncio.create_task(app.run_async())
        with set_app(app):
            await wait_app(app, lambda: app.is_running and app.render_counter > 0, '应用首帧')
            editor = asyncio.create_task(tui_goal_editor.open_goal_editor(app, params))
            try:
                # 合并键绑定按 (焦点窗口, 控件集) 缓存，且沿重绘后才登记的父级收集模态绑定；首帧前按键会把缺少模态 Esc 的
                # 绑定集缓存下来（CI 慢机上 F6 先于浮层首次重绘到达时稳定复现），所以还要等焦点窗口已登记父级。
                await wait_app(app, lambda: getattr(app, '_my_agent_goal_editor_open', False)
                               and app.current_buffer.text == '保留Goal草稿'
                               and app.layout.get_parent(app.layout.current_window) is not None, 'Goal编辑器就绪')
                processor = app.key_processor
                for enabled in (False, True):
                    codes = {'escape': Keys.Escape, 'f6': Keys.F6, 'f14': Keys.F14}
                    sequence = [KeyPress(codes.get(key, key)) for key in keys]
                    processor.feed_multiple(sequence)
                    processor.process_keys()
                    assert params.interaction_state.snapshot().mouse_capture_enabled is enabled
                    stopped.assert_not_called()
                    assert app.current_buffer.text == '保留Goal草稿'
                    assert params.input_area.text == '保留聊天草稿'
                processor.feed(KeyPress(Keys.Escape))
                processor.process_keys()
                stopped.assert_not_called()
                await wait_app(app, lambda: stopped.call_count == 1, '单Esc消歧后执行原动作')
            finally:
                editor.cancel()
                try:
                    await editor
                except asyncio.CancelledError:
                    pass
                app.exit()
                await runner

    asyncio.run(scenario())


def test_input_mouse_up_auto_copies_settled_selection() -> None:
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    from agent_py_agent.cli.chat_parts.tui_ui_setup import _install_input_copy_on_select

    buffer = Buffer()
    buffer.text = "鼠标复制"
    buffer.cursor_position = 0
    buffer.start_selection()
    buffer.cursor_position = len(buffer.text)
    calls: list[object] = []
    control = SimpleNamespace(mouse_handler=lambda event: calls.append(event) or None)
    input_area = SimpleNamespace(control=control, buffer=buffer)
    copied: list[str] = []
    _install_input_copy_on_select(input_area, copied.append)
    event = MouseEvent(
        Point(x=3, y=0),
        MouseEventType.MOUSE_UP,
        MouseButton.LEFT,
        frozenset(),
    )

    result = control.mouse_handler(event)

    assert result is None
    assert calls == [event]
    assert copied == ["鼠标复制"]
    assert buffer.selection_state is not None


def test_input_right_click_copies_once_without_delegating_or_clearing_selection() -> None:
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    from agent_py_agent.cli.chat_parts.tui_ui_setup import _install_input_copy_on_select

    buffer = Buffer()
    buffer.text = "输入框中文复制"
    buffer.cursor_position = 0
    buffer.start_selection()
    buffer.cursor_position = len(buffer.text)
    delegated: list[object] = []
    control = SimpleNamespace(mouse_handler=lambda event: delegated.append(event) or None)
    input_area = SimpleNamespace(control=control, buffer=buffer)
    copied: list[str] = []
    _install_input_copy_on_select(input_area, copied.append)

    down_result = control.mouse_handler(
        MouseEvent(Point(x=6, y=0), MouseEventType.MOUSE_DOWN, MouseButton.RIGHT, frozenset())
    )
    up_result = control.mouse_handler(
        MouseEvent(Point(x=6, y=0), MouseEventType.MOUSE_UP, MouseButton.RIGHT, frozenset())
    )

    assert down_result is None
    assert up_result is None
    assert delegated == []
    assert copied == ["输入框中文复制"]
    assert buffer.selection_state is not None


def test_input_mouse_selection_includes_release_character() -> None:
    from agent_py_agent.cli.chat_parts.tui_ui_setup import (
        _include_input_focus_character,
    )

    buffer = Buffer()
    buffer.text = "输入复制甲乙丙丁"
    buffer.cursor_position = 4
    buffer.start_selection()
    buffer.cursor_position = 7

    _include_input_focus_character(buffer, 4)

    assert tui_keybindings._selected_input_text(buffer) == "甲乙丙丁"


def test_osc52_clipboard_sequence_wraps_for_tmux() -> None:
    direct = tui_keybindings._osc52_sequence("YWJj", inside_tmux=False)
    wrapped = tui_keybindings._osc52_sequence("YWJj", inside_tmux=True)

    assert direct == "\x1b]52;c;YWJj\x07"
    assert wrapped == "\x1bPtmux;\x1b\x1b]52;c;YWJj\x07\x1b\\"


def test_tmux_clipboard_buffer_uses_documented_set_buffer_write_through(monkeypatch) -> None:
    calls: list[tuple[list[str], object]] = []

    class Result:
        returncode = 0

    def fake_run(args, **kwargs):
        calls.append((list(args), kwargs.get("input")))
        return Result()

    monkeypatch.delenv("LC_TERMINAL", raising=False)
    monkeypatch.setattr(tui_clipboard.subprocess, "run", fake_run)

    assert tui_clipboard._load_tmux_clipboard_buffer("甲乙")
    assert calls == [(["tmux", "set-buffer", "-w", "--", "甲乙"], None)]


def test_tmux_clipboard_buffer_uses_stdin_only_for_iterm2(monkeypatch) -> None:
    calls: list[tuple[list[str], object]] = []

    class Result:
        returncode = 0

    def fake_run(args, **kwargs):
        calls.append((list(args), kwargs.get("input")))
        return Result()

    monkeypatch.setenv("LC_TERMINAL", "iTerm2")
    monkeypatch.setattr(tui_clipboard.subprocess, "run", fake_run)

    assert tui_clipboard._load_tmux_clipboard_buffer("copy")
    assert calls == [(["tmux", "load-buffer", "-"], "copy")]


def test_permission_y_n_shortcuts_use_typed_decisions(monkeypatch) -> None:
    runtime = TuiRuntime("permission-shortcuts")
    sequencer = TuiEventSequencer("permission-shortcuts", clock=lambda: 1.0)
    runtime.store.publish(
        sequencer.emit(
            "tool_started",
            "started",
            "tool:shortcut",
            {"tool": "run_command"},
        )
    )
    runtime.store.publish(
        sequencer.emit(
            "permission_requested",
            "waiting_permission",
            "tool:shortcut",
            {
                "permission_id": "approval-shortcut",
                "options": [
                    {"id": "allow", "label": "同意", "decision": "approved"},
                    {"id": "deny", "label": "拒绝", "decision": "denied"},
                ],
            },
        )
    )
    resolved: list[str] = []

    def move_selection(delta: int) -> bool:
        permission = runtime.store.snapshot().permission
        assert permission is not None
        selected_index = (permission.selected_index + delta) % len(permission.options)
        runtime.store.publish(
            sequencer.emit(
                "permission_selection_changed",
                "updated",
                "tool:shortcut",
                {
                    "permission_id": permission.permission_id,
                    "selected_index": selected_index,
                },
            )
        )
        return True

    monkeypatch.setattr(runtime, "move_permission_selection", move_selection)
    monkeypatch.setattr(
        runtime,
        "resolve_permission",
        lambda _permission_id, decision, *, feedback="": resolved.append(decision) or True,
    )
    app = SimpleNamespace(
        invalidate=lambda: None,
        layout=SimpleNamespace(focus=lambda _control: None),
    )
    params = SimpleNamespace(media_importing=False,
        tui_runtime=runtime,
        permission_feedback_area=TextArea(multiline=True),
        input_area=TextArea(multiline=True),
        transcript_state=TuiTranscriptModeState(),
    )

    assert tui_keybindings._permission_active(params) is True
    assert tui_keybindings._transcript_scroll_active(params) is True

    tui_keybindings._resolve_permission_decision(
        SimpleNamespace(app=app),
        params,
        ("denied", "cancelled"),
    )
    tui_keybindings._resolve_permission_decision(
        SimpleNamespace(app=app),
        params,
        ("approved",),
    )

    assert resolved == ["denied", "approved"]

    params.transcript_state.enter(runtime.store.snapshot())
    params.transcript_state.open_search(0)
    assert tui_keybindings._transcript_scroll_active(params) is False


def test_native_clipboard_runs_pbcopy_when_local_macos(monkeypatch) -> None:
    calls: list[tuple[list[str], str]] = []

    class Result:
        returncode = 0

    def fake_run(args, *, input, **_kwargs):
        calls.append((list(args), input))
        return Result()

    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(tui_keybindings.sys, "platform", "darwin")
    monkeypatch.setattr(tui_clipboard.subprocess, "run", fake_run)

    assert tui_clipboard._run_clipboard_tool(["pbcopy"], "正文") is True
    assert tui_keybindings._copy_native_clipboard("正文") is True
    assert calls[1] == (["pbcopy"], "正文")


def test_native_clipboard_skipped_over_ssh(monkeypatch) -> None:
    calls: list[str] = []

    def fake_run(args, *, input, **_kwargs):
        calls.append(args[0])
        return type("R", (), {"returncode": 0})()

    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.13 54321 10.0.0.1 22")
    monkeypatch.setattr(tui_keybindings.sys, "platform", "darwin")
    monkeypatch.setattr(tui_clipboard.subprocess, "run", fake_run)

    tui_keybindings._copy_native_clipboard("远端不写本机剪贴板")
    assert calls == []


def test_linux_clipboard_caches_only_successful_command(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(tui_keybindings, "_linux_clipboard_tool_cache", None)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("DISPLAY", ":test")
    monkeypatch.setattr(tui_keybindings, "_run_clipboard_tool",
                        lambda args, text: calls.append(args[0]) is None and args[0] == "xsel")
    assert tui_keybindings._copy_linux_clipboard("第一次") is True
    assert calls == ["wl-copy", "xclip", "xsel"]
    calls.clear()
    assert tui_keybindings._copy_linux_clipboard("第二次") is True
    assert calls == ["xsel"]


def test_linux_clipboard_invalid_cache_does_not_block_other_display(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(tui_keybindings, "_linux_clipboard_tool_cache", ["wl-copy"])
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("DISPLAY", ":test")
    monkeypatch.setattr(tui_keybindings, "_run_clipboard_tool",
                        lambda args, text: calls.append(args[0]) is None)
    assert tui_keybindings._copy_linux_clipboard("正文") is True
    assert calls == ["xclip"]


def test_linux_clipboard_failure_is_not_cached(monkeypatch) -> None:
    monkeypatch.setattr(tui_keybindings, "_linux_clipboard_tool_cache", ["wl-copy"])
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("DISPLAY", ":test")
    monkeypatch.setattr(tui_keybindings, "_run_clipboard_tool", lambda args, text: False)
    assert tui_keybindings._copy_linux_clipboard("正文") is False
    assert tui_keybindings._linux_clipboard_tool_cache is None


def test_write_selection_clipboard_starts_one_ordered_worker_when_local(monkeypatch) -> None:
    from prompt_toolkit.clipboard import InMemoryClipboard

    started: list[tuple[str, tuple]] = []
    output = SimpleNamespace(
        write_raw=lambda payload: None,
        flush=lambda: None,
    )
    app = SimpleNamespace(clipboard=InMemoryClipboard(), output=output)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("TMUX", raising=False)

    def fake_start(thread_self, **kwargs):
        started.append((thread_self._target.__name__, thread_self._args))
        return None

    monkeypatch.setattr(tui_keybindings.threading.Thread, "start", fake_start)

    tui_keybindings._write_selection_clipboard(app, "本地复制")

    assert [name for name, _ in started] == ["_run"]
    assert app._my_agent_clipboard_projector._pending.native is True
    assert app._my_agent_clipboard_projector._pending.tmux is False
    assert app.clipboard.get_data().text == "本地复制"


def test_large_selection_uses_native_and_tmux_without_oversized_osc(monkeypatch) -> None:
    from prompt_toolkit.clipboard import InMemoryClipboard

    started = []
    raw = []
    app = SimpleNamespace(clipboard=InMemoryClipboard(), output=SimpleNamespace(write_raw=raw.append))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("TMUX", "test")
    monkeypatch.setattr(tui_keybindings.threading.Thread, "start",
                        lambda thread: started.append((thread._target.__name__, thread._args)))
    text = "长文本复制" * 9000
    tui_keybindings._write_selection_clipboard(app, text)
    assert [name for name, _ in started] == ["_run"]
    pending = app._my_agent_clipboard_projector._pending
    assert pending.native is True and pending.tmux is True
    assert pending.text == text and pending.terminal_copy() is False
    assert app.clipboard.get_data().text == text
    assert raw == []


def test_large_tmux_selection_uses_stdin_instead_of_argv(monkeypatch) -> None:
    calls = []
    monkeypatch.delenv("LC_TERMINAL", raising=False)
    monkeypatch.setattr(tui_clipboard.subprocess, "run",
                        lambda args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(returncode=0))
    text = "长选区" * 50000
    assert tui_clipboard._load_tmux_clipboard_buffer(text)
    assert calls[0][0] == ["tmux", "load-buffer", "-"]
    assert calls[0][1]["input"] == text


# LLM: 鉴权拒绝替身响应的字段收成一个不可变载体，避免 helper 参数超过 4 个；
#   默认是本机凭据缺失（带码），不带码场景由用例显式覆盖。
# 用途: 保存替身 /input-status 返回的鉴权拒绝字段。
@dataclass(frozen=True)
class _AuthRejection:
    reason_code: str = "LOCAL_CREDENTIAL_REQUIRED"
    auth_denied: bool = True


# 用途: 默认鉴权拒绝形状的模块级不可变单例，避免在参数默认值里做函数调用（lint B008）。
_AUTH_REJECTION_DEFAULT = _AuthRejection()


# LLM: G2b 拒绝路径：鉴权拒绝（带结构化原因码）是确定性的，必须把持久 outbox 条目收成终态，
#   重启后不再重发；普通 rejected 仍走原来"排下一轮"的语义。这层判据只用结构化 reason_code。
# 函数用途: 造一个只做显式对账、不启动后台线程的 TUI outbox reconciler。
def _auth_rejecting_reconciler(path, auth_calls, rejected_calls,
                               rejection=_AUTH_REJECTION_DEFAULT):
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        ActiveTurnInputResult,
    )
    from agent_py_agent.cli.chat_parts.tui_input_delivery import TuiActiveInputReconciler

    def status(_request_id):
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.REJECTED,
            reason_code=rejection.reason_code,
            auth_denied=rejection.auth_denied,
        )

    reconciler = TuiActiveInputReconciler(
        path=path,
        submit=lambda entry: status(entry.request_id),
        status=status,
        on_restore=lambda entry: None,
        on_accepted=lambda entry: None,
        on_queued=lambda entry, request_id: None,
        on_rejected=lambda entry: rejected_calls.append(entry),
        on_auth_rejected=lambda entry, code: auth_calls.append((entry, code)),
        on_conflict=lambda entry: None,
        on_unconfirmed=lambda entry: None,
        on_error=lambda exc: None,
        stop_event=threading.Event(),
        initial_delay=0.01,
        maximum_delay=0.02,
    )
    reconciler.stop_event.set()  # 只做显式对账，不拉起后台线程
    return reconciler


# 函数用途: 断言鉴权拒绝的 outbox 条目被收成终态且重启后不再重发。
def test_auth_rejected_outbox_entry_is_final_and_not_resent(tmp_path):
    from agent_py_agent.cli.chat_parts.tui_input_delivery import TuiActiveInputOutboxEntry

    outbox = tmp_path / "outbox.json"
    auth_calls: list[tuple] = []
    rejected_calls: list[tuple] = []

    entry = TuiActiveInputOutboxEntry(
        message_id="steer-auth-1",
        expected_turn_id="gwreq-active-1",
        text="这条会被鉴权拒绝",
        display_text="这条会被鉴权拒绝",
        request_id="gwreq-msg-auth-1",
    )
    reconciler = _auth_rejecting_reconciler(outbox, auth_calls, rejected_calls)
    reconciler.enqueue(entry)
    reconciler._reconcile_one(entry)

    # 鉴权拒绝走专用回调，不走"排下一轮"的普通 rejected。
    assert [code for _entry, code in auth_calls] == ["LOCAL_CREDENTIAL_REQUIRED"]
    assert rejected_calls == []
    # 持久条目已删掉：重启后不会再有条目可重发。
    assert reconciler._read_entries() == {}

    restarted = _auth_rejecting_reconciler(outbox, auth_calls, rejected_calls)
    assert restarted._read_entries() == {}
    assert len(auth_calls) == 1


# LLM: G2b 拒绝路径：不带码的 401/403 同样是鉴权拒绝（只有远程 TUI 带错 token 才会碰到）。
#   判据必须是结构化的 auth_denied，不能按 reason_code 是否为空分流——否则它会错走"排下一轮"
#   并重发一次，用户还会看到"当前回合结束，已排到下一轮"这种错误提示。
# 函数用途: 断言不带码的鉴权拒绝不重排、走鉴权专用回调（通用文案分支）。
def test_auth_rejected_without_reason_code_is_not_requeued(tmp_path):
    from agent_py_agent.cli.chat_parts.tui_input_delivery import TuiActiveInputOutboxEntry

    outbox = tmp_path / "outbox.json"
    auth_calls: list[tuple] = []
    rejected_calls: list[tuple] = []

    entry = TuiActiveInputOutboxEntry(
        message_id="steer-auth-nocode",
        expected_turn_id="gwreq-active-nocode",
        text="不带码也要明确拒绝",
        display_text="不带码也要明确拒绝",
        request_id="gwreq-msg-app-1",
    )
    reconciler = _auth_rejecting_reconciler(
        outbox, auth_calls, rejected_calls, _AuthRejection(reason_code=""))
    reconciler.enqueue(entry)
    reconciler._reconcile_one(entry)

    assert auth_calls == [(entry, "")], auth_calls
    assert rejected_calls == [], "不能走'排下一轮'那条路"
    assert reconciler._read_entries() == {}


@pytest.mark.parametrize("background", ["process", "business", "both"])
@pytest.mark.parametrize("queued", [False, True])
def test_up_keeps_composer_navigation_when_background_work_exists(monkeypatch, background, queued):
    runtime = TuiRuntime("up-background")
    jobs = Queue()
    pending = [int(queued)]
    if queued:
        runtime.enqueue_prompt("queued-up", "editable", queued=True)
        jobs.put(_job("queued-up", "editable"))
    input_area = TextArea(multiline=True)
    move_selection = MagicMock(return_value=True)
    history_up = MagicMock()
    monkeypatch.setattr(input_area.buffer, "auto_up", history_up)
    params = SimpleNamespace(
        input_area=input_area, jobs=jobs, tui_runtime=runtime,
        exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0], escape_armed_text_ref=[""],
        state_lock=threading.Lock(), pending_jobs_ref_for_enqueue=pending,
        interaction_state=TuiInteractionState(),
        agent_navigation=SimpleNamespace(
            snapshot=lambda: SimpleNamespace(selected_run_id="",
                background_process_count=int(background in {"process", "both"}),
                business_agents_enabled=background in {"business", "both"}),
            move_selection=move_selection),
    )
    event = SimpleNamespace(arg=1, app=SimpleNamespace(invalidate=MagicMock()))
    tui_keybindings._handle_up_keybinding(event, params)
    move_selection.assert_not_called()
    if queued:
        assert input_area.text == "editable"
        assert pending == [0] and jobs.empty()
        assert runtime.store.snapshot().queued_inputs == ()
        history_up.assert_not_called()
    else:
        history_up.assert_called_once_with(count=1, go_to_start_of_line_if_history_changes=True)


def test_up_preserves_explicit_agent_selection():
    move_selection = MagicMock(return_value=True)
    params = SimpleNamespace(
        input_area=TextArea(multiline=True),
        exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0], escape_armed_text_ref=[""],
        agent_navigation=SimpleNamespace(
            snapshot=lambda: SimpleNamespace(selected_run_id="child-selected"),
            move_selection=move_selection),
    )
    event = SimpleNamespace(arg=1, app=SimpleNamespace(invalidate=MagicMock()))
    tui_keybindings._handle_up_keybinding(event, params)
    move_selection.assert_called_once_with(-1)


@pytest.mark.parametrize("page", ["main", "child", "business", "business-empty", "watch", "watch-empty"])
@pytest.mark.parametrize("queued", [False, True])
def test_up_real_navigation_preserves_queue_on_read_only_pages(monkeypatch, page, queued):
    from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
    from agent_py_agent.tests.test_business_v12_f5_tui import ProtocolTransport, client, dto, module

    runtime = TuiRuntime("up-real-navigation")
    navigation = TuiAgentNavigationState(runtime)
    if page.startswith("business"):
        responses = {} if page == "business-empty" else {
            "spaces.list": {"items": [dto("SpaceView", space_id="sp_1", name="空间")],
                            "coverage": "complete", "next_cursor": None}}
        agents = module("chat_parts.tui_background_agents").TuiBackgroundAgents(client(ProtocolTransport(responses)))
        agents.refresh()
        navigation.update_business_agents(agents)
        assert navigation.move_selection(1) and navigation.enter_selected()
    elif page.startswith("watch"):
        navigation.update_background_watch_rows([{"session_id": "bg-process-1", "alive": True}])
        assert navigation.move_selection(1) and navigation.enter_selected()
        if page == "watch-empty":
            navigation.update_background_watch_rows([])
    elif page == "child":
        navigation.update_rows("", [{"run_id": "child-1", "status": "RUNNING"}])
        assert navigation.move_selection(1) and navigation.enter_selected()
    jobs = Queue()
    pending = [int(queued)]
    if queued:
        runtime.enqueue_prompt("queued-real", "editable", queued=True)
        jobs.put(_job("queued-real", "editable"))
    input_area = TextArea(multiline=True)
    history_up = MagicMock()
    monkeypatch.setattr(input_area.buffer, "auto_up", history_up)
    params = SimpleNamespace(
        input_area=input_area, jobs=jobs, tui_runtime=runtime,
        exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0], escape_armed_text_ref=[""],
        state_lock=threading.Lock(), pending_jobs_ref_for_enqueue=pending,
        interaction_state=TuiInteractionState(), agent_navigation=navigation,
    )
    event = SimpleNamespace(arg=1, app=SimpleNamespace(invalidate=MagicMock()))
    tui_keybindings._handle_up_keybinding(event, params)
    if page.startswith(("business", "watch")):
        assert input_area.text == ""
        assert pending == [int(queued)]
        assert jobs.qsize() == int(queued)
        assert len(runtime.store.snapshot().queued_inputs) == int(queued)
        history_up.assert_not_called()
        if page in {"business", "watch"}:
            assert navigation.snapshot().selected_run_id
    elif queued:
        assert input_area.text == "editable"
        assert pending == [0] and jobs.empty()
        assert runtime.store.snapshot().queued_inputs == ()
        history_up.assert_not_called()
    else:
        history_up.assert_called_once_with(count=1, go_to_start_of_line_if_history_changes=True)


def test_up_real_navigation_top_selection_remains_selected(monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState

    navigation = TuiAgentNavigationState(TuiRuntime("up-top-row"))
    navigation.update_rows("", [{"run_id": "child-1", "status": "RUNNING"}])
    assert navigation.move_selection(1)
    input_area = TextArea(multiline=True)
    history_up = MagicMock()
    monkeypatch.setattr(input_area.buffer, "auto_up", history_up)
    params = SimpleNamespace(input_area=input_area, agent_navigation=navigation,
        exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0],
        escape_armed_at_ref=[0.0], escape_armed_text_ref=[""])
    event = SimpleNamespace(arg=1, app=SimpleNamespace(invalidate=MagicMock()))
    for _ in range(3):
        tui_keybindings._handle_up_keybinding(event, params)
    assert navigation.snapshot().selected_run_id == "child-1"
    assert navigation.clear_selection()
    monkeypatch.setattr(tui_keybindings, "_restore_editable_queue", lambda _params: False)
    tui_keybindings._handle_up_keybinding(event, params)
    history_up.assert_called_once_with(count=1, go_to_start_of_line_if_history_changes=True)


def test_gateway_observed_queue_does_not_offer_local_editing() -> None:
    from queue import Queue
    from threading import Lock

    from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, _render_queue
    from agent_py_agent.cli.chat_parts.tui_input import restore_queued_prompts
    from agent_py_agent.cli.chat_parts.tui_markdown import fragments_text

    runtime = TuiRuntime("host-owned")
    runtime.enqueue_prompt("host", "宿主已接管", queued=True, observed=True)
    jobs = Queue()
    jobs.put(SimpleNamespace(request_id="host", user="宿主已接管"))
    restored = restore_queued_prompts(
        jobs=jobs, runtime=runtime, state_lock=Lock(), pending_jobs_ref=[1],
        current_text="", current_cursor=0,
    )
    assert restored is None and jobs.qsize() == 1
    snapshot = runtime.store.snapshot()
    assert snapshot.queued_inputs[0].editable is False
    processor = TuiQueuedPlaceholderProcessor(runtime)
    transformed = processor.apply_transformation(SimpleNamespace(
        lineno=0, document=Document(""), fragments=[("", "")],
    ))
    assert QUEUE_EDIT_PLACEHOLDER not in str(transformed.fragments)
    text = "\n".join(fragments_text(line) for line in _render_queue(
        snapshot.queued_inputs, TuiRenderContext(width=80),
    ))
    assert "已交宿主排队" in text and "↑" not in text
