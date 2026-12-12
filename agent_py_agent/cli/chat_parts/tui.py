# LLM: 本模块编排 chat TUI 生命周期；TuiRuntime 是显示唯一事实源，worker/按键只通过 typed event 更新它。
# 模块用途: 创建界面并直接复用slash解析，经同一preflight恢复会话后启动worker并负责退出收尾。

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_py_agent.cli.chat_parts.control_runtime import ChatControlState

import threading
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from .rendering import _cprint
from .tui_params import (
    MakeTuiAppParams,
    StartWorkerParams,
    TuiHandleCommandParams,
    TuiRunParams,
)
from .tui_terminal import (
    TuiExitSignal,
    capture_terminal_mode,
    capture_tui_exit_signals,
    release_tui_mouse_input,
    restore_terminal_mode,
)
from .tui_threading import _start_worker_threads

try:
    from prompt_toolkit.application import Application
    from prompt_toolkit.patch_stdout import patch_stdout
except ImportError:  # pragma: no cover
    Application = None
    patch_stdout = None


# LLM: TuiInputRefs 只汇总同一 app 生命周期的共享引用；tui_runtime 不得在 worker 启动后替换。
# 类用途: 把界面、刷新线程、回复历史和 typed TUI runtime 一起交给 worker 启动器。
@dataclass
class TuiInputRefs:
    app_ref: list
    refresh_stop: threading.Event
    assistant_outputs: list[str]
    stop_event: threading.Event
    tui_runtime: object
    agent_navigation: object


@dataclass
class TuiExitRefs:
    shutting_down_ref: list
    state_lock: threading.Lock
    is_running_ref: list
    pending_jobs_ref: list
    stop_event: threading.Event


@dataclass
class TuiLoopContext:
    app: object
    refresh_stop: threading.Event
    stop_event: threading.Event
    session_manager: object
    current_session_id: str
    pre_run: object | None = None
    exit_signal: TuiExitSignal | None = None
    on_stop: Callable[[], None] | None = None


# LLM: rich TUI 展开只读已保存的完整回复；直接使用slash_commands的共享解析规则，展示文案
# 不得另造一套参数合同或英文 fallback。
# 函数用途: 展开最后一条或指定编号的完整助手回复。
def _tui_handle_expand_command(
    raw: str,
    assistant_outputs: list[str],
    *,
    first_number: int = 1,
) -> bool:
    from .slash_commands import parse_expand_target

    target = parse_expand_target(raw)
    if target is None:
        _cprint("用法：/expand [last|编号]")
        return True
    if not assistant_outputs:
        _cprint("当前没有可展开的助手回复。")
        return True
    first = max(1, int(first_number))
    last_number = first + len(assistant_outputs) - 1
    index = last_number if target == "last" else int(target)
    if 1 <= index < first:
        _cprint(
            f"编号为 {index} 的助手回复已超出当前保留范围（#{first}～#{last_number}）；"
            "请通过会话历史浏览更早回复。"
        )
        return True
    if index < 1 or index > last_number:
        if first == 1:
            _cprint(f"没有编号为 {index} 的助手回复；当前共有 {len(assistant_outputs)} 条。")
        else:
            _cprint(f"没有编号为 {index} 的助手回复；当前保留范围为 #{first}～#{last_number}。")
        return True
    _cprint(f"===== 助手回复 #{index} =====")
    _cprint(assistant_outputs[index - first])
    _cprint("===== 回复结束 =====")
    return True


# LLM: Exit stops only this TUI process and its owned polling/worker threads. Durable Gateway work
# and the canonical session remain alive; cancelling work must continue to use /stop or Esc.
# 函数用途: 请求关闭当前界面；若还有任务则明确说明它们会在 Gateway 后台继续运行。
def _tui_request_exit(refs: TuiExitRefs) -> None:
    refs.shutting_down_ref[0] = True
    with refs.state_lock:
        active = refs.pending_jobs_ref[0] + (1 if refs.is_running_ref[0] else 0)
    if active:
        _cprint(f"正在退出界面；{active} 个任务继续由 Gateway 后台运行。")
    refs.stop_event.set()


# LLM: 展示窗口只限制本页保留/渲染的冻结块数（渲染缓存随之有界），不影响会话存储里的完整历史，也不改事件重放。
# 函数用途: 按配置的 tui_transcript_max_blocks 创建主会话展示 runtime。
def _root_tui_runtime(params):
    from ...agent.settings.config import AgentConfig
    from .tui_runtime import TuiRuntime
    from .tui_view_model import TuiStateStore, TuiViewModelReducer

    window = int(getattr(params.agent.config, "tui_transcript_max_blocks", AgentConfig.tui_transcript_max_blocks)
                 or AgentConfig.tui_transcript_max_blocks)
    return TuiRuntime(params.current_session_id, store=TuiStateStore(reducer=TuiViewModelReducer(max_stable_blocks=window)))


def _make_tui_exit_refs(params: TuiHandleCommandParams) -> TuiExitRefs:
    return TuiExitRefs(
        shutting_down_ref=params.shutting_down_ref,
        state_lock=params.state_lock,
        is_running_ref=params.is_running_ref,
        pending_jobs_ref=params.pending_jobs_ref,
        stop_event=params.stop_event,
    )


# LLM: 命令直接共用slash_commands原分派；插件版本及独立交互引用原样传递，调用方负责把IO移出UI线程。
# 函数用途: 为 TUI 处理一条明确命令，不把处理结果再次投递为普通聊天。
def _tui_handle_command(*, params: TuiHandleCommandParams) -> bool:
    from .control_runtime import ChatControlExecution, execute_chat_control
    from .slash_command_types import SlashCommandContext
    from .slash_commands import handle_common_slash_command, is_exit_command

    if is_exit_command(params.user):
        _tui_request_exit(_make_tui_exit_refs(params))
        return True
    if params.user == "/expand" or params.user.startswith("/expand "):
        runtime = getattr(params, "tui_runtime", None)
        if runtime is not None:
            with getattr(runtime, "_lock", nullcontext()):
                outputs = list(params.assistant_outputs)
                first_number = int(getattr(runtime, "_assistant_reply_first_number", 1))
        else:
            outputs = list(params.assistant_outputs)
            first_number = 1
        return _tui_handle_expand_command(params.user, outputs, first_number=first_number)
    from .tui_business_spaces import handle_tui_business_command

    if handle_tui_business_command(params.user, agent=params.agent, print_line=_cprint,
                                   session_id=str(params.current_session_id or "")):
        return True
    # LLM: Direct与Gateway都只在真实成功回执后重置UI，历史引用仍属于同一worker，不停止后台业务。
    # 函数用途: 执行原控制命令并应用结构化new回执。
    def execute_control(command):
        result = execute_chat_control(ChatControlExecution(agent=params.agent, use_gateway=params.use_gateway, tui_streaming=True,
            state=_tui_control_state(params)), command)
        if result.ok and (result.details or {}).get("view_reset") is True:
            runtime = getattr(params, "tui_runtime", None)
            if runtime is not None:
                runtime.publish_conversation_reset(result.details["thread_id"])
                with getattr(runtime, "_lock", nullcontext()):
                    params.assistant_outputs.clear()
            else:
                params.assistant_outputs.clear()
        return result
    return handle_common_slash_command(
        params.user,
        ctx=SlashCommandContext(
            agent=params.agent,
            memory_limit=params.args.memory_limit,
            runtime_inject=params.runtime_inject,
            prompt_files=params.prompt_files,
            print_line=_cprint,
            conversation_id=str(params.current_session_id or "default"),
            use_gateway=params.use_gateway,
            plugin_client=params.plugin_client,
            plugin_revision=params.plugin_revision,
            command_interaction=params.command_interaction,
            control_executor=execute_control,
        ),
    )


# LLM: 状态锁内只取 worker 快照和原 local_run 句柄；DB/资源操作在锁外由命令执行端处理。
# 函数用途: 读取当前消息状态并把本次调用的精确控制句柄交给命令端。
def _tui_control_state(params: TuiHandleCommandParams) -> ChatControlState:
    from .control_runtime import ChatControlState

    with params.state_lock:
        return ChatControlState(
            running=bool(params.is_running_ref[0]),
            queued_count=int(params.pending_jobs_ref[0]),
            prompt=str(params.running_prompt_ref[0] or ""),
            started_at=float(params.running_started_at_ref[0] or 0.0),
            session_id=str(params.current_session_id or "default"),
            request_id=str(params.running_request_id_ref[0] or ""),
            local_run=params.local_run_ref[0],
        )


# LLM: 所有退出路径先停止客户端并清终端，再向真实控制台打印诊断；不能把错误写进即将销毁的 TUI sink。
# 函数用途: 运行界面并释放客户端活动；只有零退出码才保存会话并打印正常恢复提示。
def _run_tui_loop(ctx: TuiLoopContext) -> int:
    from .rendering import set_tui_output_sink

    result = 0
    failure = None
    notification = getattr(ctx, "exit_signal", None)
    original_mode = capture_terminal_mode(ctx.app)

    def pre_run() -> None:
        if notification is not None:
            notification.attach(ctx.app)
            if notification.signum:
                return
        if ctx.pre_run is not None:
            ctx.pre_run()

    try:
        with patch_stdout():
            app_result = ctx.app.run(pre_run=pre_run if notification is not None else ctx.pre_run)
            result = int(app_result or 0)
    except (EOFError, KeyboardInterrupt):
        pass
    except Exception as exc:
        failure = exc
        raise
    finally:
        if notification is not None:
            notification.detach()
        ctx.stop_event.set()
        ctx.refresh_stop.set()
        set_tui_output_sink(None)
        # 原地切换来的进程要在这里把终端还原成第一代保存的设置（prompt_toolkit 只会还原成它启动时看到的 raw 模式）。
        from .tui_upgrade_follow import terminal_released

        try:
            try:
                release_tui_mouse_input(ctx.app)
            finally:
                restore_terminal_mode(original_mode)
                terminal_released()
            title_controller = getattr(ctx.app, "_my_agent_title_controller", None)
            if title_controller is not None:
                title_controller.clear(ctx.app.output)
        finally:
            try:
                if on_stop := getattr(ctx, "on_stop", None):
                    on_stop()
            finally:
                _drain_tui_control_saves(ctx.app)
        if failure is not None:
            _print_tui_failure(ctx.app, exit_code=1, error=failure)
    if notification is not None and notification.signum:
        return 128 + notification.signum
    if result != 0:
        _print_tui_failure(ctx.app, exit_code=result)
        return result
    ctx.session_manager.touch_session(ctx.current_session_id, channel="chat")
    _cprint(
        "\n已退出界面；会话与 Gateway 后台任务已保留。\n"
        f"恢复：my-agent resume {ctx.current_session_id}"
    )
    return result


def _drain_tui_control_saves(app: object) -> None:
    import json

    params = getattr(app, "_my_agent_control_params", None)
    active = getattr(params, "active_input_reconciler", None)
    if active is not None:
        active.wake_for_shutdown()
    reconciler = getattr(params, "control_operation_reconciler", None)
    if reconciler is None:
        return
    for failure in reconciler.close_and_drain():
        next_step = "恢复会话后可以复制原命令。" if failure.effect_outcome == "not_started" else (
            "恢复会话后先查看原消息状态，确认结果后再操作。"
        )
        _cprint(f"{failure.describe()}。{next_step}\n原命令 {json.dumps(failure.entry.command_text, ensure_ascii=False)}")


# LLM: 只投影原异常或 preflight 留下的结构化引用；不展示异常正文，不把会话编号冒充 request_id。
# 函数用途: 打印真实非零退出码和可核对诊断，异常仍由原调用方处理。
def _print_tui_failure(app: object, *, exit_code: int, error: BaseException | None = None) -> None:
    import json

    facts = getattr(app, "_my_agent_exit_diagnostic", {})
    facts = facts if isinstance(facts, dict) else {}
    diagnostic = {key: value for key in ("error_code", "request_id", "diagnostic_ref")
                  if isinstance(value := getattr(error, key, facts.get(key)), str) and value}
    diagnostic.setdefault("error_code", "TUI_APPLICATION_ERROR" if error is not None else "TUI_NONZERO_EXIT")
    error_type = type(error).__name__ if error is not None else ""
    cause_hint = (
        f"界面运行发生未预期异常（{error_type}，退出码 {exit_code}）。"
        if error_type
        else f"界面以非零状态退出（退出码 {exit_code}），未进入正常会话收尾。"
    )
    guidance = "排查建议：可先用 `my-agent --plain` 启动或检查运行日志；如需提交问题，请附带下方诊断编号。"
    _cprint(
        f"\n{cause_hint}\n{guidance}\n"
        + "诊断信息："
        + json.dumps({"exit_code": exit_code, **diagnostic}, ensure_ascii=False)
    )


# LLM: 只在 Gateway 模式启动；空闲判定复用 TUI 既有的结构化引用（运行/排队计数、审批协调器、输入框与焦点、导航深度、
#   阅读位置），切换本身在 tui_upgrade_follow 里于 UI 事件循环线程原地 exec，不走退出流程，不新造第二套状态。
# 函数用途: 启动“Gateway 换版后空闲原地切换”的守护线程。
def _start_upgrade_follow(params: TuiRunParams, refs: TuiInputRefs, app) -> None:
    import sys

    from .tui_upgrade_follow import HandoffHooks, start_tui_upgrade_follow

    runtime = refs.tui_runtime
    start_tui_upgrade_follow(
        state_path=Path(params.paths.state), own_prefix=sys.prefix,
        enabled=bool(getattr(params.agent.config, "tui_follow_gateway_upgrade", True)),
        hooks=HandoffHooks(
            app=app, is_idle=lambda: _tui_idle(params, refs, app), stop_event=refs.stop_event,
            set_notice=lambda text, seconds, kind: runtime.set_notice(text, duration_seconds=seconds, notice_kind=kind),
            clear_notice=lambda kind: runtime.clear_notice(expected_kind=kind),
            session_id=params.current_session_id, argv_tail=list(sys.argv[1:]),
        ),
    )


# LLM: 只读结构化界面事实；任何一项不满足都算“忙”，切换推迟到下一次检查。
# 函数用途: 判断此刻原地切换会不会打断用户（在打字、看菜单、翻历史、看子代理或有工作在跑）。
def _tui_idle(params: TuiRunParams, refs: TuiInputRefs, app) -> bool:
    from .tui_runtime import runtime_has_active_permission
    from .tui_upgrade_follow import TuiIdleFacts, tui_idle_for_restart

    with params.state_lock:
        running, pending = bool(params.is_running_ref[0]), int(params.pending_jobs_ref[0] or 0)
    input_area = getattr(app, "_my_agent_input_area", None)
    view = getattr(app, "_my_agent_transcript_view", None)
    layout = getattr(app, "layout", None)
    navigation = refs.agent_navigation
    return tui_idle_for_restart(TuiIdleFacts(
        is_running=running, pending_jobs=pending, input_text=str(getattr(input_area, "text", "") or ""),
        permission_active=runtime_has_active_permission(refs.tui_runtime),
        navigation_depth=navigation.snapshot().depth if navigation is not None else 0,
        following=bool(getattr(view, "follow", True)),
        input_focused=input_area is None or layout is None or bool(layout.has_focus(input_area)),
    ))


# LLM: app 参数携带与 worker 相同的 runtime/local_run_ref，禁止 UI setup 创建第二份状态。
# 函数用途: 从顶层运行配置组装 TUI 界面参数。
def _make_tui_app_params(
    run_config: TuiRunParams,
    assistant_outputs: list[str],
    stop_event: threading.Event,
    tui_runtime: object,
    agent_navigation: object,
) -> MakeTuiAppParams:
    return MakeTuiAppParams(
        agent=run_config.agent,
        state_lock=run_config.state_lock,
        is_running_ref=run_config.is_running_ref,
        pending_jobs_ref=run_config.pending_jobs_ref,
        running_started_at_ref=run_config.running_started_at_ref,
        last_token_estimate_ref=run_config.last_token_estimate_ref,
        jobs=run_config.jobs,
        pending_jobs_ref_for_enqueue=run_config.pending_jobs_ref,
        runtime_inject=run_config.runtime_inject,
        prompt_files=run_config.prompt_files,
        args=run_config.args,
        use_gateway=run_config.use_gateway,
        paths=run_config.paths,
        assistant_outputs=assistant_outputs,
        shutting_down_ref=run_config.shutting_down_ref,
        running_prompt_ref=run_config.running_prompt_ref,
        running_request_id_ref=run_config.running_request_id_ref,
        local_run_ref=run_config.local_run_ref,
        stop_event=stop_event,
        current_session_id=run_config.current_session_id,
        tui_runtime=tui_runtime,
        agent_navigation=agent_navigation,
    )


# LLM: worker 沿用同一 runtime/local_run_ref，不能从 session_id 重建事件或运行身份。
# 函数用途: 从顶层配置和界面引用组装后台 worker 参数。
def _make_start_worker_params(
    params: TuiRunParams,
    refs: TuiInputRefs,
) -> StartWorkerParams:
    return StartWorkerParams(
        app_ref=refs.app_ref,
        refresh_stop=refs.refresh_stop,
        jobs=params.jobs,
        state_lock=params.state_lock,
        is_running_ref=params.is_running_ref,
        pending_jobs_ref=params.pending_jobs_ref,
        running_prompt_ref=params.running_prompt_ref,
        running_request_id_ref=params.running_request_id_ref,
        local_run_ref=params.local_run_ref,
        running_started_at_ref=params.running_started_at_ref,
        agent=params.agent,
        args=params.args,
        paths=params.paths,
        use_gateway=params.use_gateway,
        conversation_history=params.conversation_history,
        history_lock=params.history_lock,
        build_history_context=params.build_history_context,
        assistant_outputs=refs.assistant_outputs,
        last_token_estimate_ref=params.last_token_estimate_ref,
        stop_event=refs.stop_event,
        current_session_id=params.current_session_id,
        tui_runtime=refs.tui_runtime,
        agent_navigation=refs.agent_navigation,
    )


# LLM: 后台准备读取已确认模型选择及可选 exact session 历史；HTTP 不阻塞界面，不修改执行快照。
# 函数用途: 服务就绪后刷新模型显示并按需恢复原会话，退出后忽略迟到结果。
def _prepare_gateway_session(params: TuiRunParams, runtime, stop_event: threading.Event) -> str:
    from .history import chat_history_max_turns, load_gateway_chat_history
    from .tui_model_menu import refresh_model_selection

    refresh_model_selection(params.agent, params.current_session_id, runtime, stop_event)
    if stop_event.is_set() or not params.restore_session_history:
        return ""
    try:
        restored = load_gateway_chat_history(
            params.agent, params.current_session_id,
            max_turns=chat_history_max_turns(params.agent.config),
        )
    except Exception:  # noqa: BLE001 启动准备失败必须显式终止，不能让后台异常丢失或透传私有路径
        return "GATEWAY_HISTORY_UNAVAILABLE"
    if restored.load_errors:
        return "GATEWAY_HISTORY_UNAVAILABLE"
    if stop_event.is_set():
        return ""
    with params.history_lock:
        params.conversation_history[:] = restored.turns
    runtime.publish_recovered_history(
        restored.turns, display_events=restored.display_events, message_cursor=restored.message_cursor,
        before_message_cursor=restored.before_message_cursor,
    )
    return ""


# LLM: Gateway显式恢复在实例HTTP或原本机preflight readiness后、worker前进行；本地已加载显示可立即发布，恢复事件不进任务队列。
# 函数用途: 先显示界面，再同步模型名和准备历史；本地配置在启动前读取，不影响正在运行的代理。
def run_tui(*, params: TuiRunParams) -> int:
    from .tui_upgrade_follow import drop_handoff_screen

    with capture_tui_exit_signals() as notification:
        try:
            return _run_tui(params, notification)
        finally:
            # 若交接子进程尚未创建 Application，仍须释放上一代留下的终端模式。
            drop_handoff_screen()


def _run_tui(params: TuiRunParams, notification: TuiExitSignal) -> int:
    from agent_py_agent import __version__

    from .tui_agent_navigation import TuiAgentNavigationState

    assistant_outputs: list[str] = []
    stop_event = threading.Event()
    app_ref: list = [None]
    refresh_stop = threading.Event()
    tui_runtime = _root_tui_runtime(params)
    agent_navigation = TuiAgentNavigationState(
        tui_runtime,
        max_cached_runtimes=int(getattr(params.agent.config, "tui_agent_view_cache_max_count", 32) or 32),
    )
    tui_runtime.publish_session(
        version=__version__,
        model=str(getattr(params.agent.config, "model_name", "") or ""),
        workspace=str(getattr(params.agent, "root", "") or ""),
    )
    if not params.use_gateway or params.handoff:
        # 原地切换来的新进程在首帧之前同步好模型名，画面不闪回“未同步”。
        from .tui_model_menu import refresh_model_selection

        refresh_model_selection(params.agent, params.current_session_id, tui_runtime)
    tui_runtime.publish_recovered_history(
        params.conversation_history, display_events=params.recovered_display_events,
        message_cursor=params.recovered_message_cursor,
        before_message_cursor=params.recovered_before_message_cursor,
    )

    if notification.signum:
        return 128 + notification.signum
    app = _make_tui_app(
        params=_make_tui_app_params(
            params,
            assistant_outputs,
            stop_event,
            tui_runtime,
            agent_navigation,
        )
    )
    app_ref[0] = app
    refs = TuiInputRefs(
        app_ref=app_ref,
        refresh_stop=refresh_stop,
        assistant_outputs=assistant_outputs,
        stop_event=stop_event,
        tui_runtime=tui_runtime,
        agent_navigation=agent_navigation,
    )
    # direct 与 preflight 只有一个启动入口，无需额外等待信号。
    worker_started = False

    def stop_workers() -> None:
        params.jobs.shutdown()
        panels = getattr(app, "_my_agent_plugin_panels", None)
        if panels is not None:
            panels.close()

    # LLM: worker 只能在 direct 模式立即启动，或在真实 Gateway readiness 成功后启动一次；排队输入可以等待但不能抢跑失败连接。
    # 函数用途: 幂等启动当前 TUI 的 worker 与刷新线程。
    def start_workers() -> None:
        nonlocal worker_started
        if worker_started or stop_event.is_set():
            return
        worker_started = True
        _start_worker_threads(params=_make_start_worker_params(params, refs))
        from .tui_background_agents import start_route_observation

        start_route_observation(params.agent, agent_navigation, refresh_stop)
        if params.use_gateway:
            from .tui_background_agents import start_business_observation
            from .tui_background_approvals import start_background_approval_observation

            start_background_approval_observation(params.agent, agent_navigation, refresh_stop)
            start_business_observation(params.agent, agent_navigation, refresh_stop)
            _start_upgrade_follow(params, refs, app)

    if params.use_gateway and not params.handoff:
        from .tui_preflight import TuiGatewayPreflight, start_tui_gateway_preflight

        # LLM: pre-run 在 loop 建立后才探活；显式 resume 的历史读取复用同一后台阶段，成功之前不得启动 worker。
        # 函数用途: 显示连接过程，并按顺序完成 readiness 与可选历史恢复。
        def pre_run() -> None:
            start_tui_gateway_preflight(TuiGatewayPreflight(
                application=app,
                runtime=tui_runtime,
                paths=params.paths,
                timeout_seconds=float(
                    getattr(params.agent.config, "gateway_ready_timeout_seconds", 3) or 3
                ),
                stop_event=stop_event,
                on_ready=start_workers,
                prepare_session=(
                    lambda: _prepare_gateway_session(params, tui_runtime, stop_event)
                ),
                readiness_waiter=getattr(params.agent, "wait_for_gateway_readiness", None),
            ))
    else:
        pre_run = start_workers
    return _run_tui_loop(
        TuiLoopContext(
            app=app,
            refresh_stop=refresh_stop,
            stop_event=stop_event,
            session_manager=params.session_manager,
            current_session_id=params.current_session_id,
            pre_run=pre_run,
            exit_signal=notification,
            on_stop=stop_workers,
        )
    )


def _make_tui_app(*, params: MakeTuiAppParams):
    from .tui_ui_setup import make_tui_app as _make_app

    return _make_app(params=params)


__all__ = [
    "TuiExitRefs",
    "run_tui",
]
