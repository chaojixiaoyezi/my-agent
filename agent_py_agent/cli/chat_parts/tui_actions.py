# LLM: 新job保原slash输入与显示摘要分离；活跃输入缺投影时仅携durable请求ID，claim/执行代次仍交宿主复核。
# LLM: 本模块是 TUI 按键处理器的副作用边界：Gateway 网络请求、后台线程、控制/补充消息持久对账器与
#   本地执行队列投递都在这里；tui_keybindings 只做按键注册与分派并显式导入这些入口。本模块运行时禁止
#   导入 tui_keybindings（避免循环），TuiCreateKeybindingsParams 仅作类型注解在 TYPE_CHECKING 下导入。
#   改动时同步检查 tui_keybindings 的调用点、tui_plugin_commands 的延迟导入和 test_tui_input 等测试的 monkeypatch 路径。
# 模块用途: 集中快捷键副作用动作；共享命令识别直接依赖slash_commands，不经过空转发模块。

from __future__ import annotations

import threading
from contextlib import nullcontext
from pathlib import Path
from queue import Full
from typing import TYPE_CHECKING, Any

from .control_runtime import ACTIVE_TURN_RETRY_INITIAL_SECONDS, ACTIVE_TURN_RETRY_MAX_SECONDS
from .plain_state import ChatJob
from .slash_commands import is_show_prompt_command
from .tui import _tui_handle_command
from .tui_interaction import TuiDraft
from .tui_params import TuiHandleCommandParams

if TYPE_CHECKING:
    from .tui_keybindings import TuiCreateKeybindingsParams


# LLM: 只读 tui_idle_poll_max_seconds；缺配置或非法值返回 0，由对账器回落到原 maximum_delay。
# 函数用途: 返回本地对账线程在 outbox 为空时的等待上限。
def _tui_idle_poll_seconds(agent: object) -> float:
    try:
        return float(getattr(getattr(agent, "config", None), "tui_idle_poll_max_seconds", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


# LLM: Gateway memory I/O may traverse or update durable owner state and must never block the
# prompt_toolkit input loop. The worker still calls the one shared slash dispatcher, so TUI and
# plain mode keep identical result wording and memory semantics.
# 函数用途: 在后台执行 /memory 与 /remember，让用户在慢磁盘或慢 Gateway 时仍可继续操作 TUI。
def _tui_submit_gateway_memory_command(
    event: Any,
    params: TuiCreateKeybindingsParams,
    text: str,
) -> bool:
    normalized = str(text or "").strip()
    if normalized != "/memory" and not normalized.startswith(("/memory ", "/remember ")):
        return False
    if not bool(getattr(params, "use_gateway", False)):
        return False
    if getattr(getattr(params, "agent", None), "gateway_client_only", False) is not True:
        return False
    runtime = _required_tui_runtime(params)
    app = event.app
    runtime.set_notice(
        "正在保存记忆…" if normalized.startswith("/remember ") else "正在读取记忆…",
        duration_seconds=2.0,
    )
    command_params = _handle_command_params(params, normalized)

    # LLM: The daemon owns no alternate state or retry loop; it invokes exactly one canonical
    # command and lets the memory transport report success, deterministic failure, or unknown.
    # 函数用途: 执行一次记忆命令并通知界面重绘，不占用输入线程。
    def execute() -> None:
        _tui_handle_command(params=command_params)
        app.invalidate()

    threading.Thread(
        target=execute,
        name="my-agent-tui-memory-command",
        daemon=True,
    ).start()
    return True


# LLM: 只透传与 worker 相同的本地控制引用；快捷键不按界面文本决定资源归属。
# 函数用途: 把输入状态收窄为命令所需的当前消息快照和控制依赖。
def _handle_command_params(params: TuiCreateKeybindingsParams, text: str) -> TuiHandleCommandParams:
    return TuiHandleCommandParams(
        user=text,
        agent=params.agent,
        args=params.args,
        runtime_inject=params.runtime_inject,
        prompt_files=params.prompt_files,
        use_gateway=params.use_gateway,
        paths=params.paths,
        state_lock=params.state_lock,
        is_running_ref=params.is_running_ref,
        pending_jobs_ref=params.pending_jobs_ref,
        running_prompt_ref=params.running_prompt_ref,
        running_request_id_ref=params.running_request_id_ref,
        local_run_ref=params.local_run_ref,
        running_started_at_ref=params.running_started_at_ref,
        shutting_down_ref=params.shutting_down_ref,
        stop_event=params.stop_event,
        assistant_outputs=params.assistant_outputs,
        current_session_id=params.current_session_id,
        tui_runtime=getattr(params, "tui_runtime", None),
    )


# LLM: Execution options are snapshotted at Enter time and then travel with either the local job or
# durable active-input outbox. A reconciler/restart must never read mutable CLI lists to rebuild them.
# 函数用途: 冻结当前 TUI 请求的注入、文件、保存、恢复和交互能力选项。
def _tui_execution_options(
    params: TuiCreateKeybindingsParams,
    *,
    include_chat_style: bool = True,
):
    from ...agent.gateway_parts.request_client import GatewayAskExecutionOptions

    return GatewayAskExecutionOptions(
        inject=tuple(str(item) for item in params.runtime_inject),
        cli_chat_style=include_chat_style,
        prompt_files=tuple(str(item) for item in params.prompt_files),
        save=not bool(getattr(params.args, "no_save", False)),
        include_prompt=False,
        resume_context=(
            getattr(params.args, "resume_context", None)
            if isinstance(getattr(params.args, "resume_context", None), bool)
            else None
        ),
        tool_approval=True,
        rich_transcript=True,
        tui_streaming=True,
        sealed_chunk_replay=True,
    )


def _tui_publish_and_queue(jobs, job, receipt):
    # TUI 也接受调用方提供的标准 Queue；主入口用同一个准入事务发布 UI 回执。
    publish_and_put = getattr(jobs, "put_with_receipt", None)
    if publish_and_put is None:
        receipt()
        jobs.put(job)
    else:
        publish_and_put(job, receipt)


# LLM: 用户块先于job进入唯一执行队列；原输入在slash解析前冻结，display_text只供显示，HTTP宿主仍重解析原命令。
# 函数用途: 构造含媒体refs和原始命令的任务，显示草稿并按当前快照排队，不让显示摘要成为机器来源。
def _tui_enqueue_job(
    params: TuiCreateKeybindingsParams,
    text: str,
    *,
    display_text: str | None = None,
    execution_options=None,
    inject_complete: bool = False,
) -> bool:
    from ...agent.conversation.models import new_id

    options = execution_options or _tui_execution_options(params)
    visible_text = str(display_text if display_text is not None else text)
    show_prompt, text = is_show_prompt_command(text)
    original_prompt = text
    job = ChatJob(
        user=text,
        show_prompt=show_prompt,
        inject=list(options.inject),
        cli_chat_style=options.cli_chat_style and options.cli_chat_style_projection_valid,
        prompt_files=list(options.prompt_files),
        request_id=new_id("chat"),
        original_prompt=original_prompt,
        display_text=visible_text,
        save=options.save,
        resume_context=options.resume_context,
        tool_approval=options.tool_approval,
        rich_transcript=options.rich_transcript,
        tui_streaming=options.tui_streaming,
        inject_complete=inject_complete,
        input_media=options.input_media,
    )
    runtime = _required_tui_runtime(params)
    with params.state_lock:
        queued = bool(params.is_running_ref[0]) or int(params.pending_jobs_ref_for_enqueue[0]) > 0
        try:
            _tui_publish_and_queue(
                params.jobs, job, lambda: runtime.enqueue_prompt(job.request_id, visible_text, queued=queued),
            )
        except Full as error:
            runtime.set_notice(str(error) or "CHAT_QUEUE_FULL：本条消息未入队，请稍后重新发送。", duration_seconds=4)
            return False
        params.pending_jobs_ref_for_enqueue[0] += 1
    return True


# LLM: Gateway 已创建原请求；本地只入观察队列，失败撤回去重预留与计数，让持久 outbox 重试同一 ID。
# 函数用途: 同一请求只接回一次观察 job；不二次提交文字，显示或队列异常不能吞掉后续重试。
def _tui_attach_gateway_job(
    params: TuiCreateKeybindingsParams,
    text: str,
    *,
    display_text: str,
    gateway_request_id: str,
    client_message_id: str,
    execution_options=None,
) -> None:
    request_id = str(gateway_request_id or "").strip()
    if not request_id:
        raise ValueError("queued active-turn input requires gateway_request_id")
    runtime = _required_tui_runtime(params)
    options = execution_options or _tui_execution_options(params)
    job = ChatJob(
        user=text,
        show_prompt=options.include_prompt,
        inject=list(options.inject),
        cli_chat_style=options.cli_chat_style and options.cli_chat_style_projection_valid,
        prompt_files=list(options.prompt_files),
        request_id=request_id,
        display_text=display_text,
        gateway_request_id=request_id,
        client_message_id=client_message_id,
        save=options.save,
        resume_context=options.resume_context,
        tool_approval=options.tool_approval,
        rich_transcript=options.rich_transcript,
        tui_streaming=options.tui_streaming,
        inject_complete=True,
    )
    if not runtime.claim_gateway_job_attachment(request_id):
        return
    def receipt():
        runtime.register_gateway_request(request_id)
        runtime.enqueue_prompt(request_id, display_text, queued=True, observed=True)

    try:
        with params.state_lock:
            _tui_publish_and_queue(params.jobs, job, receipt)
            params.pending_jobs_ref_for_enqueue[0] += 1
    except Full:
        runtime.release_gateway_job_attachment(request_id)
        raise
    except Exception:
        runtime.release_gateway_request(request_id, completed=False)
        runtime.release_gateway_job_attachment(request_id)
        raise


# LLM: Mutating Gateway slash controls enter a durable operation outbox before HTTP. `/btw` binds
# an exact live turn; Esc during manual Compact binds that typed control message instead of falling
# through to a foreground/background task. 会话运行时 does not expose manual Compact during an active
# task, so the client must reject that state before persisting an outbox row or starting animation;
# automatic in-turn Compact is a separate runtime path. Ambiguous task sets still fail closed.
# IM 专用的 /admin、/approve、/deny 在写 outbox 之前本地拒绝。
# 函数用途: 展示同源上下文，或持久提交带精确回合/Compact 目标的 TUI 控制命令；任务运行中不显示假的手动压缩动画；单独 /model、/effort 留给本地菜单。
def _tui_submit_control_operation(
    params: TuiCreateKeybindingsParams,
    text: str,
    *,
    on_admitted=None,
    on_persisted=None,
) -> bool:
    if not bool(getattr(params, "use_gateway", False)):
        return False
    command, handled = _tui_control_or_im_only_refusal(params, text)
    if handled or command is None:
        return handled
    if not command.valid:
        if command.kind == "stop":
            _required_tui_runtime(params).write_console(command.usage)
            return True
        return False
    if (command.kind, command.operation) == ("model", "view") or str(text or "").strip() == "/effort":
        return False  # 单独 /model、/effort 由 TUI 本地菜单处理（菜单选中后再发带参数的形式）；带参数的文字形式发给 Gateway。
    if command.kind == "context":
        from .tui_block_renderer import render_tui_context_usage_report

        runtime = _active_tui_runtime(params)
        status = runtime.store.snapshot().status
        runtime.write_console(
            render_tui_context_usage_report(
                status.context_usage,
                compact_count=status.compact_count,
            )
        )
        return True
    runtime = _required_tui_runtime(params)
    if command.kind == "compact":
        with params.state_lock:
            foreground_active = bool(params.is_running_ref[0])
        background_active_reader = getattr(runtime, "has_active_background_task", None)
        background_active = bool(
            callable(background_active_reader) and background_active_reader()
        )
        if foreground_active or background_active:
            runtime.write_console(
                "当前任务仍在运行；请等本轮完成或先使用 /stop，再执行 /compact。"
            )
            return True
    target_control_message_id = ""
    if command.kind == "stop" and command.operation not in {"session", "thread"}:
        target_control_message_id = runtime.active_manual_compact_control_message_id()
    binding = _tui_control_target(params, command, target_control_message_id)
    if binding is None:
        return True
    expected_turn_id, expected_execution = binding
    from ...agent.conversation.models import new_id
    from .tui_control_delivery import TuiControlOperationEntry

    message_id = new_id("control")
    entry = TuiControlOperationEntry(
        message_id=message_id,
        command_text=str(text or "").strip(),
        command_kind=command.kind,
        expected_turn_id=expected_turn_id,
        target_control_message_id=target_control_message_id,
        expected_execution=expected_execution,
    )

    # LLM: The control command becomes visible only after the exact outbox row
    # is durable. This callback is presentation-only; it cannot submit a model
    # prompt or become a second command dispatcher.
    def on_control_persisted(persisted) -> None:
        if command.kind in {"compact", "goal"}:
            runtime.publish_control_command_input(persisted.message_id, persisted.command_text)
        if command.kind == "compact":
            runtime.publish_manual_compact_started(persisted.message_id)
        if command.kind == "steer":
            runtime.enqueue_active_turn_input(persisted.message_id, str(command.value or "").strip())
            runtime.set_notice("补充消息已排队，等待当前回合安全点接收…", duration_seconds=2.5)
        if command.kind == "stop":
            runtime.set_notice("停止命令已排队，等待 Gateway 确认…", duration_seconds=2.5)
        if on_persisted is not None:
            on_persisted(persisted.message_id)

    try:
        reconciler = _ensure_control_operation_reconciler(params)
        from .tui_control_delivery import is_session_setting

        if is_session_setting(entry):
            reconciler.enqueue_setting(entry)
        elif command.kind in {"compact", "goal", "steer", "stop"}:
            reconciler.enqueue_background(entry, on_control_persisted)
        else:
            reconciler.enqueue_background(entry)
    except Exception:
        if command.kind not in {"steer", "stop"}:
            if area := getattr(params, "input_area", None):
                area.text = str(text)
                area.buffer.cursor_position = len(area.text)
        runtime.set_notice(
            "控制操作无法保存，命令未发送",
            duration_seconds=2.5,
        )
        return True
    if on_admitted is not None:
        on_admitted(message_id)
    # 会话运行时 的 /status 会立即落一张稳定状态卡；异步刷新不会再把“正在刷新”
    # 留在 footer。这里的状态快照仍由 Gateway 返回，但只读查询不显示成待确认
    # 的副作用操作，避免空闲 TUI 在下一次重绘前一直挂着误导性提示。
    if command.kind not in {"status", "steer", "stop"}:
        runtime.set_notice("正在确认控制操作…", duration_seconds=1.2)
    return True


# LLM: /admin、/approve、/deny 只属于 IM 私聊：在写控制 outbox、发 Gateway 之前本地拒绝并显示原因，密码不落盘也不离开输入框。
#   返回 (解析结果, 是否已处理)；其余命令原样交回调用方继续走持久控制流程。
# 函数用途: 解析一条 TUI 控制命令，并就地拒绝 IM 专用的管理员命令。
def _tui_control_or_im_only_refusal(params: TuiCreateKeybindingsParams, text: str):
    from ...agent.conversation.control_commands import (
        ConversationControlCommand,
        parse_conversation_control,
    )
    from .control_runtime import im_only_control_result, retired_delegate_result

    command = parse_conversation_control(text, reject_unknown_slash=True, allow_scoped_stop=True)
    migration = retired_delegate_result(command, text=text)
    if migration is not None:
        _required_tui_runtime(params).write_console(migration.message)
        return ConversationControlCommand('delegate'), True
    if command is not None and command.kind in {"space", "team"}:
        from ...agent.conversation.control_commands import retired_business_command_result

        _required_tui_runtime(params).write_console(retired_business_command_result(command).message)
        return command, True
    refused = im_only_control_result(command) if command is not None else None
    if refused is None:
        return command, False
    _required_tui_runtime(params).write_console(refused.message)
    return command, True


# LLM: A single durable reconciler owns every TUI control retry. It reuses the saved message id,
# freezes the exact turn snapshot, and switches permanently to GET after receiving operation_id.
# 函数用途: 创建或取得本会话控制命令对账器，并连接 Gateway 提交、查询与界面回调。
# LLM: 控制目标只取 Gateway 投影；本地观察 job 只决定是否需要等待绑定，不能给出目标身份。
# 函数用途: 分离活动回合绑定、空闲整任务控制与手动 Compact 控制，缺失执行绑定时显示明确提示。
def _tui_control_target(params, command, compact_id):
    if command.kind not in {"steer", "stop"}:
        return "", None
    if command.operation in {"session", "thread"}:
        return "", None
    runtime = _required_tui_runtime(params)
    expected = runtime.execution_target()
    turn_id = str((expected or {}).get("turn_id") or "")
    requires_binding = command.kind == "steer" or command.operation == "interrupt"
    if requires_binding and not turn_id and not compact_id:
        runtime.set_notice("当前没有可精确绑定的运行回合，命令未发送", duration_seconds=2.5)
        return None
    return turn_id, expected


# LLM: 单一控制对账器冻结客户端消息 ID 与执行快照，有 operation_id 后只读查询。
# 函数用途: 创建或取得本会话控制命令对账器，并连接 Gateway 提交、查询与界面回调。
def _ensure_control_operation_reconciler(
    params: TuiCreateKeybindingsParams,
):
    existing = getattr(params, "control_operation_reconciler", None)
    if existing is not None:
        return existing
    from ...agent.conversation.control_commands import (
        parse_conversation_control,
        unconfirmed_stop_message,
    )
    from .control_runtime import (
        ChatControlExecution,
        ChatControlState,
        execute_chat_control,
        request_gateway_control_status,
    )
    from .tui_control_delivery import (
        ControlRetryNotice,
        TuiControlOperationReconciler,
        tui_control_operation_outbox_path,
    )

    def publish_status_sync(ok: bool) -> None:
        notice_kind = "gateway_status_busy"
        if ok:
            runtime.clear_notice(expected_kind=notice_kind)
        elif not runtime.notice() or runtime.notice_kind() == notice_kind:
            runtime.set_notice("Gateway 状态暂未同步。", duration_seconds=3.0, notice_kind=notice_kind)

    # LLM: Every POST rebuilds only from the persisted row and reuses its exact client message id.
    # 函数用途: 用持久控制行向 Gateway 提交或安全重放同一命令。
    def submit(entry):
        if entry.model_payload is not None and not params.use_gateway:
            from ...agent.conversation.control_commands import ConversationControlResult
            from .tui_model_menu import _request_data_sync

            data = _request_data_sync(params.agent, params.current_session_id, "select", entry.model_payload)
            return ConversationControlResult("model", bool(data.get("ok")), str(data.get("message") or "模型选择已保存。"),
                                             control_state="completed", details=data)
        command = parse_conversation_control(entry.command_text, reject_unknown_slash=True, allow_scoped_stop=True)
        if command is None or not command.valid or command.kind != entry.command_kind:
            from ...agent.conversation.control_commands import ConversationControlResult

            return ConversationControlResult(
                entry.command_kind,
                False,
                "持久控制命令已损坏，未发送。",
                control_state="conflict",
            )
        execution = ChatControlExecution(
            agent=params.agent,
            use_gateway=True,
            tui_streaming=True,
            stop_expires_at=entry.stop_expires_at, setting_expires_at=entry.setting_expires_at,
            on_status_sync=publish_status_sync if command.kind == "status" else None,
            state=ChatControlState(
                running=bool(entry.expected_turn_id),
                queued_count=0,
                prompt="",
                started_at=0.0,
                session_id=str(params.current_session_id or "default"),
                request_id=entry.expected_turn_id,
                expected_execution=entry.expected_execution,
                model_payload=entry.model_payload,
            ),
        )
        return execute_chat_control(
            execution,
            command,
            message_id=entry.message_id,
            target_control_message_id=entry.target_control_message_id,
        )

    # LLM: Status requests use only the persisted server operation id and cannot resend command text.
    # 函数用途: 只读查询一条 Gateway 控制操作回执。
    def status(operation_id: str):
        return request_gateway_control_status(
            ChatControlExecution(
                agent=params.agent,
                use_gateway=True,
                tui_streaming=True,
                state=ChatControlState(
                    running=False,
                    queued_count=0,
                    prompt="",
                    started_at=0.0,
                    session_id=str(params.current_session_id or "default"),
                ),
            ),
            operation_id,
        )

    runtime = _required_tui_runtime(params)

    # LLM: Restart restoration may replay the exact persisted Goal/Compact
    # command as a display block; execution and result authority stay in the
    # same outbox/server receipt and are never inferred from that text.
    # 函数用途: TUI 重启时恢复尚未对账的命令显示，并提示控制操作仍在确认。
    def on_restore(entry) -> None:
        if entry.command_kind == "goal":
            runtime.publish_control_command_input(
                entry.message_id,
                entry.command_text,
            )
        if entry.command_kind == "compact":
            runtime.publish_control_command_input(
                entry.message_id,
                entry.command_text,
            )
            runtime.publish_manual_compact_started(entry.message_id)
        elif entry.command_kind == "steer":
            command = parse_conversation_control(
                entry.command_text,
                reject_unknown_slash=True,
            )
            if command is not None and command.valid:
                try:
                    runtime.enqueue_active_turn_input(
                        entry.message_id,
                        str(command.value or "").strip(),
                    )
                except KeyError:
                    pass
        runtime.set_notice("Restoring control confirmation…", duration_seconds=2.0)

    # LLM: 命令完成与历史变更是独立类型化事实；ok只表示无错误，空历史无操作也可成功。
    # 只有正数canonical代次才能推进可见压缩边界；新会话只按成功的结构化reset回执清屏，文案不改状态。
    # 函数用途: 只按结构化成功回执重置新会话视图；压缩则按真实代次刷新，不根据文案猜状态。
    def on_complete(entry, result) -> None:
        if entry.command_kind == "new":
            details = result.details or {}
            if result.ok and details.get("view_reset") is True and details.get("thread_id"):
                runtime.publish_conversation_reset(details["thread_id"])
                params.assistant_outputs.clear()
            runtime.write_console(result.message or "新会话操作已结束。")
            return
        if entry.command_kind == "stop":
            # 后台主回合已经让出时没有 turn_interrupted 事件；只用短 notice 会在
            # 子代理名单刷新前消失，让用户看不出 /stop 是否生效。沿用 会话运行时 的
            # 稳定历史反馈：只投影服务端回执，不据文案猜测任何 run 已到终态。
            runtime.write_console(result.message or unconfirmed_stop_message())
            return
        if entry.command_kind == "steer":
            if result.delivery_status == "accepted":
                runtime.promote_active_turn_inputs(
                    (entry.message_id,),
                    request_id=entry.expected_turn_id,
                )
                runtime.set_notice("补充消息已进入当前回合", duration_seconds=2.0)
            else:
                runtime.cancel_active_turn_input(entry.message_id)
                runtime.write_console(result.message or "补充消息未进入当前回合。")
            return
        if entry.command_kind == "compact":
            generation = (
                result.status.compact_generation
                if result.ok and result.status is not None
                else None
            )
            runtime.publish_manual_compact_terminal(
                entry.message_id,
                succeeded=result.ok,
                interrupted=result.error_code == "COMPACT_INTERRUPTED",
            )
            if generation is not None and generation > 0:
                runtime.publish_compact_boundary(
                    generation,
                    text=result.message,
                )
                return
        runtime.write_console(result.message or "控制命令已完成。")

    # LLM: Terminal uncertainty is never rendered as success or retried with a fresh id.
    # 函数用途: 告知用户控制副作用无法确认且系统不会自动重复执行。
    def on_terminal_unknown(entry, result) -> None:
        if entry.command_kind == "status" and runtime.notice_kind() == "gateway_status_busy":
            return
        if entry.command_kind == "stop":
            runtime.write_console(result.message or unconfirmed_stop_message())
            return
        if entry.command_kind == "compact":
            runtime.publish_manual_compact_terminal(
                entry.message_id,
                succeeded=False,
            )
        runtime.set_notice(
            result.message or "Control result is unknown · not repeated",
            duration_seconds=3.0,
        )

    # LLM: Id conflicts are quarantined; the client cannot bypass them by silently making a new id.
    # 函数用途: 提示控制消息身份冲突并停止自动重试。
    def on_conflict(entry) -> None:
        if entry.command_kind == "steer":
            runtime.cancel_active_turn_input(entry.message_id)
        if entry.command_kind == "compact":
            runtime.publish_manual_compact_terminal(
                entry.message_id,
                succeeded=False,
            )
        runtime.set_notice("Control identity conflict · not repeated", duration_seconds=3.0)

    # LLM: 暂停落盘与运输退避不同；暂停必须显示真实恢复动作，不谎称还在自动重试。
    # 函数用途: 展示控制错误，有限保存尝试耗尽后提示 F8 恢复同一输入。
    def on_error(_error: BaseException) -> None:
        from .tui_setting_enqueue import SettingPersistencePaused

        if isinstance(_error, ControlRetryNotice):
            runtime.set_notice(str(_error), duration_seconds=5.0)
            return
        if isinstance(_error, SettingPersistencePaused):
            runtime.write_console(str(_error))
            runtime.set_notice(str(_error), duration_seconds=30)
            return
        runtime.set_notice("Control confirmation is retrying…", duration_seconds=2.5)

    reconciler = TuiControlOperationReconciler(
        path=tui_control_operation_outbox_path(
            params.paths.root if params.use_gateway else Path(params.agent.config.session_workspace),
            params.current_session_id,
        ),
        submit=submit,
        status=status,
        on_restore=on_restore,
        on_complete=on_complete,
        on_terminal_unknown=on_terminal_unknown,
        on_conflict=on_conflict,
        on_error=on_error,
        stop_event=params.stop_event,
        initial_delay=ACTIVE_TURN_RETRY_INITIAL_SECONDS,
        maximum_delay=ACTIVE_TURN_RETRY_MAX_SECONDS,
        idle_delay=_tui_idle_poll_seconds(params.agent),
    )
    params.control_operation_reconciler = reconciler
    return reconciler


# LLM: 前后台共用稳定输入ID与持久回执；仅缺目标时用durable请求ID，已知完成前台不送插话；不以本地空闲否定远端活动。
# 函数用途: 普通 Enter 进入当前主代理的安全点；只在明确拒绝或已排队时回到原任务队列。
def _tui_submit_active_turn_input(
    params: TuiCreateKeybindingsParams,
    text: str,
    *,
    display_text: str,
    execution_options=None,
) -> bool:
    if not params.use_gateway:
        return False

    show_prompt, _ordinary_text = is_show_prompt_command(text)
    if show_prompt:
        return False
    runtime = _required_tui_runtime(params)
    expected_execution = runtime.execution_target()
    expected_turn_id = str((expected_execution or {}).get("turn_id") or "")
    with getattr(params, "state_lock", nullcontext()):
        running = bool(getattr(params, "is_running_ref", [False])[0])
        request_id = str(getattr(params, "running_request_id_ref", [""])[0] or "")
    if running and request_id and not expected_execution and not expected_turn_id:
        # 本地running可能只是等待准入；已发布目标优先，缺失时才交请求ID给宿主复核。
        expected_turn_id, expected_execution = request_id, None
    if not expected_turn_id:
        return False
    if ((expected_execution is None or expected_execution.get("kind") == "request")
            and runtime.clear_completed_execution_target(expected_turn_id)):
        # 完成可能先于worker清running refs；两种快照都不能把下一条消息送给已结束的前台。
        return False
    if not callable(getattr(params.agent, "request_active_turn_input", None)):
        return False
    from ...agent.conversation.models import new_id

    message_id = new_id("steer")
    runtime.enqueue_active_turn_input(message_id, display_text)
    from .tui_input_delivery import TuiActiveInputOutboxEntry

    if execution_options is None:
        execution_options = _tui_execution_options(params, include_chat_style=True)
    reconciler = _ensure_active_input_reconciler(params)
    try:
        reconciler.enqueue(
            TuiActiveInputOutboxEntry(
                message_id=message_id,
                expected_turn_id=expected_turn_id,
                text=text,
                display_text=display_text,
                execution_options=execution_options,
                expected_execution=expected_execution,
            )
        )
    except Exception:
        runtime.cancel_active_turn_input(message_id)
        if execution_options.input_media:
            raise
        runtime.set_notice("Delivery state needs attention · queued next", duration_seconds=2.5)
        return False
    runtime.set_notice("Confirming delivery…", duration_seconds=1.2)
    return True


# LLM: One reconciler and one durable outbox own every uncertain input for this TUI session. The
# instance is created during keymap setup so restart recovery works before the next user message.
# 函数用途: 创建或取得会话级补充消息对账器，并接好 UI 与现有 Gateway job 队列回调。
def _ensure_active_input_reconciler(
    params: TuiCreateKeybindingsParams,
):
    existing = getattr(params, "active_input_reconciler", None)
    if existing is not None:
        return existing
    from ..chat_client_context import ActiveTurnInputDelivery, ActiveTurnInputResult
    from .tui_input_delivery import (
        TuiActiveInputReconciler,
        tui_active_input_outbox_path,
    )

    submit_method = getattr(params.agent, "request_active_turn_input", None)
    status_method = getattr(params.agent, "request_active_turn_input_status", None)

    # LLM: Submission callback always reuses the persisted message and expected-turn ids.
    # 函数用途: 向 Gateway 提交或重放同一条待确认消息。
    def submit(entry):
        if not callable(submit_method):
            return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN)
        try:
            result = submit_method(
                params.current_session_id,
                message=entry.text,
                message_id=entry.message_id,
                expected_turn_id=entry.expected_turn_id,
                execution_options=entry.execution_options,
                **({"expected_execution": entry.expected_execution} if entry.expected_execution is not None else {}),
            )
        except Exception:
            return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN)
        return (
            result
            if isinstance(result, ActiveTurnInputResult)
            else ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN)
        )

    # LLM: Once the stable ingress id is known, status polling is read-only and cannot duplicate text.
    # 函数用途: 查询 Gateway 普通消息持久回执。
    def status(request_id: str):
        if not callable(status_method):
            return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN, request_id=request_id)
        try:
            result = status_method(request_id)
        except Exception:
            return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN, request_id=request_id)
        return (
            result
            if isinstance(result, ActiveTurnInputResult)
            else ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN, request_id=request_id)
        )

    runtime = _required_tui_runtime(params)

    # LLM: Restart restoration recreates only the local pending block; transport identity remains in
    # the durable outbox.
    # 函数用途: TUI 重启后恢复一条“正在确认”显示。
    def on_restore(entry) -> None:
        try:
            runtime.enqueue_active_turn_input(entry.message_id, entry.display_text)
        except KeyError:
            pass

    # LLM: Durable consumed status repairs a missed stream event using the original exact turn.
    # 函数用途: 将已消费补充消息移入当前回合历史。
    def on_accepted(entry) -> None:
        runtime.promote_active_turn_inputs(
            (entry.message_id,),
            request_id=entry.expected_turn_id,
        )
        runtime.set_notice("Added to current turn", duration_seconds=1.2)

    # LLM: 接回依据原 Gateway ID 幂等；显示等待行可能已被前一次失败撤下，不能拿它决定是否接回或完成 outbox。
    # 函数用途: 撤下插入等待项并接回原排队请求，显示失败后的重试仍补齐同一个观察 job。
    def on_queued(entry, request_id: str) -> None:
        runtime.cancel_active_turn_input(entry.message_id)
        _tui_attach_gateway_job(
            params,
            entry.text,
            display_text=entry.display_text,
            gateway_request_id=request_id,
            client_message_id=entry.message_id,
            execution_options=entry.execution_options,
        )
        runtime.set_notice("Current turn ended · queued next", duration_seconds=1.8)

    # 拒绝回执确认 Gateway 未接纳，允许本地接回。去重凭据跨 /new 生效。
    def on_rejected(entry) -> None:
        attachment_id = f"steer-requeue:{entry.message_id}"
        if not runtime.claim_gateway_job_attachment(attachment_id):
            return
        try:
            admitted = _tui_enqueue_job(
                params,
                entry.text,
                display_text=entry.display_text,
                execution_options=entry.execution_options,
                inject_complete=True,
            )
            if not admitted:
                raise Full("CHAT_QUEUE_FULL：本地观察队列已满，等待原消息重试。")
        except Exception:
            runtime.release_gateway_job_attachment(attachment_id)
            raise
        runtime.cancel_active_turn_input(entry.message_id)
        runtime.set_notice("Current turn ended · queued next", duration_seconds=1.8)

    def on_payload_too_large(entry, limit: int | None) -> None:
        runtime.cancel_active_turn_input(entry.message_id)
        bound = f"网关的 {limit} 字节上限" if limit is not None else "网关的请求大小上限"
        # 异步拒收时保留用户正在编辑的新草稿。提交入口已经将展开后的完整正文写入输入历史。
        runtime.write_console(
            f"消息超过{bound}，未发送。按 Ctrl+R 搜索原文，按 Esc 或 Tab 返回编辑，缩短后重发。"
        )

    # LLM: Reusing one immutable client id with another payload is quarantined. Retrying or queueing
    # the conflicting text would bypass the idempotency authority and create a second side effect.
    # 函数用途: 撤下冲突消息的等待显示并提示用户重新输入，不自动创建新任务。
    def on_conflict(entry) -> None:
        runtime.cancel_active_turn_input(entry.message_id)
        runtime.set_notice("Message identity conflict · please send again", duration_seconds=3.0)

    # LLM: G2b 鉴权拒绝是确定性的：重排、重发都不会成功。这里不再把消息排到下一轮，只撤下等待项并
    #   按结构化原因码提示用户怎么办；持久条目由 reconciler 的 _finish 收成终态，重启后不再重发。
    # 函数用途: 提示本机凭据被 Gateway 拒绝，并告知重启客户端。
    def on_auth_rejected(entry, reason_code: str) -> None:
        runtime.cancel_active_turn_input(entry.message_id)
        if reason_code == "LOCAL_CREDENTIAL_REQUIRED":
            runtime.set_notice(
                "Gateway 拒绝了这个请求：本机凭据无效或缺失。请重启客户端让它重新读取凭据。",
                duration_seconds=5.0,
            )
        else:
            runtime.set_notice(
                "Gateway 拒绝了这个请求（鉴权失败）。请重启客户端；若仍失败，检查本机凭据。",
                duration_seconds=5.0,
            )

    # LLM: Server terminal_unknown is final but not a rejection: resending or queueing could deliver twice.
    # Only the local pending row is removed and one history line records the unconfirmed outcome.
    # 函数用途: 停止等待这条补充消息，并在历史里标明它最终未获模型确认、不会自动重发。
    def on_unconfirmed(entry) -> None:
        runtime.cancel_active_turn_input(entry.message_id)
        runtime.write_console(_steer_unconfirmed_notice(entry.display_text))

    # LLM: Disk/corruption errors must not kill the sole reconciler silently; the durable row stays
    # untouched while the user receives a non-authoritative diagnostic notice.
    # 函数用途: 提示补充消息对账暂时失败，后台继续按退避重试。
    def on_error(_error: BaseException) -> None:
        runtime.set_notice("Delivery confirmation is retrying…", duration_seconds=2.5)

    reconciler = TuiActiveInputReconciler(
        path=tui_active_input_outbox_path(params.paths.root, params.current_session_id),
        submit=submit,
        status=status,
        on_restore=on_restore,
        on_accepted=on_accepted,
        on_queued=on_queued,
        on_rejected=on_rejected,
        on_auth_rejected=on_auth_rejected,
        on_payload_too_large=on_payload_too_large,
        on_conflict=on_conflict,
        on_unconfirmed=on_unconfirmed,
        on_error=on_error,
        stop_event=params.stop_event,
        initial_delay=ACTIVE_TURN_RETRY_INITIAL_SECONDS,
        maximum_delay=ACTIVE_TURN_RETRY_MAX_SECONDS,
        idle_delay=_tui_idle_poll_seconds(params.agent),
    )
    params.active_input_reconciler = reconciler
    return reconciler


# LLM: runtime 缺失是主链接线错误，不能退回 `_cprint` 建立第二 transcript。
# 函数用途: 校验并取得 typed TUI runtime。
def _required_tui_runtime(params: TuiCreateKeybindingsParams):
    from .tui_runtime import TuiRuntime

    if not isinstance(params.tui_runtime, TuiRuntime):
        raise TypeError("TuiCreateKeybindingsParams.tui_runtime must be TuiRuntime")
    return params.tui_runtime


# LLM: Agent navigation may select a child display runtime, but the root runtime
# remains the only worker/queue runtime. Callers use this helper for visible notices
# and child guidance receipts only.
# 函数用途: 返回当前代理页面对应的 typed TUI runtime。
def _active_tui_runtime(params: TuiCreateKeybindingsParams):
    reader = getattr(getattr(params, "agent_navigation", None), "active_runtime", None)
    runtime = reader() if callable(reader) else _required_tui_runtime(params)
    from .tui_runtime import TuiRuntime

    if not isinstance(runtime, TuiRuntime):
        raise TypeError("active agent runtime must be TuiRuntime")
    return runtime


# LLM: A child input gets one stable client id and an idempotent Gateway mailbox
# submission. HTTP acceptance leaves the pending row visible; only the child
# provider-consumed event may promote it into transcript history. Network
# uncertainty retries only that same id and never creates a main-agent ChatJob.
# 函数用途: 将普通自然语言排进当前子代理，并一直显示到模型真正收到为止。
def _tui_submit_agent_input(
    event,
    params: TuiCreateKeybindingsParams,
    *,
    run_id: str,
    text: str,
    display_text: str,
) -> None:
    from ...agent.conversation.models import new_id

    message_id = new_id("agent-steer")
    runtime = _active_tui_runtime(params)
    runtime.enqueue_active_turn_input(message_id, display_text)
    sender = getattr(params.agent, "request_agent_guidance", None)
    if not callable(sender):
        runtime.cancel_active_turn_input(message_id)
        runtime.set_notice("当前连接不支持子代理插话", duration_seconds=2.5)
        _restore_failed_agent_input(event.app, params, text)
        return
    app = event.app

    # LLM: The retry loop is bounded by the TUI stop event and reuses the exact
    # idempotency identity. Only a structured success removes the pending receipt.
    # 函数用途: 在后台确认补充消息已进入子代理消息箱，或把明确失败的正文恢复到输入框。
    def deliver() -> None:
        delay = ACTIVE_TURN_RETRY_INITIAL_SECONDS
        while not params.stop_event.is_set():
            try:
                result = sender(
                    params.current_session_id,
                    run_id=run_id,
                    message=text,
                    message_id=message_id,
                )
            except Exception:
                result = {"ok": False, "http_status": 0}
            if isinstance(result, dict) and result.get("ok") is True:
                # Gateway 回执只证明消息箱已接受；保持 pending，等待 child
                # provider-consumed 事件按同一 message_id 原子提升为用户消息。
                runtime.set_notice(
                    _agent_guidance_sent_notice(display_text),
                    duration_seconds=2.5,
                )
                app.invalidate()
                return
            status = _safe_http_status(result)
            if status in {0, 500, 502, 503, 504}:
                runtime.set_notice("正在确认子代理消息…", duration_seconds=2.0)
                if params.stop_event.wait(delay):
                    return
                delay = min(ACTIVE_TURN_RETRY_MAX_SECONDS, delay * 2.0)
                continue
            runtime.cancel_active_turn_input(message_id)
            code = str(result.get("error_code") or "") if isinstance(result, dict) else ""
            runtime.set_notice(
                "子代理已结束，消息未发送"
                if code == "AGENT_ALREADY_TERMINAL"
                else "消息未发送，已恢复到输入框",
                duration_seconds=2.8,
            )
            _restore_failed_agent_input(app, params, text)
            return

    # 先发布“正在确认”再启动 worker，避免极快回执先写入
    # “已排队”后又被主线程的旧状态覆盖。
    runtime.set_notice("正在确认子代理消息…", duration_seconds=1.2)
    threading.Thread(target=deliver, daemon=True).start()
    app.invalidate()


# LLM: Terminal history line for a server terminal_unknown steer. The preview only identifies the
# message for the user; it carries no delivery authority and never triggers a resend.
# 函数用途: 生成“插话最终未获模型确认、不会自动重发”的历史提示，附一段简短原文便于辨认。
def _steer_unconfirmed_notice(text: str) -> str:
    preview = " ".join(str(text or "").split())
    if len(preview) > 32:
        preview = preview[:31].rstrip() + "…"
    base = "插话未获模型确认，已停止等待，不会自动重发；如仍需要请重新发送"
    return f"{base}：{preview}" if preview else base


# LLM: The acknowledgement is a bounded preview of one mailbox-accepted but not
# yet provider-consumed child input. It carries no delivery or reply authority.
# 函数用途: 提示消息已进入子代理排队区，稍后由结构化消费事件收口。
def _agent_guidance_sent_notice(text: str) -> str:
    preview = " ".join(str(text or "").split())
    if len(preview) > 32:
        preview = preview[:31].rstrip() + "…"
    return f"已排队给当前子代理：{preview}" if preview else "已排队给当前子代理"


# LLM: Failed delivery restoration runs on the prompt_toolkit event loop. It
# never overwrites text the user typed while the network request was pending.
# `_set_input_draft` 是按键层共享的输入框投影，留在 tui_keybindings；这里在事件循环回调内
# 延迟导入，避免 tui_actions 在模块加载时反向导入 tui_keybindings 形成循环。
# 函数用途: 明确未投递时把原消息放回空输入框，非空时留在正文中供用户复制。
def _restore_failed_agent_input(
    app: object,
    params: TuiCreateKeybindingsParams,
    text: str,
) -> None:
    def restore() -> None:
        from .tui_keybindings import _set_input_draft

        if not str(params.input_area.text or ""):
            _set_input_draft(params, TuiDraft(text, len(text)))
        else:
            _active_tui_runtime(params).write_console(
                "上一条给子代理的消息未发送，请重新提交。"
            )
        app.invalidate()

    loop = getattr(app, "loop", None)
    schedule = getattr(loop, "call_soon_threadsafe", None)
    if callable(schedule):
        schedule(restore)
    else:
        restore()


# LLM: Esc in a child view submits one exact run cancellation on a background
# thread. It never calls the root `/stop` path or uses the row index as identity.
# 函数用途: 停止当前正在查看的子代理，并立即给用户可见反馈。
def _dispatch_agent_interrupt(
    event,
    params: TuiCreateKeybindingsParams,
    run_id: str,
) -> None:
    from ...agent.conversation.models import new_id

    runtime = _active_tui_runtime(params)
    requester = getattr(params.agent, "request_agent_stop", None)
    if not callable(requester):
        runtime.set_notice("当前连接不支持停止子代理", duration_seconds=2.5)
        event.app.invalidate()
        return
    operation_id = new_id("agent-stop")
    runtime.set_notice("正在停止当前子代理…", duration_seconds=2.0)
    app = event.app

    # LLM: The server's canonical cancellation result is the only completion
    # signal; client-side notice text never changes run status.
    # 函数用途: 在后台发送停止请求并显示确认结果。
    def stop_agent() -> None:
        try:
            result = requester(
                params.current_session_id,
                run_id=run_id,
                operation_id=operation_id,
            )
        except Exception:
            result = {"ok": False}
        if isinstance(result, dict) and result.get("ok") is True:
            status = str(result.get("status") or "").strip()
            message = (
                "这个子代理已经停止"
                if status == "already_terminal"
                else "停止请求已接收，正在收口…"
            )
            runtime.set_notice(message, duration_seconds=2.4)
        else:
            runtime.set_notice(
                "停止结果暂时无法确认；系统没有自动重复执行",
                duration_seconds=3.0,
            )
        app.invalidate()

    threading.Thread(target=stop_agent, daemon=True).start()
    event.app.invalidate()


# LLM: HTTP status is transport metadata only and cannot decide child lifecycle.
# 函数用途: 安全读取薄客户端返回的 HTTP 状态码。
def _safe_http_status(value: object) -> int:
    try:
        return int(value.get("http_status") or 0) if isinstance(value, dict) else 0
    except (TypeError, ValueError):
        return 0


# LLM: Gateway 停止键沿原控制回执，已绑定的执行身份交服务端核对。
# 函数用途: 显示停止反馈并派发当前线程停止，本地直连仍使用原中断入口。
def _dispatch_active_interrupt(event, params: TuiCreateKeybindingsParams) -> None:
    if not params.use_gateway:
        _required_tui_runtime(params).request_interrupt()
        event.app.invalidate()
        _tui_handle_command(params=_handle_command_params(params, "/interrupt"))
        return
    _required_tui_runtime(params).request_interrupt()
    _tui_submit_control_operation(params, "/stop")
    event.app.invalidate()
