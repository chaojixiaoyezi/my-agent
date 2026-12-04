# LLM: 正式本地提交只经原认证HTTP/ask让宿主冻结owner；ID与callback先于effect，unknown只留同ID，不向文件队列fallback。
# 模块用途: 运输完整原输入与执行快照；受理未知保留原ID供调用方观察，既不构造Agent，也不签host owner/route或改宿主业务状态。
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from typing import TYPE_CHECKING

from ..common.authenticated_http import open_authenticated_request
from ..settings.defaults import config_value_or_default
from .client_credentials import gateway_client_credentials
from .input_identity import http_input_identity
from .io import STREAM_CHUNK_READ_MAX_BYTES, gateway_response_path, new_gateway_request_id

if TYPE_CHECKING:
    from .request_client import GatewayAskParams


# LLM: 此异常只说明客户端运输受理未确认，request_id仍原幂等身份；不能倒写宿主任务失败、取消、生成新ID或自动重投。
# 类用途: 保留客户端查询和续接观察所需的原请求编号。
class GatewayAskSubmissionUnconfirmed(TimeoutError):
    error_code = "INPUT_DISPOSITION_UNCONFIRMED"

    # 函数用途: 告诉用户这次提交是否已被宿主受理仍不确定，应保留ID查询而不要重发。
    def __init__(self, request_id: str):
        self.request_id = request_id
        super().__init__(
            f"Gateway受理未确认，请勿重发；请用原请求ID查询：{request_id}。这不表示宿主任务失败或未受理。"
        )


class GatewayAskSubmissionRejected(ValueError):
    """宿主明确报告尚未受理，保留服务端处置参数。"""

    effect_outcome = "not_started"

    def __init__(self, request_id: str, status: int, result: dict):
        self.request_id = request_id
        self.status = status
        self.error_code = result["error_code"]
        self.retryable = result.get("retryable") is True
        self.retry_after = result.get("retry_after")
        next_action = result.get("next_action")
        self.next_action = next_action if isinstance(next_action, str) and next_action.isprintable() else (
            "稍后用同一请求 ID 重试。" if self.retryable else "核对输入和服务端日志后重试。"
        )
        self.bound = result.get("bound")
        self.limit = result.get("limit")
        self.occupied = result.get("occupied")
        self.requested = result.get("requested")
        details = "，".join(
            f"{label} {value}"
            for label, value in (
                ("范围", self.bound), ("上限", self.limit), ("已占用", self.occupied), ("本次需要", self.requested)
            )
            if value is not None and value != ""
        )
        message = f"Gateway拒绝本次输入（HTTP {status}，{self.error_code}，请求 {request_id}），本次未受理。"
        if isinstance(public_message := result.get("message"), str) and public_message.isprintable():
            message += public_message
        if details:
            message += f"{details}。"
        if self.retry_after:
            message += f"Retry-After {self.retry_after}。"
        super().__init__(f"{message}{self.next_action}")


# 函数用途: 核对原始输入与待提交正文，避免客户端显示文案替代用户输入。
def _original_ask_prompt(params: GatewayAskParams) -> str:
    from .request_client import _normalized_gateway_prompt

    raw = params.original_prompt if params.original_prompt is not None else params.prompt
    if not isinstance(raw, str):
        raise ValueError("Gateway原始输入必须是文字。")
    prompt = _normalized_gateway_prompt(raw)
    if prompt != _normalized_gateway_prompt(params.prompt):
        raise ValueError("Gateway 原始输入与待提交正文不一致，请重新提交原始输入。")
    return prompt


# LLM: 仅沿原params通道/会话/附件快照建立HTTP body；queue是明确新回合意图，权限、归属与实际C准备均留宿主。
# 函数用途: 预分配原 ID 并登记显示，按宿主明确返回的受理状态续接原请求或提示用户。
def submit_authenticated_ask(paths, params, submit_request, on_request_allocated):
    from .request_client import (
        GatewayAskExecutionOptions,
        _gateway_conversation_payload,
        _gateway_identity_metadata,
        gateway_request_workspace_payload,
    )

    prompt = _original_ask_prompt(params)
    conversation = _gateway_conversation_payload(params)
    user_id = str(params.canonical_user_id or params.channel_user_id)
    channel = conversation["channel"]
    message_id = str(params.client_message_id or new_gateway_request_id())
    request_id, _ = http_input_identity(
        user_id=user_id,
        channel=channel,
        conversation_id=conversation["channel_conversation_id"],
        message_id=message_id,
    )
    metadata = {**_gateway_identity_metadata(params, conversation), "message_id": message_id}
    options = GatewayAskExecutionOptions(
        inject=tuple(params.inject or ()),
        prompt_files=tuple(params.prompt_files or ()),
        save=params.save,
        include_prompt=params.include_prompt,
        resume_context=params.resume_context,
        tool_approval=params.interactive_approvals,
        rich_transcript=params.rich_transcript,
        tui_streaming=params.tui_streaming,
        sealed_chunk_replay=params.sealed_chunk_replay,
        cli_chat_style=params.cli_chat_style,
        input_media=params.input_media,
    )
    body = {
        "prompt": prompt,
        "user_id": user_id,
        "channel": channel,
        "conversation_id": conversation["channel_conversation_id"],
        "metadata": metadata,
        "delivery_intent": "queue",
        **options.to_payload(),
    }
    workspace = gateway_request_workspace_payload(params.workspace_root, params.workspace_roots)
    if workspace:
        body["workspace"] = workspace
    if on_request_allocated is not None:
        on_request_allocated(request_id)
    status, result = submit_request(body)
    if status in {401, 403}:
        raise PermissionError("Gateway未授权本次输入，请检查原客户端凭据。")
    if not isinstance(result, dict):
        result = {}
    returned_id = result.get("request_id")
    same_id = returned_id == request_id
    if returned_id and not same_id:
        raise GatewayAskSubmissionUnconfirmed(request_id)
    effect_outcome = result.get("effect_outcome")
    error_code = result.get("error_code")
    structured_error = isinstance(error_code, str) and error_code.isprintable() and bool(error_code.strip())
    if 400 <= status < 600 and structured_error and effect_outcome == "not_started":
        if "request_id" in result and not same_id:
            raise GatewayAskSubmissionUnconfirmed(request_id)
        raise GatewayAskSubmissionRejected(request_id, status, result)
    if 400 <= status < 500 and status != 413 and effect_outcome is None:
        raise ValueError(f"Gateway拒绝本次输入（HTTP {status}），请检查输入或服务入口。")
    accepted = (
        200 <= status < 300
        and result.get("delivery_status") == "accepted"
        and result.get("input_state") == "queued"
        and result.get("disposition") == "queued"
    )
    # 队列写入已证实，回执补写失败时仍可沿原编号观察终态。
    committed = 400 <= status < 600 and structured_error and effect_outcome == "action_committed"
    if not (same_id and (accepted or committed)):
        raise GatewayAskSubmissionUnconfirmed(request_id)
    return (
        request_id,
        paths.inbox / (request_id + ".json"),
        gateway_response_path(paths, request_id),
    )


# LLM: 同原G1 reader加载宿主凭据，原typed用户/群header随body发送；提交cap与结果等待分责，仍只发一次，无重试或无认证降级。
# 函数用途: 按配置提交上限与请求超时的较小值向本地Gateway执行一次POST，未知仍保原运输事实。
def post_gateway_ask(agent, payload):
    port = int(getattr(agent.config, "gateway_port", 0) or 0)
    if port <= 0:
        raise ValueError("本地Gateway端口未配置，未发送请求。")
    metadata = payload["metadata"]
    headers = _local_gateway_headers(agent, {
        "user_id": payload["user_id"],
        "channel": payload["channel"],
        "channel_chat_type": metadata.get("channel_chat_type"),
        "channel_chat_id": metadata.get("channel_chat_id"),
    })
    headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/ask",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
    )
    timeout = gateway_submission_timeout(agent)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
            return int(response.status), body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as error:
        return read_gateway_http_error(error, include_retry_after=True)
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            raise ConnectionError("Gateway连接被拒绝，请确认原服务已启动；请求未发送。") from None
        return 0, {}
    except ConnectionRefusedError:
        raise ConnectionError("Gateway连接被拒绝，请确认原服务已启动；请求未发送。") from None
    except (OSError, UnicodeError, ValueError, HTTPException):
        return 0, {}


def read_gateway_http_error(error: urllib.error.HTTPError, *, include_retry_after: bool = False) -> tuple[int, dict]:
    """一次读取错误响应，保留有界 JSON 与明确请求的退避响应头。"""
    try:
        with error:
            raw = error.read(STREAM_CHUNK_READ_MAX_BYTES + 1)
            value = json.loads(raw.decode("utf-8")) if len(raw) <= STREAM_CHUNK_READ_MAX_BYTES else None
    except (OSError, ValueError, HTTPException):
        value = None
    body = value if isinstance(value, dict) else {}
    if include_retry_after:
        body.pop("retry_after", None)
        retry_after = error.headers.get("Retry-After") if error.headers is not None else None
        if retry_after and retry_after.isprintable():
            body["retry_after"] = retry_after
    return error.code, body


def gateway_submission_timeout(agent) -> float:
    cap = float(config_value_or_default(agent.config, "gateway_submission_timeout_cap_seconds"))
    return min(cap, max(0.1, float(config_value_or_default(agent.config, "gateway_request_timeout"))))


def gateway_input_status_path(request_id: str) -> str:
    return f"/input-status/{urllib.parse.quote(request_id, safe='')}"


def gateway_result_path(request_id: str) -> str:
    return f"/result/{urllib.parse.quote(request_id, safe='')}"


def _local_gateway_headers(agent, identity) -> dict[str, str]:
    headers = {
        "X-User-Id": str(identity["user_id"]),
        "X-Channel": str(identity["channel"]),
        **gateway_client_credentials(agent).headers(),
    }
    if identity.get("channel_chat_type") and identity.get("channel_chat_id"):
        headers["X-Channel-Chat-Type"] = identity["channel_chat_type"]
        headers["X-Channel-Chat-Id"] = identity["channel_chat_id"]
    return headers


def get_local_gateway_input_status(agent, identity, request_id, *, timeout):
    """沿本地 POST 相同的身份和凭据只读原输入回执。"""
    return _get_local_gateway_json(agent, identity, gateway_input_status_path(request_id), timeout=timeout)


def get_local_gateway_result(agent, identity, request_id, *, timeout):
    """沿原输入的身份和凭据只读规范终态结果。"""
    return _get_local_gateway_json(agent, identity, gateway_result_path(request_id), timeout=timeout)


def _get_local_gateway_json(agent, identity, path, *, timeout):
    port = int(getattr(agent.config, "gateway_port", 0) or 0)
    headers = _local_gateway_headers(agent, identity)
    request = urllib.request.Request(f"http://127.0.0.1:{port}" + path, headers=headers)
    try:
        with open_authenticated_request(request, timeout=timeout) as response:
            raw = response.read(STREAM_CHUNK_READ_MAX_BYTES + 1)
            value = json.loads(raw) if len(raw) <= STREAM_CHUNK_READ_MAX_BYTES else {}
            return response.status, value if isinstance(value, dict) else {}
    except urllib.error.HTTPError as error:
        with error:
            return error.code, {}
    except (OSError, UnicodeError, ValueError, HTTPException):
        return 0, {}
