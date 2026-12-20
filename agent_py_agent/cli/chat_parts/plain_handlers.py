# LLM: plain与TUI共用认证HTTP提交原输入/消息ID；原同ID终态观察和模型公开净化仍唯一。

# LLM: 本模块执行 plain chat 的 Gateway/direct 路径；Gateway 历史仅由服务端注入，direct 受阻/未完成状态不能被正文显示改写成成功。
# 模块用途: 处理普通终端单轮聊天与历史，保留结构化收口状态；local正文等同call确认，原执行/控制身份不变。

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import chain, repeat

from ...agent.concurrency.interrupt import register_interruptible
from ...agent.conversation.control_commands import (
    conversation_request_interrupt_name,
)
from ...agent.conversation.learning_source import LEARNING_SOURCE_KEY, user_dialogue_projection
from ...agent.gateway_parts.response_renderer import (
    current_context_token_estimate,
    is_silent_user_stop,
    project_gateway_result_for_delivery,
)
from ..bootstrap import resume_context_override
from .gateway_client import (
    GATEWAY_BUSY_RETRY_DELAYS,
    ChatRequestContent,
    GatewayChatObserver,
    GatewayChunkPollRequest,
    check_gateway_alive,
    gateway_request_activity_paths,
    network_gateway_observer,
    poll_gateway_chunks,
    probe_gateway_input_status,
    submit_chat_request,
)
from .plain_state import _CHAT_RESPONSE_STYLE_INJECT
from .plain_ui import _make_chunk_handler, _render_assistant_response
from .renderer import GRAY, RESET
from .rendering import _cprint

# 参数减量第 3 批：长输出折叠时保留的预览行数/字数不再是配置项。
_CHAT_COLLAPSE_PREVIEW_LINE_COUNT = 12
# 聊天长输出折叠保留预览 900 字符
_CHAT_COLLAPSE_PREVIEW_CHARS = 900


# LLM: plain 没有观察退出事件；受理核对的退避只按原间隔睡眠，不新增锁或同步对象，上限仍由核对自身时限约束。
# 类用途: 给原受理核对提供“永不取消”的等待入口。
class _PlainProbeWait:
    @staticmethod
    def wait(timeout: float) -> bool:
        time.sleep(max(0.0, float(timeout)))
        return False

    @staticmethod
    def is_set() -> bool:
        return False


# LLM: direct local_run 必须是 worker 事先发布的原句柄；Gateway 不携带本地运行权威。
# 类用途: 汇总单条普通终端消息需要的依赖和运行绑定回调。
@dataclass
class PlainJobContext:
    job: object
    agent: object
    args: object
    paths: object
    assistant_outputs: list[str]
    build_history_context: Callable[[], str]
    current_session_id: str = ""
    local_run: object | None = None
    on_request_allocated: Callable[[str], None] | None = None
    # 未显示结果的单槽位 [request_id, 已过后续回合数]；仅 worker 线程串行读写，不加锁。
    unread_ref: list | None = None


# LLM: plain与TUI共用认证HTTP，原输入和消息ID只作运输事实；未知显式收口不重投，确认后原canonical终态负责正文。
# 函数用途: 提交一轮普通终端输入并显示原结果，未确认时保ID说明而不无限等待或宣称业务失败。
def _plain_gateway_handle(
    ctx: PlainJobContext, *, observer: GatewayChatObserver | None = None,
) -> tuple[str, bool]:
    network = network_gateway_observer(ctx.agent)
    if network is None and not check_gateway_alive(ctx.paths):
        raise RuntimeError("gateway 已停止。请先执行 my-agent gateway start")
    on_chunk, stream_started_ref = _make_chunk_handler(
        ctx.agent.config.agent_name,
        _next_message_id(ctx),
        preview_chars=_CHAT_COLLAPSE_PREVIEW_CHARS,
    )
    request_id, chunk_path = _submit_plain_ask(ctx, network)
    terminal_response_streamed_ref = [0]
    inactivity_timeout = _gateway_timeout_seconds(ctx)
    # 注入仅改变宿主观察入口，提交认证、终态路径及显示计数仍沿原合同。
    observe = observer if observer is not None else network if network is not None else poll_gateway_chunks
    response = observe(
        GatewayChunkPollRequest(
            chunk_path,
            ctx.paths.terminal / f"{request_id}.json",
            time.time() + inactivity_timeout,
            on_chunk,
            [0],
            terminal_response_streamed_ref,
            activity_paths=() if network is not None else gateway_request_activity_paths(
                ctx.paths,
                request_id,
                chunk_path,
            ),
            inactivity_timeout_seconds=inactivity_timeout,
        )
    )
    if not response and request_id:
        _print_unread_result_hint(request_id, ctx.unread_ref, network=network is not None)
        timeout_error = TimeoutError(f"gateway 请求等待超时: request_id={request_id}")
        timeout_error.user_notified = True
        raise timeout_error
    response = project_gateway_result_for_delivery(response)
    if is_silent_user_stop(response):
        ctx.job.completion_status = "interrupted"
        return "", False
    if (
        response.get("status") == "work_pending"
        or response.get("turn_end_reason") == "unfinished"
        or (
            response.get("runtime_status") == "unfinished"
            and response.get("runtime_source") == "foreground_supply"
        )
    ):
        ctx.job.completion_status = "unfinished"
    else:
        ctx.job.completion_status = "completed" if response.get("ok") else "failed"
    response_text = response.get("response", "")
    terminal_response_streamed = terminal_response_streamed_ref[0] > 0
    _render_if_needed(ctx, response_text, terminal_response_streamed)
    if not response.get("ok") and response.get("status") != "work_pending":
        from .tui_worker_paths import _format_gateway_client_failure

        formatted_error = _format_gateway_client_failure(response)
        if formatted_error:
            _cprint(formatted_error)
    elif response.get("ok"):
        from .tui_worker_paths import _calm_turn_notices

        notice = _calm_turn_notices(response)
        if notice:
            _cprint(f"[提示] {notice}")
    _print_gateway_timing(response)
    return response_text, terminal_response_streamed


# 网关忙到提交时限用尽仍未收下这条消息时给用户的说明（不含命令和编号）。
_BUSY_NOT_DELIVERED_NOTICE = "系统这会儿太忙，这条消息没有送达。请稍后再发一次。"


# LLM: 同一消息编号即同一请求编号，网关按原回执幂等：重交只发生在网关明确“未开始、可重试”（不留回执）或核对到
#   回执仍停在 pending（已记下但未入队，没人会再把它入队）时，由网关同一 /ask 入口补入队；已入队或核对不到时照旧
#   不重交。整段受原提交时限约束，只按 Retry-After/原退避睡眠，不加锁。
# 函数用途: 提交本轮输入，被忙碌拒绝或卡在待入队时在时限内按原编号再交，返回原请求编号与 chunk 路径。
def _submit_plain_ask(ctx: PlainJobContext, network) -> tuple[str, object]:
    from ...agent.gateway_parts.paths import gateway_chunk_path
    from ...agent.gateway_parts.request_http_client import (
        GatewayAskSubmissionRejected,
        GatewayAskSubmissionUnconfirmed,
        gateway_submission_timeout,
    )

    content = ChatRequestContent(
        prompt=ctx.job.user,
        inject=_turn_inject(ctx, include_history=False),
        prompt_files=ctx.job.prompt_files,
        save=not ctx.args.no_save,
        show_prompt=ctx.job.show_prompt,
        resume_context=resume_context_override(ctx.args),
        chat_session_id=ctx.current_session_id,
        original_prompt=getattr(ctx.job, "original_prompt", None),
        client_message_id=str(getattr(ctx.job, "client_message_id", "") or getattr(ctx.job, "request_id", "")),
    )
    deadline = time.monotonic() + gateway_submission_timeout(ctx.agent)
    pauses = chain(GATEWAY_BUSY_RETRY_DELAYS, repeat(GATEWAY_BUSY_RETRY_DELAYS[-1]))
    while True:
        try:
            request_id, chunk_path, _response_path = submit_chat_request(
                ctx.paths, content=content, agent=ctx.agent, on_request_allocated=ctx.on_request_allocated,
            )
            return request_id, chunk_path
        except GatewayAskSubmissionRejected as error:
            # 拒绝都是“未开始”；网关标可重试或给了 Retry-After（HTTP 层忙碌回包只带后者）才再交。
            if not (error.retryable or error.retry_after):
                raise
            pause = _retry_after_seconds(error.retry_after) or next(pauses)
            if time.monotonic() + pause >= deadline:
                print(_BUSY_NOT_DELIVERED_NOTICE, flush=True)
                error.user_notified = True
                raise
        except GatewayAskSubmissionUnconfirmed as error:
            # 回执丢失不等于未受理：先按原编号核对；已入队只续接观察，有界核对仍未确认时原异常交worker。
            request_id = error.request_id
            try:
                receipt = probe_gateway_input_status(ctx.agent, request_id, stop_event=_PlainProbeWait)
            except GatewayAskSubmissionUnconfirmed as unconfirmed:
                _print_unread_result_hint(request_id, ctx.unread_ref, network=network is not None)
                unconfirmed.user_notified = True
                raise
            pause = next(pauses)
            if (receipt or {}).get("input_state") != "pending" or time.monotonic() + pause >= deadline:
                return request_id, gateway_chunk_path(ctx.paths, request_id)
        time.sleep(pause)


# 函数用途: 读网关给的 Retry-After 秒数；缺失或非正数时返回 0，由调用方沿原退避。
def _retry_after_seconds(value: object) -> float:
    try:
        seconds = float(str(value or "").strip())
    except ValueError:
        return 0.0
    return seconds if seconds > 0 else 0.0


# LLM: direct保留原句柄/绑定和单次历史注入；候选未公开，真实response提交后才显示过程，受阻/未完成不能归成完成。
# LLM: 本地agent.run结束后轻量尝试单进程owner维护，异常不影响原回复；不在构造器或Gateway客户端触发。
# 函数用途: 执行本地聊天、保留真实终态，收尾时尝试安全维护后显示公开回复。
def _plain_local_handle(ctx: PlainJobContext) -> tuple[str, bool]:
    from ...agent.agent_core.runtime.loop_models import RunParams

    if ctx.local_run is None or ctx.local_run.request_id != ctx.job.request_id:
        raise ValueError("本地聊天缺少本轮控制句柄")
    on_chunk, stream_started_ref = _make_chunk_handler(
        ctx.agent.config.agent_name,
        _next_message_id(ctx),
        preview_chars=_CHAT_COLLAPSE_PREVIEW_CHARS,
        committed_model_only=True,
    )
    attrs = {LEARNING_SOURCE_KEY: user_dialogue_projection()}
    with register_interruptible(conversation_request_interrupt_name(ctx.job.request_id)):
        ctx.local_run.check_admission()
        result = ctx.agent.run(
            ctx.job.user,
            params=RunParams(host_foreground_interactive=True, conversation_task_binding_callback=ctx.local_run),
            inject=_turn_inject(ctx, include_history=True),
            prompt_files=ctx.job.prompt_files,
            save=not ctx.args.no_save,
            request_id=ctx.job.request_id,
            source="chat",
            resume_context=resume_context_override(ctx.args),
            recovery_next_actions=["如需恢复本轮 chat，先用 memory archive resume 搜索用户消息或时间范围。"],
            on_chunk=on_chunk,
            task_attributes=attrs,
        )
    agent_response_text = result.response
    from ...agent.user_space.owner_maintenance import maybe_run_cli_owner_maintenance

    with contextlib.suppress(Exception):
        maybe_run_cli_owner_maintenance(ctx.agent)
    if is_silent_user_stop(result):
        ctx.job.completion_status = "interrupted"
        return "", False
    runtime_status = str(getattr(result, "runtime_status", "ok") or "ok")
    if runtime_status in {"failed", "error", "cancelled"}:
        ctx.job.completion_status = "failed"
    elif runtime_status in {"blocked", "unfinished"}:
        ctx.job.completion_status = runtime_status
    else:
        ctx.job.completion_status = "completed"
    _render_if_needed(ctx, agent_response_text, stream_started_ref[0])
    if runtime_status in {"failed", "error", "cancelled"} and not str(agent_response_text or "").strip():
        from .tui_worker_paths import _format_local_client_failure

        _cprint(_format_local_client_failure(result, runtime_status))
    elif runtime_status not in {"failed", "error", "cancelled"}:
        from .tui_worker_paths import _calm_turn_notices

        notice = _calm_turn_notices(result)
        if notice:
            _cprint(f"[提示] {notice}")
    _print_local_timing(result)
    return agent_response_text, stream_started_ref[0]


# 自动补显的时间上限（秒，单调时钟）；超时仍读不到就丢弃。
_UNREAD_RECHECK_SECONDS = 180.0
_UNREAD_NOTICE = "这次的回答已经生成，但这个窗口刚才没能显示。不用重发，我会自动补上。"
# 网络模式下本机读不到终态文件，不能承诺自动补上。
_UNREAD_NETWORK_NOTICE = "这次的回答可能已经生成，但这个窗口没能显示，这种连接方式下我没法自动补上。需要的话请再问我一次。"


# 函数用途: 本终端读不到结果时只说人话：本机连接时承诺自动补上并把原请求编号记入进程内单槽位
#   [request_id, 截止单调时刻]（新的覆盖旧的）；网络模式不记槽位也不承诺。输出不含命令和编号。
def _print_unread_result_hint(request_id: str, unread_ref: list | None = None, *, network: bool = False) -> None:
    if network:
        print(_UNREAD_NETWORK_NOTICE, flush=True)
        return
    print(_UNREAD_NOTICE, flush=True)
    if unread_ref is not None and request_id:
        unread_ref[0] = [str(request_id), time.monotonic() + _UNREAD_RECHECK_SECONDS]


# LLM: 只用请求编号经网关同一规范读口（含封存段）重读原终态，绝不重投；已确认持久才显示，显示后立即清槽位，
#   读不到时到时限即丢弃。无锁：仅 worker 线程在两条消息之间调用。
# 函数用途: 下一条消息处理前补显上次没读到的回答，至多一次。
def _show_unread_result_if_ready(unread_ref: list, paths, agent_name: str, assistant_outputs: list[str]) -> bool:
    pending = unread_ref[0]
    if not pending:
        return False
    request_id = pending[0]
    from ...agent.gateway_parts.response_renderer import read_gateway_terminal_envelope_report

    terminal: dict = {}
    try:
        report = read_gateway_terminal_envelope_report(
            paths.terminal / f"{request_id}.json",
            request_id=request_id,
            context="gateway.chat.terminal.unread_recheck",
            include_sealed=True,
        )
        raw = report.payload.get("terminal_response")
        if report.load_error is None and not report.durability_pending and isinstance(raw, dict):
            terminal = raw
    except Exception:
        terminal = {}
    if not terminal:
        if time.monotonic() >= pending[1]:
            unread_ref[0] = None
        return False
    unread_ref[0] = None
    response = project_gateway_result_for_delivery(dict(terminal))
    text = response.get("response", "")
    if is_silent_user_stop(response) or not isinstance(text, str) or not text.strip():
        return False
    from .plain_ui import AssistantResponseRenderRequest

    _cprint("【补上之前那条没显示出来的回答】")
    _render_assistant_response(
        AssistantResponseRenderRequest(
            text=text,
            assistant_outputs=assistant_outputs,
            agent_name=agent_name,
            preview_lines=_CHAT_COLLAPSE_PREVIEW_LINE_COUNT,
            preview_chars=_CHAT_COLLAPSE_PREVIEW_CHARS,
        )
    )
    return True


def _next_message_id(ctx: PlainJobContext) -> int:
    return len(ctx.assistant_outputs) + 1


# LLM: Gateway 路径的历史由 ConversationStore 唯一注入，只有 direct 路径可以附加本进程内存历史；style inject 两者共用。
# 函数用途: 为 plain chat 构造不重复会话历史的当前轮附加上下文。
def _turn_inject(
    ctx: PlainJobContext,
    *,
    include_history: bool,
) -> list[str]:
    history_ctx = ctx.build_history_context() if include_history else ""
    turn_inject = list(ctx.job.inject) + [_CHAT_RESPONSE_STYLE_INJECT]
    if history_ctx:
        turn_inject.append(history_ctx)
    return turn_inject


def _gateway_timeout_seconds(ctx: PlainJobContext) -> float:
    timeout = getattr(ctx.args, "gateway_timeout", None)
    if timeout is None:
        timeout = ctx.agent.config.gateway_request_timeout
    return max(0.0, float(timeout))


def _render_if_needed(
    ctx: PlainJobContext, response_text: str, stream_started: bool
) -> None:
    if not stream_started:
        from .plain_ui import AssistantResponseRenderRequest

        _render_assistant_response(
            AssistantResponseRenderRequest(
                text=response_text,
                assistant_outputs=ctx.assistant_outputs,
                agent_name=ctx.agent.config.agent_name,
                preview_lines=_CHAT_COLLAPSE_PREVIEW_LINE_COUNT,
                preview_chars=_CHAT_COLLAPSE_PREVIEW_CHARS,
            )
        )


# LLM: 保留调试统计，但总耗时与结束日期仅由 worker 的同一逻辑时钟输出，不重复打印。
# 函数用途: 显示普通终端回合统计，不判断终态或重置时钟。
def _print_local_timing(result) -> None:
    rounds = result.get("tool_rounds", 0) if isinstance(result, dict) else getattr(result, "tool_rounds", 0)
    _cprint(f"{GRAY}[工具轮数 {rounds}; ctx_tokens~{current_context_token_estimate(result)}]{RESET}")


# LLM: 保持 Gateway 普通终端回合统计入口兼容，总耗时仍由 worker 单调时钟唯一输出。
# 函数用途: 输出 Gateway 回合的工具轮数与上下文 token 估算。
def _print_gateway_timing(response) -> None:
    _print_local_timing(response)


__all__ = [
    "PlainJobContext",
    "_plain_gateway_handle",
    "_plain_local_handle",
]
