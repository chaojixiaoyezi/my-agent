
# LLM: chat 分派读取公共 command_catalog，不再声明命令目录；执行权仍归原 typed parser、权限与显式 handler。
# 模块用途: 渲染公共帮助并处理当前界面的控制、记忆和提示文件命令，错误插件输入在普通聊天前结束。

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from ...agent.command_catalog import (
    COMMAND_INDEX,
    CommandAccessContext,
    decode_slash_v1_input,
    render_command_help,
    system_slash_command_name,
    unavailable_command_message,
)
from ...agent.conversation.control_commands import (
    parse_conversation_control,
)
from ...agent.plugin_commands import plugin_namespace
from .plugin_command_client import PluginCommandClient
from .slash_command_types import SlashCommandContext


# LLM: 帮助与 IM 控制共用角色/入口声明，文案不能反向决定解析与执行；本机静态常量只表示管理员 local 入口。
# 函数用途: 为 plain/TUI 生成同一份中文帮助，并准确标示尚未开放的命令。
def _render_chat_help_text() -> str:
    return render_command_help(CommandAccessContext("local", True)) + "\n"


CHAT_HELP_TEXT = _render_chat_help_text()


SlashHandler = Callable[[str, SlashCommandContext, bool], bool | None]


# LLM: 所有显式命令先经现有 handler；返回已处理后，TUI/plain 不得再把原输入当作聊天或活动插话。
# 函数用途: 顺序分派当前界面支持的命令，执行副作用仍由各原处理器负责。
def handle_common_slash_command(
    user: str,
    *,
    ctx: SlashCommandContext,
    include_plain_help: bool = False,
) -> bool:
    if user.strip().casefold() == "logout":
        ctx.print_line(unavailable_command_message("logout"))
        return True
    handlers: tuple[SlashHandler, ...] = (
        _handle_help_command,
        _handle_sessions_command,
        _handle_tell_command,
        _handle_permissions_command,
        _handle_plugin_command,
        _handle_business_command,
        _handle_control_command,
        _handle_remember_command,
        _handle_memory_command,
        _handle_prompt_file_command,
        _handle_unsupported_slash_command,
    )
    for handler in handlers:
        result = handler(user, ctx, include_plain_help)
        if result is not None:
            return result
    return False


# LLM: 目录来自显式模式选定的宿主；原 revision 与命令交互引用分别传递，不借聊天回合或模型执行权限。
# 函数用途: 在输入线程外提交插件管理或业务空间/团队/流程命令，并展示原宿主结果。
def _handle_business_command(user, ctx, include_plain_help):
    del include_plain_help
    head, _, tail = user.strip().partition(" ")
    command = parse_conversation_control(user)
    cmd_kind = command.kind if (command is not None and command.kind in {"space", "team"}) else (head[1:] if head in {"/space", "/team", "/workflow"} else "")
    if cmd_kind not in {"space", "team", "workflow"}:
        return None
    from .tui_business_spaces import handle_tui_business_command

    try:
        return handle_tui_business_command(
            user,
            agent=ctx.agent,
            print_line=ctx.print_line,
            session_id=str(getattr(ctx, "conversation_id", "") or ""),
        )
    except Exception as exc:
        errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
        ctx.print_line(f"业务命令执行失败（{type(exc).__name__}{errno_part}）；未重试，也未切换到其它宿主。")
        return True


def _handle_plugin_command(user: str, ctx: SlashCommandContext, include_plain_help: bool) -> bool | None:
    del include_plain_help
    if plugin_namespace(user) is None:
        return None
    client = ctx.plugin_client or PluginCommandClient(ctx.agent, ctx.conversation_id, use_gateway=ctx.use_gateway)
    result = client.command(user, revision=ctx.plugin_revision, interaction=ctx.command_interaction)
    ctx.print_line(str(result["message"]))
    return True


# LLM: plain 命令也只消费封闭枚举；Gateway 与本地共用权限配置入口，不进模型任务队列。
# 函数用途: 无菜单终端可以查看模式，或用明确参数切换；rich TUI 的无参数命令打开菜单。
def _handle_permissions_command(user: str, ctx: SlashCommandContext, include_plain_help: bool) -> bool | None:
    del include_plain_help
    if user != "/permissions" and not user.startswith("/permissions "):
        return None
    from .tui_permissions_menu import request_permissions

    mode = user.removeprefix("/permissions").strip()
    result = request_permissions(ctx.agent, ctx.conversation_id, "set" if mode else "get", mode or None)
    default_err = (
        "保存权限模式失败（未确认生效），请按 F4 或输入 /permissions 核对当前模式。"
        if mode
        else "读取权限模式失败，请按 F4 或稍后重试 /permissions。"
    )
    ctx.print_line(str(result.get("message") or default_err))
    if not mode:
        ctx.print_line("用法：/permissions ask|auto|full-access；Full Access 仅本机管理员可用。")
    return True


# LLM: Local slash parsing delegates to the adapter-neutral typed control protocol.
# 函数用途：即时处理状态、单次纠偏和停止命令，不把它们排进普通聊天任务。
# 函数用途: 为本地slash入口处理结构化控制及delegate迁移提示，打印用法或回执；停止命令不追加助手式消息。
def _handle_control_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    del include_plain_help
    command = parse_conversation_control(user)
    from .control_runtime import retired_delegate_result

    migration = retired_delegate_result(command, text=user)
    if migration is not None:
        ctx.print_line(migration.message)
        return True
    if command is None:
        return None
    if not command.valid:
        ctx.print_line(command.usage)
        return True
    if ctx.control_executor is None:
        ctx.print_line("当前聊天界面没有可用的任务控制入口。")
        return True
    result = ctx.control_executor(command)
    if command.kind == "stop":
        # `/stop` is the text equivalent of the UI stop button.  The control
        # result remains available to programmatic callers, but the chat UI
        # must not turn the button press into a second assistant-style message.
        return True
    ctx.print_line(str(getattr(result, "message", "") or "控制命令没有返回结果。"))
    return True


def _handle_help_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    command = parse_conversation_control(user)
    if command is None or command.kind != "help":
        return None
    if not command.valid:
        ctx.print_line(command.usage)
        return True
    from ...agent.user_space.approval_mode import is_permission_admin

    suffix = "Ctrl+C                        退出\n其他输入                      发送普通消息\n"
    text = render_command_help(CommandAccessContext("local", is_permission_admin(getattr(ctx.agent, "home_paths", None))), command.value)
    ctx.print_line(text + "\n" + (suffix if include_plain_help else ""))
    return True


# LLM: `/sessions` only projects SessionManager's current-owner records and exact CLI resume
# commands. It must not scan another owner, infer a title from conversation text, switch the
# live TUI in place, or mutate session/task state.
# 函数用途: 在当前界面列出本用户最近会话，并明确告诉用户怎样退出后恢复指定会话。
def _handle_sessions_command(
    user: str,
    ctx: SlashCommandContext,
    include_plain_help: bool,
) -> bool | None:
    del include_plain_help
    if user == "/sessions threads":
        return _print_message_targets(ctx)
    if user == "/sessions inbox":
        return _print_received_inbox(ctx)
    if user != "/sessions":
        return None
    from ...agent.session.manager import SessionManager

    manager = SessionManager(ctx.agent.config)
    sessions, load_errors = manager.list_sessions_report()
    recent = sessions[:10]
    if not recent:
        ctx.print_line("当前用户还没有可恢复的历史会话。")
        return True
    lines = ["最近会话（仅当前用户，按更新时间倒序）："]
    for session in recent:
        marker = "（当前）" if session.session_id == ctx.conversation_id else ""
        updated = datetime.fromtimestamp(session.updated_at).astimezone().strftime(
            "%Y-%m-%d %H:%M"
        )
        channel = str(session.last_active_channel or "chat")
        lines.append(f"- {updated}  {session.session_id}{marker}  [{channel}]")
    if len(sessions) > len(recent):
        lines.append(f"… 另有 {len(sessions) - len(recent)} 条较早会话未显示。")
    if load_errors:
        lines.append(f"另有 {len(load_errors)} 条损坏会话记录未展示。")
    lines.extend(
        (
            "恢复旧会话：先输入 /exit 退出当前界面，再运行：",
            "my-agent resume <session_id>",
            "要查看可接收会话消息的目标，输入：/sessions threads",
        )
    )
    ctx.print_line("\n".join(lines))
    return True


# LLM: 接收方展示：本会话收到的会话间消息与派活任务。只读结构化回执/记录：
#   guidance 队列里来源为 session_message 的条目 → 收到的消息（按投递状态标注）；
#   SessionTaskStore 里目标为本 thread 的任务 → 派活任务（来源会话 + 状态）。
#   不解析正文猜归属、不跨 owner、不改状态、不冒充当前用户原话。
# 函数用途: 打印当前 TUI 会话收到的消息与派活任务及其来源。
def _print_received_inbox(ctx: SlashCommandContext) -> bool:
    thread_id = str(ctx.conversation_id or "").strip()
    if not thread_id:
        ctx.print_line("当前界面没有会话编号，无法列出收到的消息。")
        return True
    store = getattr(ctx.agent, "conversation_store", None)
    if store is None:
        ctx.print_line("当前运行环境没有会话存储，无法列出收到的消息。")
        return True
    lines: list[str] = []
    messages, message_errors = _received_session_messages(store, thread_id)
    if messages:
        lines.append("本会话收到的会话间消息：")
        lines.extend(messages)
    tasks, task_errors = _received_session_tasks(store, thread_id)
    if tasks:
        lines.append("" if lines else "")
        lines.append("本会话收到的派活任务：")
        lines.extend(tasks)
    if not lines:
        ctx.print_line("本会话还没有收到会话间消息或派活任务。")
        return True
    damaged = len(message_errors) + len(task_errors)
    if damaged:
        lines.append(f"另有 {damaged} 条损坏记录未展示。")
    ctx.print_line("\n".join(lines))
    return True


# LLM: 消息来源只认结构化 origin_kind，不看正文；正文按长度截断避免终端刷屏。
# 函数用途: 取本会话收到的会话间消息，返回展示行与读取错误。
def _received_session_messages(store: object, thread_id: str) -> tuple[list[str], list[object]]:
    guidance = getattr(store, "guidance", None)
    if guidance is None:
        return [], []
    try:
        entries, load_errors = guidance.recent_report("thread", thread_id, limit=20)
    except (AttributeError, TypeError, ValueError):
        return [], []
    rows: list[str] = []
    for entry in entries:
        label = _received_message_label(entry)
        if not label:
            # 普通用户插话不是"收到的会话消息"，这里不列。
            continue
        source = str(getattr(entry, "sender", "") or "") or "未知来源"
        text = str(getattr(entry, "message", "") or "").strip().replace("\n", " ")
        if len(text) > 60:
            text = text[:60] + "…"
        delivered = float(getattr(entry, "delivered_at", 0.0) or 0.0) > 0
        rows.append(f"- [{label}] 来自 {source}：{text}（{'已注入' if delivered else '待注入'}）")
    return rows, list(load_errors or [])


# LLM: 只认结构化 origin_kind，不看正文；返回空串表示这条条目不该出现在"收到的会话消息"里。
# 函数用途: 把一条 guidance 条目的来源类型映射成展示标签。
def _received_message_label(entry: object) -> str:
    metadata = getattr(entry, "metadata", None)
    if not isinstance(metadata, dict):
        return ""
    return {
        "session_message": "消息",
        "session_task": "派活任务",
        "session_task_result": "任务回报",
    }.get(str(metadata.get("origin_kind") or ""), "")


# LLM: 任务归属只按结构化 target_thread_id 判断；状态直接来自记录，不推断。
# 函数用途: 取本会话收到的派活任务，返回展示行与读取错误。
def _received_session_tasks(store: object, thread_id: str) -> tuple[list[str], list[object]]:
    tasks = getattr(store, "session_tasks", None)
    if tasks is None:
        return [], []
    try:
        records, load_errors = tasks.list_report(limit=0)
    except (AttributeError, TypeError, ValueError):
        return [], []
    rows: list[str] = []
    for task in records:
        if str(getattr(task, "target_thread_id", "") or "").strip() != thread_id:
            continue
        task_id = str(getattr(task, "task_id", "") or "")
        source = str(getattr(task, "sender_thread_id", "") or "") or "未知来源"
        status = str(getattr(task, "status", "") or "")
        goal = str(getattr(task, "goal", "") or "").strip().replace("\n", " ")
        if len(goal) > 60:
            goal = goal[:60] + "…"
        rows.append(f"- {task_id}  来自 {source}  [{status}]  {goal}")
    return rows, list(load_errors or [])


# LLM: 会话消息目标是 canonical ConversationThread，与 /sessions 的 CLI 恢复记录（SessionManager）
#   不是同一套；这里只投影本 owner 的 thread 列表，不推断标题、不跨 owner、不改状态。
# 函数用途: 列出可接收会话消息的会话编号，供 /tell 使用。
def _print_message_targets(ctx: SlashCommandContext) -> bool:
    store = getattr(ctx.agent, "conversation_store", None)
    threads = getattr(store, "threads", None)
    if threads is None:
        ctx.print_line("当前运行环境没有会话存储，无法列出会话目标。")
        return True
    items, load_errors = threads.list_report(limit=20)
    if not items:
        ctx.print_line("当前用户还没有可接收消息的会话。")
        return True
    lines = ["可接收会话消息的会话（仅当前用户）："]
    for thread in items:
        thread_id = str(getattr(thread, "thread_id", "") or "")
        marker = "（当前）" if thread_id == ctx.conversation_id else ""
        title = str(getattr(thread, "title", "") or "").strip() or "(无标题)"
        status = str(getattr(thread, "status", "") or "active")
        lines.append(f"- {thread_id}{marker}  [{status}]  {title}")
    if load_errors:
        lines.append(f"另有 {len(load_errors)} 条损坏会话记录未展示。")
    lines.append("用法：/tell <会话编号> <消息>")
    ctx.print_line("\n".join(lines))
    return True


# LLM: `/tell` 是会话间消息的 TUI 入口，与模型工具共用同一权限判定与投递语义（GuidanceStore + WakeStore）。
#   身份只从 agent.home_paths 取；关闭或身份不可用时返回结构化错误文案，不静默失败。
# 函数用途: 给同一用户下的另一个本地会话发一条消息。
def _handle_tell_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    del include_plain_help
    if not user.startswith("/tell"):
        return None
    rest = user[len("/tell"):].strip()
    target_thread_id, _, message = rest.partition(" ")
    target_thread_id = target_thread_id.strip()
    message = message.strip()
    if not target_thread_id or not message:
        ctx.print_line("用法：/tell <会话编号> <消息>；会话编号可用 /sessions threads 查看。")
        return True
    ctx.print_line(_tell_message(ctx, target_thread_id, message))
    return True


# LLM: 投递语义与模型工具一致：先判权限（读结构化身份与开关），通过后 append_once 幂等入队，
#   目标 active 时再唤醒。返回给用户的是人的可读文案；失败带稳定错误码。
# 函数用途: 执行一次会话间发消息，返回给 TUI 显示的文案。
def _tell_message(ctx: SlashCommandContext, target_thread_id: str, message: str) -> str:
    from ...agent.capability.runtime_config_reload import capability_config_for_agent
    from ...agent.conversation.session_messaging import (
        SESSION_KIND_MESSAGE,
        SessionMessagingRequest,
        decide_session_messaging,
        session_messaging_tool_visible,
    )
    from ...agent.user_space.owner_resolver import OwnerIdentity

    agent = ctx.agent
    home = getattr(agent, "home_paths", None)
    provider = str(getattr(home, "owner_provider", "") or "").strip()
    owner_kind = str(getattr(home, "owner_kind", "") or "").strip()
    owner_id = str(getattr(home, "owner_id", "") or "").strip()
    if not (provider and owner_kind and owner_id):
        return _format_tell_code_error(
            "无法确定当前会话的归属身份；消息没有投递，请确认会话归属设置后重试。",
            "SESSION_IDENTITY_UNAVAILABLE",
        )
    identity = OwnerIdentity(provider=provider, owner_kind=owner_kind, owner_id=owner_id)
    from ...agent.capability.config import CapabilityConfig

    # 配置读不到或损坏时也落到默认值（每对每小时 60），不能落到"不限制"。
    config = capability_config_for_agent(agent) or CapabilityConfig()
    if not session_messaging_tool_visible(home, config):
        return _format_tell_code_error(
            "会话间消息功能当前对该身份关闭，消息没有投递；如需使用请检查能力配置。",
            "SESSION_MESSAGING_DISABLED",
        )

    store = getattr(agent, "conversation_store", None)
    threads = getattr(store, "threads", None)
    if threads is None:
        return "当前运行环境没有会话存储，不能发送会话消息。"
    try:
        thread, load_error = threads.load_report(target_thread_id)
    except Exception as exc:
        return _format_tell_code_error(
            f"读取目标会话失败（{type(exc).__name__}），消息没有投递；请先用 /sessions threads 确认目标会话状态。",
            "SESSION_TARGET_READ_FAILED",
        )
    target_owner = identity if (load_error is None and thread is not None) else None
    target_channel = _thread_channel(thread) if thread is not None else ""
    decision = decide_session_messaging(
        SessionMessagingRequest(
            sender_identity=identity,
            sender_thread_id=ctx.conversation_id,
            target_thread_id=target_thread_id,
            target_owner_identity=target_owner,
            kind=SESSION_KIND_MESSAGE,
            messaging_admin_enabled=bool(config.session_messaging_admin_enabled),
            messaging_user_enabled=bool(config.session_messaging_user_enabled),
            task_admin_enabled=bool(config.session_task_admin_enabled),
            target_channel=target_channel,
        )
    )
    if not decision.allowed:
        return _tell_decision_failure_message(decision.error_code)
    limit = int(config.session_pair_hourly_limit or 0)
    from ...agent.conversation.session_pair_rate import pair_limit_reached, record_pair_message

    if pair_limit_reached(store, ctx.conversation_id, target_thread_id, limit):
        return _format_tell_code_error(
            f"这一对会话每小时的消息条数已达上限（{limit}），消息没有投递；请稍后再试。",
            "SESSION_TASK_RATE_LIMIT",
        )
    from uuid import uuid4

    from ...agent.conversation.session_messaging import (
        SESSION_MESSAGE_KEY_FIELD,
        session_message_dedupe_key,
    )

    # 每次 /tell 都是一条新消息：幂等键按单条消息区分（这次调用自己生成身份），不按会话对复用。
    message_key = session_message_dedupe_key(ctx.conversation_id, target_thread_id, uuid4().hex)
    try:
        entry = store.guidance.append_once(
            {
                "target_type": "thread",
                "target_id": target_thread_id,
                "message": message,
                "sender": ctx.conversation_id or "session",
                "priority": "normal",
                "delivery": "next_turn",
                "metadata": {"origin_kind": "session_message", "origin_thread_id": ctx.conversation_id},
            },
            dedupe_key=message_key,
        )
    except Exception as exc:
        return _format_tell_code_error(
            f"写入目标会话消息箱失败（{type(exc).__name__}）；消息没有投递，请检查目标会话状态后重试。",
            "TOOL_PERSISTENCE_FAILED",
        )
    record_pair_message(store, ctx.conversation_id, target_thread_id)
    wake_id = ""
    if str(getattr(thread, "status", "") or "active").strip() == "active":
        wakes = getattr(store, "wakes", None)
        if wakes is not None:
            try:
                signal = wakes.raise_signal(
                    {
                        "thread_id": target_thread_id,
                        "urgency": "normal",
                        "reason": "session_message",
                        "summary": "收到来自另一个会话的消息",
                        "dedupe_key": message_key,
                        "metadata": {"origin_kind": "session_message", "origin_thread_id": ctx.conversation_id,
                                     SESSION_MESSAGE_KEY_FIELD: message_key},
                    }
                )
                wake_id = str(getattr(signal, "wake_signal_id", "") or "")
            except Exception as exc:
                return (
                    f"消息已耐久排队到 {target_thread_id}（{entry.guidance_id}），"
                    f"但唤醒目标会话时失败（{type(exc).__name__}）；"
                    "消息仍会在对方下个回合边界读取，请勿重复发送。"
                )
    suffix = f"，已唤醒 {wake_id}" if wake_id else ""
    return f"消息已耐久排队到 {target_thread_id}（{entry.guidance_id}）{suffix}。目标会在回合边界读取；这不代表已执行。"


def _format_tell_code_error(summary: str, error_code: str) -> str:
    code = str(error_code or "").strip()
    return f"{summary}（参考码：{code}）" if code else summary


def _tell_decision_failure_message(error_code: object) -> str:
    code = str(error_code or "").strip().upper()
    explanations = {
        "SESSION_TARGET_OUT_OF_SCOPE": "未找到目标会话或目标不在当前归属范围内，消息没有投递；请先用 /sessions threads 查看可用会话。",
        "SESSION_TARGET_CHANNEL_UNSUPPORTED": "目标会话属于外部渠道会话，当前 /tell 仅支持本机会话之间投递，消息没有投递。",
        "SESSION_MESSAGING_DISABLED": "会话间消息当前未开启，消息没有投递；请在能力配置中启用后重试。",
        "SESSION_IDENTITY_UNAVAILABLE": "无法确认当前或目标会话归属身份，消息没有投递。",
    }
    explanation = explanations.get(code, "未通过跨会话投递权限校验，消息没有投递。")
    return _format_tell_code_error(explanation, code)


# LLM: 从 canonical thread 的 channel_bindings 取渠道；无绑定返回空串（本机会话）。
# 函数用途: 判断目标会话渠道，供权限判定。
def _thread_channel(thread: object) -> str:
    bindings = getattr(thread, "channel_bindings", ()) or ()
    for binding in bindings:
        channel = str(getattr(binding, "channel", "") or "").strip()
        if channel:
            return channel
    return ""


def _handle_remember_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    del include_plain_help
    if not user.startswith("/remember "):
        return None
    if getattr(ctx.agent, "gateway_client_only", False) is True:
        result = ctx.agent.request_memory(
            operation="remember",
            session_id=ctx.conversation_id,
            content=user[len("/remember "):],
            limit=1,
        )
        records = result.get("records") if isinstance(result, dict) else []
        if result.get("ok") and isinstance(records, list) and records:
            ctx.print_line(f"已记住：{str(records[0].get('content') or '')}")
        elif result.get("outcome") == "unknown":
            ctx.print_line(
                "记忆保存结果暂时无法确认；Gateway 可能已经写入，系统没有自动重复保存。"
                "可用 /memory <关键词> 查询。"
            )
        else:
            ctx.print_line(_format_gateway_memory_error("记忆保存失败", result))
        return True
    rec = ctx.agent.remember(user[len("/remember "):], kind="fact")
    ctx.print_line(f"已记住：{rec.content}")
    return True


def _format_gateway_memory_error(prefix: str, result: object) -> str:
    from ...agent.gateway_parts.request_errors import gateway_client_error_message

    data = result if isinstance(result, dict) else {}
    code = str(data.get("error_code") or "GATEWAY_UNAVAILABLE").strip()
    user_error = str(data.get("user_error") or data.get("message") or "").strip()
    if user_error:
        return f"{prefix}：{user_error}（参考码：{code}）"
    if code == "GATEWAY_UNAVAILABLE":
        return f"{prefix}：无法连接 Gateway 服务，请先确认 `my-agent gateway status` 或重启服务后重试（参考码：{code}）。"
    return f"{prefix}：{gateway_client_error_message(code)}（参考码：{code}）"


def _handle_memory_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    del include_plain_help
    if not user.startswith("/memory"):
        return None
    query = user[len("/memory"):].strip()
    if getattr(ctx.agent, "gateway_client_only", False) is True:
        if query:
            result = ctx.agent.request_memory(
                operation="search", session_id=ctx.conversation_id, query=query, limit=ctx.memory_limit,
            )
        else:
            result = ctx.agent.request_memory(
                operation="recent", session_id=ctx.conversation_id, query="", limit=ctx.memory_limit,
                include_status=True,
            )
        if not result.get("ok"):
            ctx.print_line(_format_gateway_memory_error("记忆读取失败", result))
            return True
        if not query:
            _print_extraction_status(ctx, result.get("status"))
        records = result.get("records")
        _print_memory_records(ctx, records if isinstance(records, list) else [])
        return True
    local_status = None if query else _local_extraction_status(ctx.agent)
    if local_status is not None:
        _print_extraction_status(ctx, local_status)
    records = ctx.agent.recall(query, ctx.memory_limit) if query else _recent_memory(ctx)
    _print_memory_records(ctx, records)
    return True


# LLM: 状态行由程序按结构化字段打印；老 Gateway 回执没有 status 时明说“没返回”，不猜开没开。
# 函数用途: 在裸 /memory 输出顶部打印一行后台记忆提取状态。
def _print_extraction_status(ctx: SlashCommandContext, status: object) -> None:
    from ...agent.settings.curator_profile import curator_extraction_status_line

    if isinstance(status, dict):
        ctx.print_line(curator_extraction_status_line(status))
    else:
        ctx.print_line("后台记忆提取：Gateway 没有返回状态（可能是旧版本），开没开请用 /model 查看后台辅助模型。")


# 函数用途: 无 Gateway 终端直接按本地 Agent 读取后台记忆提取状态（只读，不建后端）。
def _local_extraction_status(agent: object) -> dict[str, object] | None:
    from ...agent.settings.curator_profile import curator_extraction_status

    if getattr(agent, "config", None) is None or getattr(agent, "home_paths", None) is None:
        return None
    policy = getattr(agent, "owner_policy", None)
    return curator_extraction_status(agent, memory_enabled=bool(getattr(policy, "memory_enabled", True)))


def _recent_memory(ctx: SlashCommandContext):
    return ctx.agent.memory.all()[-ctx.memory_limit:]


def _print_memory_records(ctx: SlashCommandContext, records) -> None:
    if not records:
        ctx.print_line("没有找到记忆记录。")
        return
    for rec in records:
        if isinstance(rec, dict):
            kind = str(rec.get("kind") or "")
            role = str(rec.get("role") or "")
            content = str(rec.get("content") or "")
        else:
            kind = str(getattr(rec, "kind", "") or "")
            role = str(getattr(rec, "role", "") or "")
            content = str(getattr(rec, "content", "") or "")
        ctx.print_line(f"- [{kind}] {role}: {content}")


def _handle_prompt_file_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    del include_plain_help
    if not user.startswith("/prompt-file "):
        return None
    ctx.prompt_files.append(user[len("/prompt-file "):].strip())
    ctx.print_line(f"已添加提示文件；当前共 {len(ctx.prompt_files)} 个。")
    return True


# LLM: 公共命名空间判据也捕获无效插件 ID；只展示不可用结果，不转给控制执行器、模型或 Shell。
# 函数用途: 消费当前界面不能执行的明确系统命令，保留 show-prompt 的原交接。
def _handle_unsupported_slash_command(
    user: str, ctx: SlashCommandContext, include_plain_help: bool
) -> bool | None:
    del include_plain_help
    name = system_slash_command_name(user)
    if not name:
        return None
    if name == "show-prompt":
        return None
    ctx.print_line(unavailable_command_message(name))
    return True


# LLM: slash 别名读取唯一目录；无斜杠退出词保持现有范围，不因别名归一扩展自然语言控制。
# 函数用途: 识别退出当前聊天界面的显式输入，不停止 Gateway 或其它会话。
def is_exit_command(user: str) -> bool:
    spec = COMMAND_INDEX["exit"]
    return decode_slash_v1_input(user).lower() in {"exit", "退出", "/" + spec.name}


# LLM: `/expand` 的帮助目录、plain TUI 与 rich TUI 必须共享这一解析器；显式 last
# 和省略参数语义相同，未知文本必须返回 None 而不能猜编号。
# 函数用途: 解析要展开最后一条还是指定编号的助手回复。
def parse_expand_target(raw: str) -> str | None:
    if raw == "/expand":
        return "last"
    target = raw[len("/expand "):].strip()
    if not target or target == "last":
        return "last"
    if target.isdigit():
        return target
    return None


def is_show_prompt_command(user: str) -> tuple[bool, str]:
    if user.startswith("/show-prompt "):
        return True, user[len("/show-prompt "):]
    return False, user


__all__ = [
    "CHAT_HELP_TEXT",
    "handle_common_slash_command",
    "is_exit_command",
    "is_show_prompt_command",
    "parse_expand_target",
]
