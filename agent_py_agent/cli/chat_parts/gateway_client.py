

# LLM: chat提交统一走认证HTTP让宿主冻结owner；文件只观察原chunk/terminal，typed row不改变业务事实或授权。
# 退休raw candidate kind必须在typed callback前消费且正常推进游标；保私有原档和未知future kind原语义。
# 模块用途: 提交聊天请求、增量读取 Gateway chunk/response 文件，并把结构化事件或兼容文本交给调用方。

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from itertools import chain, repeat
from pathlib import Path
from typing import Protocol

from ...agent.gateway_parts.io import STREAM_CHUNK_READ_MAX_BYTES
from ...agent.gateway_parts.paths import gateway_chunk_path
from ...agent.gateway_parts.progress_reader import read_request_progress_bytes
from ...agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from ...agent.gateway_parts.response_renderer import (
    GatewayResponsePollState,
    StreamEventDisposition,
    project_gateway_stream_chunk,
    read_gateway_terminal_envelope_report,
    read_gateway_terminal_response_file_when_ready,
)
from ...agent.settings.defaults import config_value_or_default

# Gateway 繁忙时的协议重试间隔，停止请求在最后再试一次。
GATEWAY_BUSY_RETRY_DELAYS = (0.2, 0.4, 0.8)


def request_gateway_with_retry(
    send: Callable[[float], tuple[int, dict]], *, deadline: float,
    turn_stop: bool = False, initial: tuple[int, dict] | None = None,
    on_busy_exhausted: Callable[[], object] | None = None,
) -> tuple[int, dict]:
    """在同一个单调时钟预算内重试一次已确定身份和载荷的请求。"""
    delays = GATEWAY_BUSY_RETRY_DELAYS
    if turn_stop:
        delays += (1.6,)
    status, body = initial or (0, {})
    busy_count = int(status == 503)
    for delay in delays if initial is not None else (0.0, *delays):
        if time.monotonic() + delay >= deadline:
            break
        if delay:
            time.sleep(delay)
        remaining = deadline - time.monotonic()
        # 原运输的单次超时下限，预算不足就不再发请求。
        if remaining < 0.1:
            break
        status, body = send(remaining)
        if turn_stop and body.get("operation_id"):
            break  # 服务端已指定原操作的对账入口，后续只查该回执。
        if status == 503:
            busy_count += 1
            if on_busy_exhausted is not None and busy_count == len(GATEWAY_BUSY_RETRY_DELAYS):
                on_busy_exhausted()
        if status != 503 and not (turn_stop and not status):
            break
    return status, body


# LLM: ChatRequestContent 声明当前 CLI 表面真实可消费的交互能力；只有 TUI 主链开启审批和富 transcript，plain/其它调用保持最小输出。
# 类用途: 汇总正文、附件、执行快照及原始命令运输事实；显示摘要不替代用户原输入。
@dataclass
class ChatRequestContent:
    prompt: str
    inject: list[str]
    prompt_files: list[str]
    save: bool
    show_prompt: bool
    resume_context: object
    chat_session_id: str = ""
    interactive_approvals: bool = False
    rich_transcript: bool = False
    input_media: tuple[dict, ...] = ()
    original_prompt: str | None = None
    client_message_id: str = ""
    tui_streaming: bool = False
    cli_chat_style: bool = False


# LLM: GatewayChunkPollRequest carries the canonical terminal path as the only completion fact;
# on_event consumes typed chunks while on_chunk remains the plain-UI compatibility projection.
# 类用途: 描述流式观察的终态路径、游标和活跃租约；TUI 可显式续等并随页面退出取消观察。
@dataclass(frozen=True)
class GatewayChunkPollRequest:
    chunk_path: Path
    terminal_path: Path
    deadline: float
    on_chunk: object
    chunks_printed_ref: list[int]
    visible_chunks_ref: list[int] | None = None
    chunk_offset_ref: list[int] | None = None
    activity_paths: tuple[Path, ...] = ()
    inactivity_timeout_seconds: float = 0.0
    on_event: object | None = None
    on_wait_timeout: Callable[[], None] | None = None
    is_wait_cancelled: Callable[[], bool] | None = None
    wait_for_cancel: Callable[[float], bool] | None = None


# LLM: 仅供可信宿主替换观察运输；实现须保留原终态、游标、计数及等待回调，不授权或重新提交请求。
# 类用途: 约定 plain/TUI 共用的聊天观察器调用合同。
class GatewayChatObserver(Protocol):
    def __call__(self, request: GatewayChunkPollRequest) -> dict[str, object]: ...


@dataclass(frozen=True)
# LLM: ChunkFilePollRequest 只携带单次尾读状态；on_event 消费成功时禁止再投影为 legacy text。
# 类用途: 描述一次 chunk 文件增量读取及累计计数。
class ChunkFilePollRequest:
    chunk_path: Path
    on_chunk: object
    chunks_printed: int
    visible_chunks: int
    chunk_offset: int
    on_event: object | None = None


# LLM: 正式薄/完整客户端统一HTTP提交，传原身份/工作区/原始命令，owner由宿主决定；callback在POST前登记同canonical ID，网络未知不回退文件队列。
# 函数用途: 传递附件refs与输入快照，先关联显示再请求Gateway；chunk/终态仍沿原文件观察，不在客户端执行任务。
def submit_chat_request(
    paths,
    content: ChatRequestContent,
    agent,
    *,
    workspace_root: object = "",
    workspace_roots: object = None,
    on_request_allocated: Callable[[str], None] | None = None,
) -> tuple[str, Path, Path]:
    from functools import partial

    from ...agent.gateway_parts.request_http_client import post_gateway_ask

    identity = _gateway_submit_identity(agent)
    workspace = _gateway_submit_workspace(
        agent,
        workspace_root=workspace_root,
        workspace_roots=workspace_roots,
    )
    network = network_gateway_observer(agent)
    request_id, _, response_path = submit_gateway_ask(
        paths,
        params=GatewayAskParams(
            prompt=content.prompt,
            inject=content.inject,
            cli_chat_style=content.cli_chat_style,
            prompt_files=content.prompt_files,
            input_media=content.input_media,
            save=content.save,
            include_prompt=content.show_prompt,
            resume_context=content.resume_context,
            chat_session_id=content.chat_session_id,
            channel=identity["channel"],
            channel_user_id=identity["user_id"],
            canonical_user_id=identity["user_id"],
            channel_chat_type=identity.get("channel_chat_type", ""),
            channel_chat_id=identity.get("channel_chat_id", ""),
            agent=agent,
            original_prompt=content.original_prompt,
            client_message_id=content.client_message_id,
            interactive_approvals=content.interactive_approvals,
            rich_transcript=content.rich_transcript,
            tui_streaming=content.tui_streaming,
            sealed_chunk_replay=True,
            workspace_root=str(workspace.get("cwd") or ""),
            workspace_roots=[str(item) for item in workspace.get("roots", [])],
        ),
        submit_request=network.submit if network is not None else partial(post_gateway_ask, agent),
        **({"on_request_allocated": on_request_allocated} if on_request_allocated is not None else {}),
    )
    chunk_path = gateway_chunk_path(paths, request_id)
    return request_id, chunk_path, response_path


# LLM: The thin-client identity projection is the sole source for queued chat ownership. Full
# local Agents retain the historic local-agent/chat identity without inspecting paths or prose.
# 函数用途: 为普通空闲提交取得和 HTTP 控制请求完全一致的用户及通道身份。
def _gateway_submit_identity(agent: object) -> dict[str, str]:
    projector = getattr(agent, "gateway_request_identity", None)
    if callable(projector):
        value = projector()
        if isinstance(value, dict):
            user_id = str(value.get("user_id") or "").strip()
            channel = str(value.get("channel") or "").strip()
            if user_id and channel:
                return {str(key): str(item) for key, item in value.items() if str(item)}
    return {"user_id": "local-agent", "channel": "chat"}


# LLM: A scoped client deliberately returns no cwd so the Gateway chooses its authenticated owner
# home. Local/full Agents may still submit an explicit project cwd through the canonical helper.
# 函数用途: 决定本轮是否携带工作目录；普通用户不再把家目录误报成远程 cwd 覆盖。
def _gateway_submit_workspace(
    agent: object,
    *,
    workspace_root: object,
    workspace_roots: object,
) -> dict[str, object]:
    projector = getattr(agent, "gateway_request_workspace", None)
    if callable(projector):
        value = projector()
        return dict(value) if isinstance(value, dict) else {}
    effective_root = workspace_root or getattr(agent, "root", "")
    effective_roots = (
        workspace_roots
        if workspace_roots is not None
        else getattr(agent, "workspace_roots", None)
    )
    roots = [str(item) for item in (effective_roots or []) if str(item or "").strip()]
    return {"cwd": str(effective_root or ""), "roots": roots}


# 活动租约的最小采样间隔；截止判定至少基于这么长的观察窗。
_BASE_POLL_INTERVAL_SECONDS = 0.1


# LLM: 终态仍只认 canonical envelope；入口绝对 deadline 仅转换一次为单调时钟，
# 后续续租不受校时影响，但只有新增chunk字节重置退避；截止前仍先查终态及排空尾字节，不重提请求或游标。
# 两次活动采样至少间隔 _BASE_POLL_INTERVAL_SECONDS：不能为贴合 deadline 缩短采样，
# 否则租约心跳还没来得及落盘就被判成死请求；退避只放大空闲间隔，不缩短最小采样窗。
# 函数用途: 读取事件和唯一终态；无活动时退避，TUI 等待超时仅提示继续观察，退出只停止本地观察。
def poll_gateway_chunks(request: GatewayChunkPollRequest) -> dict:
    chunks_printed = request.chunks_printed_ref[0]
    visible_chunks = request.visible_chunks_ref[0] if request.visible_chunks_ref else 0
    chunk_offset = request.chunk_offset_ref[0] if request.chunk_offset_ref else 0
    response = {}
    response_poll_state = GatewayResponsePollState()
    deadline = time.monotonic() + max(0.0, request.deadline - time.time())
    activity_fingerprints = {
        path: _path_activity_fingerprint(path) for path in request.activity_paths
    }
    poll_interval = _BASE_POLL_INTERVAL_SECONDS
    wait = request.wait_for_cancel or time.sleep
    started = time.monotonic()
    while True:
        if request.is_wait_cancelled is not None and request.is_wait_cancelled():
            raise InterruptedError("Gateway 请求观察已退出")
        previous_offset = chunk_offset
        deadline = _extend_active_request_deadline(
            request,
            activity_fingerprints,
            deadline=deadline,
        )
        chunks_printed, visible_chunks, chunk_offset = _poll_chunk_file(
            ChunkFilePollRequest(
                request.chunk_path,
                request.on_chunk,
                chunks_printed,
                visible_chunks,
                chunk_offset,
                request.on_event,
            )
        )
        if request.chunk_offset_ref is not None:
            request.chunk_offset_ref[0] = chunk_offset
        request.chunks_printed_ref[0] = chunks_printed
        if request.visible_chunks_ref is not None:
            request.visible_chunks_ref[0] = visible_chunks
        response = read_gateway_terminal_response_file_when_ready(
            request.terminal_path,
            state=response_poll_state,
            request_id=request.terminal_path.stem,
            context="gateway.chat.terminal.read",
        )
        now = time.monotonic()
        if not response and now > deadline and request.on_wait_timeout is None:
            response = _terminal_response_before_giving_up(request, waited_seconds=now - started)
        if response:
            while True:
                if request.is_wait_cancelled is not None and request.is_wait_cancelled():
                    raise InterruptedError("Gateway 请求观察已退出")
                previous_offset = chunk_offset
                chunks_printed, visible_chunks, chunk_offset = _poll_chunk_file(
                    ChunkFilePollRequest(
                        request.chunk_path,
                        request.on_chunk,
                        chunks_printed,
                        visible_chunks,
                        chunk_offset,
                        request.on_event,
                    )
                )
                if chunk_offset <= previous_offset or time.monotonic() >= deadline:
                    break
            break
        chunk_active = chunk_offset != previous_offset
        if now > deadline:
            if request.on_wait_timeout is None:
                break
            request.on_wait_timeout()
            deadline = now + max(1.0, request.inactivity_timeout_seconds)
        poll_interval = _BASE_POLL_INTERVAL_SECONDS if chunk_active else min(0.25, poll_interval * 1.5)
        wait(min(poll_interval, max(_BASE_POLL_INTERVAL_SECONDS, deadline - now)))
    request.chunks_printed_ref[0] = chunks_printed
    if request.visible_chunks_ref is not None:
        request.visible_chunks_ref[0] = visible_chunks
    if request.chunk_offset_ref is not None:
        request.chunk_offset_ref[0] = chunk_offset
    return response


# LLM: 只在放弃等待的一刻调用一次：沿网关同一规范读口（含封存段）终核，只认已确认持久的终态；
#   诊断行只含请求ID、读取类别和等待秒数，不含正文。
# 函数用途: 避免最后一拍发表或刚封存的终态被报成“状态未知”，并为下次漏显留下可解释的记录。
def _terminal_response_before_giving_up(request: GatewayChunkPollRequest, *, waited_seconds: float) -> dict:
    request_id = request.terminal_path.stem
    report = read_gateway_terminal_envelope_report(
        request.terminal_path,
        request_id=request_id,
        context="gateway.chat.terminal.final_read",
        include_sealed=True,
    )
    terminal = report.payload.get("terminal_response")
    if report.load_error is not None:
        outcome = "load_error:" + str(report.load_error.get("error_type") or report.load_error.get("category") or "")
    elif report.durability_pending:
        outcome = "durability_pending"
    elif isinstance(terminal, dict) and terminal:
        outcome = "recovered"
    else:
        outcome = "missing"
    print(
        f"gateway chat terminal wait_end request_id={request_id} final_read={outcome} "
        f"waited_s={waited_seconds:.1f}",
        file=sys.stderr,
    )
    return dict(terminal) if outcome == "recovered" else {}


# LLM: deadline 属于当前进程单调时钟；只按请求租约/chunk 文件活动续租，
# 不用自然语言、系统日期或其它请求的心跳决定本请求是否活跃。
# 函数用途: 活跃请求刷新不活跃等待窗，避免慢任务因系统校时提前断开或无限延后。
def _extend_active_request_deadline(
    request: GatewayChunkPollRequest,
    activity_fingerprints: dict[Path, tuple[int, int] | None],
    *,
    deadline: float,
) -> float:
    timeout = max(0.0, float(request.inactivity_timeout_seconds or 0.0))
    if timeout <= 0:
        return deadline
    changed = False
    for path in request.activity_paths:
        current = _path_activity_fingerprint(path)
        previous = activity_fingerprints.get(path)
        if current is not None and current != previous:
            changed = True
        activity_fingerprints[path] = current
    if not changed:
        return deadline
    return max(deadline, time.monotonic() + timeout)


def _path_activity_fingerprint(path: Path) -> tuple[int, int] | None:
    from ...agent.user_space import kept_files

    if kept_files.active_ref(path) is not None:
        try:
            st = kept_files.stat_file(path)
        except FileNotFoundError:  # absent: kept queue record moved or not yet created
            return None
        return st.revision, st.st_size
    try:
        stat = path.stat()
    except OSError:  # absent: loose activity path not present on disk
        return None
    return stat.st_mtime_ns, stat.st_size


def gateway_request_activity_paths(paths: object, request_id: str, chunk_path: Path) -> tuple[Path, ...]:
    candidates = [chunk_path]
    for name in ("inbox", "processing"):
        folder = getattr(paths, name, None)
        if folder is not None:
            candidates.append(Path(folder) / f"{request_id}.json")
    return tuple(candidates)


# LLM: 单次尾读只按 byte offset 推进；每个完整 JSONL row 先交 typed consumer，再按需走 legacy projector。
# 函数用途: 读取 chunk 文件新增部分并返回累计行数、终态可见数和新游标。
def _poll_chunk_file(request: ChunkFilePollRequest) -> tuple[int, int, int]:
    chunks_printed = request.chunks_printed
    visible_chunks = request.visible_chunks
    chunk_offset = request.chunk_offset
    try:
        rows, next_offset, decode_error = read_request_progress_bytes(
            request.chunk_path,
            chunk_offset,
            max_bytes=STREAM_CHUNK_READ_MAX_BYTES,
        )
    except OSError as exc:
        print(f"gateway chat chunk load_error category={type(exc).__name__}", file=sys.stderr)
        return chunks_printed, visible_chunks, chunk_offset
    if decode_error:
        print("gateway chat chunk load_error category=utf8_decode", file=sys.stderr)
    chunk_offset = next_offset
    for cline in rows:
        consumed, visible = _emit_chunk_line(cline, request.on_chunk, request.on_event)
        chunks_printed += consumed
        visible_chunks += visible
    return chunks_printed, visible_chunks, chunk_offset


# LLM: 未提交candidate kind在任何callback前退休并正常推进游标；其它typed consumer异常仍沿原legacy投影，未知kind语义不变。
# 函数用途: 解码原chunk并只把合法公开事件交消费者，不改私有原档或断连恢复计数。
def _emit_chunk_line(
    cline: str,
    on_chunk: callable,
    on_event: object | None = None,
) -> tuple[int, int]:
    if not cline.strip():
        return 1, 0
    try:
        cobj = json.loads(cline)
    except json.JSONDecodeError as exc:
        print(f"gateway chat chunk load_error category=json_decode message={exc}", file=sys.stderr)
        return 1, 0
    if not isinstance(cobj, dict):
        print("gateway chat chunk load_error category=non_object_root", file=sys.stderr)
        return 1, 0
    if cobj.get("kind") in ("model_delta", "model_draft"):
        return 1, 0
    if callable(on_event):
        try:
            consumed = on_event(cobj)
            if consumed is StreamEventDisposition.REJECTED:
                # typed消费者明确拒绝的正文不能绕回plain渲染；拒绝也不证明终稿已展示。
                return 1, 0
            if consumed is True:
                terminal = str(cobj.get("kind") or "") == "assistant_final"
                return 1, 1 if terminal else 0
        except Exception as exc:  # noqa: BLE001 UI consumer 失败不能中断 Gateway 主链
            print(
                "gateway chat chunk event_error "
                f"category=consumer_exception message={exc}",
                file=sys.stderr,
            )
    chunk_text, terminal_response_streamed = project_gateway_stream_chunk(cobj)
    if chunk_text:
        visible = on_chunk(chunk_text)
        return 1, 1 if visible is True and terminal_response_streamed else 0
    return 1, 0


def check_gateway_alive(paths) -> bool:
    from ...agent.gateway_parts.status_rendering import gateway_running

    _, alive = gateway_running(paths)
    return alive


__all__ = [
    "ChatRequestContent",
    "GatewayChatObserver",
    "GatewayChunkPollRequest",
    "check_gateway_alive",
    "poll_gateway_chunks",
    "submit_chat_request",
]


# LLM: Network selection is explicit or based on URL host, never on local queue availability. No DNS lookup or local credential read occurs here.
# 函数用途: 为远程Gateway或强制网络模式选择纯HTTP观察器，本地默认保持原行为。
def network_gateway_observer(agent):
    import ipaddress
    import os
    from urllib.parse import urlsplit
    config = getattr(agent, "config", None)
    url = str(getattr(agent, "gateway_url", "") or getattr(config, "gateway_url", "")
              or os.environ.get("MY_AGENT_GATEWAY_URL", "") or f"http://127.0.0.1:{getattr(config, 'gateway_port', 0)}").rstrip("/")
    host = urlsplit(url).hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"
    if os.environ.get("MY_AGENT_TUI_NETWORK") != "1" and loopback:
        return None
    observer = NetworkGatewayObserver(agent, url)
    observer.bind_client_transport()
    return observer


# 函数用途: 按原编号核对受理；确认后返回网关原回执（调用方据 input_state 区分已入队与仍待入队），未确认则抛原异常。
def probe_gateway_input_status(agent, request_id: str, *, stop_event) -> dict:
    from ...agent.gateway_parts.request_http_client import (
        GatewayAskSubmissionUnconfirmed,
        gateway_input_status_path,
        gateway_result_path,
        gateway_submission_timeout,
        get_local_gateway_input_status,
        get_local_gateway_result,
    )

    network = network_gateway_observer(agent)
    identity = _gateway_submit_identity(agent)
    deadline = time.monotonic() + gateway_submission_timeout(agent)
    maximum_pause = GATEWAY_BUSY_RETRY_DELAYS[-1]
    for delay in chain((0.0, *GATEWAY_BUSY_RETRY_DELAYS), repeat(maximum_pause)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if stop_event.wait(min(delay, remaining)):
            raise InterruptedError("Gateway 请求观察已退出")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # 退避序列耗尽后沿原上限轮询，整个恢复窗口由配置时限约束。
        timeout = min(remaining, maximum_pause)
        if network is None:
            status, receipt = get_local_gateway_input_status(agent, identity, request_id, timeout=timeout)
        else:
            status, receipt = network.request_json(
                "GET", gateway_input_status_path(request_id), total_deadline_seconds=timeout,
            )
        if stop_event.is_set():
            raise InterruptedError("Gateway 请求观察已退出")
        _validate_observed_input(request_id, status, receipt)
        if status == 200:
            input_state = receipt.get("input_state")
            if input_state == "pending" or (
                input_state == "queued"
                and receipt.get("disposition") == "queued"
                and receipt.get("delivery_status") == "accepted"
            ):
                return receipt
            if input_state == "terminal_unknown" and receipt.get("target_turn_id") == "":
                # 独立入队的回执可能先被对账收口。只让原结果端点确认规范终态，
                # 由现有观察器继续交付同一请求及其进度。
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (network is not None and remaining < 0.1):
                    break
                timeout = min(remaining, maximum_pause)
                if network is None:
                    result_status, result = get_local_gateway_result(agent, identity, request_id, timeout=timeout)
                else:
                    result_status, result = network.request_json(
                        "GET", gateway_result_path(request_id), total_deadline_seconds=timeout,
                    )
                if stop_event.is_set():
                    raise InterruptedError("Gateway 请求观察已退出")
                if result_status in (401, 403):
                    raise PermissionError(
                        f"Gateway原结果未获授权（HTTP {result_status}，请求 {request_id}）。请检查原客户端凭据。"
                    )
                if result_status == 200:
                    if result.get("id") != request_id or result.get("request_id", request_id) != request_id:
                        raise ValueError("Gateway返回的请求身份不一致，不能接续其它任务。")
                    return receipt
                if result_status in (0, 202, 503):
                    continue
            break
        if status not in (0, 404, 503):
            break
    raise GatewayAskSubmissionUnconfirmed(request_id)


def _validate_observed_input(request_id: str, status: int, receipt: dict) -> None:
    if status in (401, 403):
        raise PermissionError(
            f"Gateway输入状态未获授权（HTTP {status}，请求 {request_id}），受理状态待核实。请检查原客户端凭据。"
        )
    if status == 200 and receipt.get("request_id") != request_id:
        raise ValueError("Gateway返回的请求身份不一致，不能接续其它任务。")


# LLM: A request-scoped HTTP observer owns only replay positions. It must never read server queue/chunks/heartbeat/terminal or export the host G1 credential.
# 类用途: 用认证SSE重连读取同一请求，繁忙或认证刷新失败后本请求仅走HTTP轮询。
class NetworkGatewayObserver:
    # LLM: Construction does not read credentials, create threads, touch files or issue requests.
    # 函数用途: 保存目标地址和原身份来源；运输凭据仅在发HTTP时读取显式远程配置。
    def __init__(self, agent, base_url):
        self.agent, self.base_url = agent, base_url
        self.cursor, self.line_cursor = "", 0
        self._http_only = False
        self._refreshed = False

    # LLM: Explicit remote headers retain precedence; configured tokens use the middleware contract. Never read local G1 credentials or replace original identity.
    # 函数用途: 生成原用户/群身份头及远程认证头，不读取宿主G1凭据。
    def _headers(self):
        from ...agent.auth.middleware import AuthMiddleware

        identity = _gateway_submit_identity(self.agent)
        headers = {"X-User-Id": identity["user_id"], "X-Channel": identity["channel"]}
        if identity.get("channel_chat_type"):
            headers["X-Channel-Chat-Type"] = identity["channel_chat_type"]
        if identity.get("channel_chat_id"):
            headers["X-Channel-Chat-Id"] = identity["channel_chat_id"]
        provider = getattr(self.agent, "gateway_network_headers", None)
        if callable(provider):
            identity_headers = {key.lower() for key in headers}
            headers.update({key: value for key, value in provider().items() if key.lower() not in identity_headers})
        else:
            token = getattr(getattr(self.agent, "config", None), "gateway_auth_token", "")
            if isinstance(token, str) and token:
                headers[AuthMiddleware.HEADER_TOKEN] = token
        return headers

    # LLM: POST统一复用原owner投影（含群metadata）；审批/提交不能另走丢身份的旁路。
    # 会话头、认证/禁止重定向、原超时秒数与0.1下限保持，不读G1或重试写入，也不修改调用方payload。
    # 函数用途: 执行一次有界JSON请求，所有控制和审批沿同一HTTP入口。
    def request_json(self, method, path, payload=None, *, total_deadline_seconds=None, conversation_id: str = ""):
        import urllib.error
        import urllib.request

        from ...agent.common.authenticated_http import open_authenticated_request
        from ...agent.gateway_parts.request_http_client import read_gateway_http_error

        headers = self._headers()
        if conversation_id:
            headers["X-Conversation-Id"] = str(conversation_id)
        data = None
        if payload is not None:
            owner = getattr(self.agent, "owner_identity", None)
            if method == "POST" and owner is not None:
                from ..chat_client_context import _with_client_identity

                payload = _with_client_identity(owner, payload)
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        timeout = max(0.1, float(total_deadline_seconds if total_deadline_seconds is not None else config_value_or_default(self.agent.config, "gateway_request_timeout")))
        try:
            with open_authenticated_request(request, timeout=timeout) as response:
                raw = response.read(STREAM_CHUNK_READ_MAX_BYTES + 1)
                if len(raw) > STREAM_CHUNK_READ_MAX_BYTES:
                    return 0, {}
                value = json.loads(raw.decode("utf-8"))
                return response.status, value if isinstance(value, dict) else {}
        except urllib.error.HTTPError as error:
            return read_gateway_http_error(error, include_retry_after=(method == "POST" and path == "/ask"))
        except (OSError, ValueError, HTTPException):
            return 0, {}

    # LLM: The existing authenticated ask path still freezes identity and invokes allocation callback before this single HTTP effect.
    # 函数用途: 只提交一次原输入，不做受理不明重试或文件队列降级。
    def submit(self, payload):
        return self.request_json("POST", "/ask", payload)

    def probe_input_status(self, request_id, *, timeout):
        from ...agent.gateway_parts.request_http_client import gateway_input_status_path

        status, receipt = self.request_json("GET", gateway_input_status_path(request_id), total_deadline_seconds=timeout)
        _validate_observed_input(request_id, status, receipt)

    # LLM: Full validated DTOs go to the existing client permission route; never turn a persistent grant into approve-once or an IM command.
    # 函数用途: 核对精确审批编号并发送完整决定；服务端重新核 owner、会话、lease、截止和 binding。
    def permission_sink(self, request_value, decision_value, *, conversation_id):
        from ...agent.gateway_parts.permission_bridge import _approval_decision, _approval_request
        request = _approval_request(request_value)
        decision = _approval_decision(decision_value)
        if request.permission_id != decision.permission_id:
            raise ValueError("gateway permission decision id mismatch")
        status, body = self.request_json("POST", "/client/agent-permission", {
            "conversation_id": conversation_id, "run_id": request.binding["run_id"],
            "request": request.to_dict(), "decision": decision.to_dict()})
        if status != 200 or not body.get("ok"):
            raise PermissionError("Gateway未确认审批决定")

    # LLM: 原timeout/schema/授权保持；仅当前实例透传同一秒数与GET会话范围，不改共享类或身份来源。
    # 函数用途: 为当前客户端绑定远程只读查询和控制HTTP，不更改共享类或其他用户客户端。
    def bind_client_transport(self):
        self.agent.get_gateway_json = lambda path, *, timeout, conversation_id="", **_: self.request_json("GET", path, total_deadline_seconds=timeout, conversation_id=conversation_id)
        self.agent.post_gateway_json = lambda path, payload, *, timeout: self.request_json("POST", path, payload, total_deadline_seconds=timeout)
        self.agent.wait_for_gateway_readiness = self.wait_for_readiness

    # LLM: 远端就绪只读原/status，复用统一观测/等待DTO及轮询间隔；PID只作远端诊断，不查本机文件或进程。
    # 函数用途: 在启动总预算内等待远端明确running；公开状态不验证凭据，认证仍由后续原业务请求裁决。
    def wait_for_readiness(self, _paths, *, timeout, on_observation=None):
        from ...agent.gateway_parts.status_rendering import (
            _GATEWAY_FAILED_STATUSES,
            _GATEWAY_READY_POLL_SECONDS,
            REASON_GATEWAY_NOT_READY,
            REASON_GATEWAY_READY,
            REASON_GATEWAY_START_FAILED,
            REASON_GATEWAY_START_TIMEOUT,
            REASON_GATEWAY_STARTING,
            GatewayReadiness,
            GatewayReadinessWait,
        )

        started = time.monotonic()
        deadline = started + max(0.0, float(timeout))
        polls = 0
        observed_alive = False
        def read_status(remaining):
            return self.request_json("GET", "/status", total_deadline_seconds=remaining)

        while polls == 0 or time.monotonic() < deadline:
            # 运输已有0.1秒单次下限；预算耗尽后不再追加探测或睡眠。
            code, body = read_status(max(0.1, deadline - time.monotonic()))
            if code == 503:
                code, body = request_gateway_with_retry(read_status, deadline=deadline, initial=(code, body))
            polls += 1
            status = body.get("status", "") if code == 200 else ""
            ready = status == "running"
            state, reason = "stopped", REASON_GATEWAY_NOT_READY
            if ready:
                state, reason = "ready", REASON_GATEWAY_READY
            elif status == "starting":
                state, reason = "starting", REASON_GATEWAY_STARTING
            elif status in _GATEWAY_FAILED_STATUSES:
                state, reason = "failed", REASON_GATEWAY_START_FAILED
            elif code in (401, 403):
                state, reason = "failed", "GATEWAY_AUTH_DENIED"
            observed_alive = observed_alive or code == 200
            raw_pid = body.get("pid")
            last = GatewayReadiness(state=state, reason=reason,
                pid=raw_pid if type(raw_pid) is int and raw_pid > 0 else None,
                process_alive=code == 200, ready=ready, status=status, source="http:/status",
                started_at=0.0, observed_at=time.time())
            if on_observation is not None:
                on_observation(last)
            remaining = deadline - time.monotonic()
            if ready or state == "failed" or remaining <= 0:
                break
            time.sleep(min(_GATEWAY_READY_POLL_SECONDS, remaining))
        reason = last.reason if ready or state == "failed" else (
            REASON_GATEWAY_START_TIMEOUT if state == "starting" else REASON_GATEWAY_NOT_READY)
        return GatewayReadinessWait(state=state if ready or state == "failed" else "timeout",
            reason=reason, ready=ready, pid=last.pid, elapsed_seconds=round(time.monotonic() - started, 3),
            polls=polls, observed_alive=observed_alive, last=last)

    # LLM: LF/blank-line terminated frames alone are observable. An incomplete UTF-8/data/id fragment never commits the cursor.
    # 函数用途: 解析有界SSE完整帧，断连时丢弃半帧并保留上一条已消费游标。
    def _frames(self, response):
        event, cursor, data, size = "message", "", [], 0
        while True:
            raw = response.readline(STREAM_CHUNK_READ_MAX_BYTES + 1)
            if not raw:
                return
            size += len(raw)
            if size > STREAM_CHUNK_READ_MAX_BYTES or not raw.endswith(b"\n"):
                return
            line = raw.rstrip(b"\r\n").decode("utf-8")
            if not line:
                if data:
                    yield event, json.loads("\n".join(data)), cursor
                event, cursor, data, size = "message", "", [], 0
            elif line.startswith("event:"):
                event = line[6:].lstrip(" ")
            elif line.startswith("id:"):
                cursor = line[3:].lstrip(" ")
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))

    # LLM: Count/dispatch through the exact existing public event consumer; neither transport nor heartbeat implies model completion.
    # 函数用途: 将公开事件交原TUI/plain回调，保留原显示计数。
    def _emit(self, request, event):
        count, visible = _emit_chunk_line(json.dumps(event, ensure_ascii=False), request.on_chunk, request.on_event)
        request.chunks_printed_ref[0] += count
        if request.visible_chunks_ref is not None:
            request.visible_chunks_ref[0] += visible

    # LLM: 终态只认原HTTP/SSE；HTTP先冻结终态再排空到游标不前进，异常页重试有原deadline上限，认证失败不返回缓存结果。
    # 函数用途: 优先SSE续读；HTTP兜底在终态返回前补齐所有进度尾页，不读取服务器或G1文件。
    def __call__(self, request):
        import urllib.error
        import urllib.parse
        import urllib.request

        from ...agent.common.authenticated_http import open_authenticated_request
        from ...agent.gateway_parts.request_worker import _WAIT_POLL_STEPS_SECONDS
        request_id = request.terminal_path.stem
        quoted = urllib.parse.quote(request_id, safe="")
        include = "assistant_text_delta,assistant_text_reset,assistant_text_done,workflow_step_progress"

        now_mono = time.monotonic()
        now_wall = time.time()
        raw_deadline = float(getattr(request, "deadline", 0.0) or 0.0)
        if raw_deadline > 1e8:
            hard_mono_deadline = now_mono + max(0.0, raw_deadline - now_wall)
        elif raw_deadline > 0:
            hard_mono_deadline = now_mono + raw_deadline
        else:
            hard_mono_deadline = float("inf")

        inactivity_timeout = float(getattr(request, "inactivity_timeout_seconds", 0) or 0)
        default_inactivity = max(_WAIT_POLL_STEPS_SECONDS[-1], inactivity_timeout) if inactivity_timeout > 0 else float("inf")
        rolling_deadline = now_mono + default_inactivity

        last_observed_heartbeat = None
        last_observed_updated_at = None

        def refresh_inactivity_deadline() -> None:
            nonlocal rolling_deadline, hard_mono_deadline
            timeout_span = default_inactivity if default_inactivity < float("inf") else max(_WAIT_POLL_STEPS_SECONDS[-1] * 4, 30.0)
            rolling_deadline = time.monotonic() + timeout_span
            if getattr(request, "on_wait_timeout", None) is not None:
                hard_mono_deadline = max(hard_mono_deadline, rolling_deadline)

        def current_remaining_seconds() -> float:
            effective_deadline = min(hard_mono_deadline, rolling_deadline)
            return max(0.1, effective_deadline - time.monotonic())

        failures = 0
        status_probed = False
        wait = request.wait_for_cancel or time.sleep

        def observe_interruption() -> None:
            nonlocal status_probed
            if request.is_wait_cancelled is None or request.is_wait_cancelled() or status_probed:
                return
            self.probe_input_status(request_id, timeout=min(current_remaining_seconds(), GATEWAY_BUSY_RETRY_DELAYS[-1]))
            status_probed = True

        while True:
            if callable(request.is_wait_cancelled) and request.is_wait_cancelled():
                return {}
            now = time.monotonic()
            if now >= min(hard_mono_deadline, rolling_deadline):
                if request.on_wait_timeout is None:
                    return {}
                request.on_wait_timeout()
                rolling_deadline = time.monotonic() + max(_WAIT_POLL_STEPS_SECONDS[-1], inactivity_timeout)
                hard_mono_deadline = max(hard_mono_deadline, rolling_deadline)
            if not self._http_only:
                headers = {**self._headers(), "Accept": "text/event-stream"}
                if self.cursor:
                    headers["Last-Event-ID"] = self.cursor
                target = urllib.request.Request(self.base_url + f"/client/requests/{quoted}/events?include={include}", headers=headers)
                stream_opened = False
                wait_window_expired = False
                try:
                    with open_authenticated_request(target, timeout=current_remaining_seconds()) as response:
                        stream_opened = True
                        for kind, data, cursor in self._frames(response):
                            if callable(request.is_wait_cancelled) and request.is_wait_cancelled():
                                return {}
                            status_probed = False
                            if cursor.startswith(f"v1:{request_id}:") and "\x00" not in cursor:
                                parts = cursor.split(":")
                                if len(parts) == 5 and parts[3].isdecimal() and parts[4].isdecimal():
                                    self.cursor, self.line_cursor = cursor, int(parts[3])
                            if kind == "progress" and isinstance(data, dict) and isinstance(data.get("event"), dict):
                                self._emit(request, data["event"])
                                refresh_inactivity_deadline()
                            elif kind == "reset":
                                self.cursor, self.line_cursor = "", 0
                                if callable(request.on_event):
                                    request.on_event({"kind": "assistant_text_reset", "request_id": request_id})
                                refresh_inactivity_deadline()
                            elif kind == "terminal" and isinstance(data, dict) and isinstance(data.get("result"), dict):
                                return data["result"]
                            if time.monotonic() >= min(hard_mono_deadline, rolling_deadline):
                                wait_window_expired = True
                                break
                    if not wait_window_expired:
                        failures += 1
                except urllib.error.HTTPError as error:
                    with error:
                        status = error.code
                    if status == 503:
                        self._http_only = True
                        observe_interruption()
                    elif status in (401, 403):
                        refresh = getattr(self.agent, "refresh_gateway_network_credentials", None)
                        if self._refreshed or not callable(refresh) or not refresh():
                            self._http_only = True
                        self._refreshed = True
                    else:
                        failures += 1
                except (OSError, UnicodeError, ValueError, HTTPException) as error:
                    is_timeout = isinstance(error, TimeoutError) or (
                        isinstance(error, urllib.error.URLError) and isinstance(error.reason, TimeoutError)
                    )
                    if stream_opened and is_timeout and time.monotonic() >= min(hard_mono_deadline, rolling_deadline):
                        wait_window_expired = True
                    else:
                        failures += 1
                if wait_window_expired:
                    continue
                if failures:
                    observe_interruption()
                if request.is_wait_cancelled is not None and request.is_wait_cancelled():
                    return {}
                if failures >= 2:
                    self._http_only = True
                if not self._http_only:
                    wait(_WAIT_POLL_STEPS_SECONDS[0])
                    continue
            result_status, result = self.request_json("GET", f"/result/{quoted}", total_deadline_seconds=current_remaining_seconds())
            if result_status in (401, 403):
                raise PermissionError("Gateway网络结果未获授权")
            if result_status in (0, 503):
                observe_interruption()
            if isinstance(result, dict):
                heartbeat = result.get("lease_heartbeat_at")
                updated_at = result.get("updated_at")
                phase = str(result.get("status_phase") or "")
                if heartbeat is not None and heartbeat != last_observed_heartbeat:
                    last_observed_heartbeat = heartbeat
                    refresh_inactivity_deadline()
                if updated_at is not None and updated_at != last_observed_updated_at:
                    last_observed_updated_at = updated_at
                    refresh_inactivity_deadline()
                if (phase in ("waiting_for_approval", "permission", "tool_approval")
                        or result.get("waiting_for_approval")
                        or result.get("agent_permission_requests")):
                    refresh_inactivity_deadline()
            terminal = result_status == 200
            while True:
                if callable(request.is_wait_cancelled) and request.is_wait_cancelled():
                    return {}
                status, batch = self.request_json("GET", f"/progress/{quoted}?since={self.line_cursor}&include={include}", total_deadline_seconds=current_remaining_seconds())
                if status in (401, 403):
                    raise PermissionError("Gateway网络观察未获授权")
                if status in (0, 503):
                    observe_interruption()
                if status == 200:
                    if result_status not in (0, 503):
                        status_probed = False
                    events = batch.get("events", [])
                    if events:
                        refresh_inactivity_deadline()
                    for event in events:
                        self._emit(request, event)
                        if isinstance(event, dict) and event.get("kind") in ("agent_tool_approval", "tool_approval", "permission"):
                            refresh_inactivity_deadline()
                    next_cursor = max(self.line_cursor, int(batch.get("next", self.line_cursor)))
                    if terminal and next_cursor == self.line_cursor:
                        return result
                    self.line_cursor = next_cursor
                if not terminal:
                    break
                if time.monotonic() >= min(hard_mono_deadline, rolling_deadline):
                    return result
                if status != 200:
                    wait(_WAIT_POLL_STEPS_SECONDS[-1])
            wait(_WAIT_POLL_STEPS_SECONDS[-1])
