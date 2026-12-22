# LLM: 本模块只实现 HTTP 信封的显式期限和读取上限；不得生成请求、重试、启动 worker 或改变普通 SSE 合同。
# 模块用途: 供唯一 Gateway 传输入口校验严格请求、有限读取正文，并取得同一个标准库 socket。
from __future__ import annotations

import http.client
import json
import math
import socket
import time
import urllib.error
from typing import TYPE_CHECKING, Any

from ..common.strict_json import load_strict_json
from .errors import ProviderResponseError, ProviderTimeoutError

if TYPE_CHECKING:
    from .gateway_helpers import GatewayRequest

# 严格 JSON 校验嵌套最多 64 层：防畸形深嵌套请求拖垮解析，无物理单位。
_STRICT_JSON_MAX_DEPTH = 64
# 单个流事件（SSE 的一行、WebSocket 的一条消息）或整份非流式正文最多收多少字节。最大的正常内容是终态事件：它带回
#   整份请求配置（说明与工具表）和全部输出，几 MB；更大的只会来自坏掉的接口。64 MB 沿用 WebSocket 传输原有的单条上限。
# measured: 12-22 一条 4 GB、一直不换行的流，回合 3.4 秒收口，进程多占 123 MB；以前会一直攒进内存。
MODEL_EVENT_MAX_BYTES = 64 * 1024 * 1024
# 一次答案（正文、思考、工具参数合计）最多收多少字符。现有模型一次最多输出约 25.6 万 token，约 100 万字符，留四倍余量。
#   更长的文字会让脱敏等正则一次跑几十秒；无 GIL 的解释器里那段时间所有用户都停着。
# measured: 12-22 一份 100 MB 的答案让别的用户停了五分钟以上；按这个数截断后回合 27 秒收口，别人的状态请求最慢 0.25 秒。
MODEL_ANSWER_MAX_CHARS = 4 * 1024 * 1024
# 一次流式答案的事件原文合计最多收多少字符；没有内容的事件不算进上面的答案长度，也不能无限收。
# measured: 12-22 按接口文档的示例，每个 token 的事件 Chat 为 287 字符、Responses 为 206 字符，25.6 万 token 约 7300 万字符，留三倍多余量。
MODEL_STREAM_MAX_CHARS = 256 * 1024 * 1024
# 供应商错误正文只用来取错误码和诊断，正常几 KB，网页形式的错误页也不到 1 MB；多出来的不收。
# measured: 12-22 一个 1 GB 的错误页让进程多占 5.4 GB，截断后 130 MB。
PROVIDER_ERROR_MAX_BYTES = 1024 * 1024


class ModelAnswerTooLong(Exception):
    """One event of the model stream is larger than any real answer; what came before it stays valid."""


# LLM: 仅校验新增显式限制，不重解释既有普通模型配置；发网前统一拒绝布尔、非有限数、溢出数和非法计数。
# 池须有 checkout/checkin；只有显式允许重试的池可使用普通请求策略。
# 函数用途: 检查严格 HTTP 信封，避免无效期限、重试次数和连接池策略导致意外发送。
def validate_request_limits(request: GatewayRequest) -> None:
    deadline = request.deadline
    if deadline is not None:
        try:
            valid = not isinstance(deadline, bool) and isinstance(deadline, (int, float)) and math.isfinite(deadline)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("deadline 必须是有限单调时钟数值")
    retries = request.max_retries
    if retries is not None and (type(retries) is not int or retries < 0):
        raise ValueError("max_retries 必须是大于等于 0 的整数")
    response_bytes = request.max_response_bytes
    if response_bytes is not None and (type(response_bytes) is not int or response_bytes < 1):
        raise ValueError("max_response_bytes 必须是大于等于 1 的整数")
    pool = getattr(request, "connection_pool", None)
    if pool is not None:
        if not callable(getattr(pool, "checkout", None)) or not callable(getattr(pool, "checkin", None)):
            raise ValueError("复用长连接的请求必须零重试、禁止重定向并有绝对期限")
        if (getattr(pool, "allows_retrying_requests", False) is not True
                and (request.max_retries != 0 or request.allow_redirects is not False or deadline is None)):
            raise ValueError("复用长连接的请求必须零重试、禁止重定向并有绝对期限")


# LLM: 用户取消优先于局部到期；返回剩余绝对期限，绝不重新授予等待时长，也不声称能强停 DNS/CPU。
# 函数用途: 在网络和解析安全点检查取消与期限，超时沿既有 wall_clock 错误合同返回。
def remaining_deadline_seconds(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    from ..concurrency.interrupt import is_interrupted

    if is_interrupted():
        raise InterruptedError("模型接口请求已被用户停止")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProviderTimeoutError("模型接口请求总期限已耗尽", stage="wall_clock")
    return remaining


def stream_deadline_phase(
    phase_deadline: float, total_deadline: float | None, phase: str,
) -> tuple[float, str]:
    """比较绝对截止并保留最先到期的来源。"""
    if total_deadline is not None and total_deadline <= phase_deadline:
        return total_deadline, "wall_clock"
    return phase_deadline, phase


# LLM: 仅访问 CPython urllib 的已知响应及 HTTPError 外壳，不探测任意对象；guard 和有限读取共用这个 socket 事实源。
# 函数用途: 取得成功或错误响应实际持有的 socket，供设置读取期限和中断关闭。
def stdlib_response_socket(response: Any) -> socket.socket | None:
    if isinstance(response, urllib.error.HTTPError):
        response = response.fp
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    transport = getattr(raw, "_sock", None)
    return transport if isinstance(transport, socket.socket) else None


# LLM: 每种请求都有字节上限（没有显式上限时用 MODEL_EVENT_MAX_BYTES）；严格请求分块收取并按剩余期限更新真实 socket，不启动线程。
# 函数用途: 读取完整 HTTP 正文，在超量、取消或到期时拒绝返回半份响应；调用方负责 guard 和 watchdog 的生命周期。
def read_response_body(response: Any, request: GatewayRequest) -> bytes:
    limit = MODEL_EVENT_MAX_BYTES if request.max_response_bytes is None else request.max_response_bytes
    body = _read_body(response, request, limit)
    if len(body) > limit:
        raise ProviderResponseError(
            f"模型接口响应超过本次字节上限（{limit} 字节），已停止接收", error_code="PROVIDER_RESPONSE_TOO_LARGE",
        )
    return body


# LLM: 只截错误正文；显式设了上限的请求仍按原合同报超量。调用方截断后必须中止连接，剩余字节不能留给下一次请求。
# 函数用途: 读取供应商错误正文的开头，返回（内容, 是否读完）。
def read_error_body(response: Any, request: GatewayRequest) -> tuple[bytes, bool]:
    if request.max_response_bytes is not None:
        return read_response_body(response, request), True
    body = _read_body(response, request, PROVIDER_ERROR_MAX_BYTES)
    return body[:PROVIDER_ERROR_MAX_BYTES], len(body) <= PROVIDER_ERROR_MAX_BYTES


# 函数用途: 最多读 limit + 1 字节；多出的一字节告诉调用方后面还有内容。没到上限就断流按半份正文报错。
def _read_body(response: Any, request: GatewayRequest, limit: int) -> bytes:
    if request.deadline is None and request.max_response_bytes is None:
        body = response.read(limit + 1)
        return body if len(body) > limit else _complete_body(response, body)
    body = bytearray()
    read = getattr(response, "read1", None)
    if not callable(read):
        read = response.read
    while True:
        remaining = remaining_deadline_seconds(request.deadline)
        transport = stdlib_response_socket(response)
        if remaining is not None and transport is not None:
            transport.settimeout(min(remaining, float(request.timeout)))
        chunk = read(min(65536, limit + 1 - len(body)))
        remaining_deadline_seconds(request.deadline)
        if not chunk:
            return _complete_body(response, bytes(body))
        body.extend(chunk)
        if len(body) > limit:
            return bytes(body)


# 函数用途: 连接在约定长度之前断开时按半份正文报错，否则原样返回。
def _complete_body(response: Any, body: bytes) -> bytes:
    # absent: 没有 Content-Length 的响应和分块响应没有剩余长度，读到结尾就是完整的。
    unread = getattr(response, "length", None)
    if isinstance(unread, int) and unread > 0:
        raise http.client.IncompleteRead(body, unread)
    return body


# LLM: 显式限制请求先检查嵌套资源，再复用原 strict_json；成功或失败都复核同一 deadline，领域 schema 留给后端。
# 函数用途: 在总期限内解码完整响应，普通模型保留既有宽松 JSON 行为，不重复实现解析器。
def decode_response_json(raw: bytes, request: GatewayRequest) -> Any:
    remaining_deadline_seconds(request.deadline)
    try:
        if any(value is not None for value in (request.deadline, request.max_retries, request.max_response_bytes)):
            _check_json_nesting(raw, request.deadline)
            return load_strict_json(raw)
        return json.loads(raw.decode("utf-8", "replace"))
    finally:
        remaining_deadline_seconds(request.deadline)


# LLM: 扫描只限制严格传输的容器嵌套，不代替唯一 JSON 解析器；忽略字符串和转义，防止提高 Python 递归限后耗尽 C 栈。
# 函数用途: 用字符串/转义两个状态位拒绝超过 64 层的响应，扫描期间仍检查当前请求的取消和期限。
def _check_json_nesting(raw: bytes, deadline: float | None) -> None:
    depth = 0
    in_string = False
    escaped = False
    for offset, value in enumerate(raw):
        if offset % 65536 == 0:
            remaining_deadline_seconds(deadline)
        if in_string:
            in_string = escaped or value != 34
            escaped = not escaped and value == 92
            continue
        if value == 34:
            in_string = True
        elif value in (91, 123):
            depth += 1
        elif value in (93, 125):
            depth = max(0, depth - 1)
        if depth > _STRICT_JSON_MAX_DEPTH:
            raise ValueError("JSON 嵌套超过严格响应的 64 层上限")
