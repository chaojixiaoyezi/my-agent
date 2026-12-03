# LLM: 文件通道正式提交经认证HTTP，owner由宿主冻结；未确认异常保原processing，不重投、不伪outbox。
# 模块用途: 将文件消息提交Gateway并在原确认结果后写outbox，异常不代表宿主业务失败。

from __future__ import annotations

"""translates file-adapter inbox messages into gateway ask requests and outbox replies.

外部聊天工具或 TUI 可以往 adapter inbox 丢 JSON。
这个文件负责取走这些消息，转成 gateway ask，请求完成后再把回复写到 outbox。
它是外部文件协议和内部 gateway 协议之间的转换层。
普通输入经request_client共用认证HTTP交宿主准备，worker不接收客户端自填owner。
"""

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.nofollow_fs import ensure_private_dir
from .adapter_late import _record_late_pending
from .adapter_late import check_late_responses as check_late_responses
from .io import read_json_file_report, write_json_file_atomic
from .logging import _report_gateway_side_effect_error
from .paths import AdapterPaths, GatewayPaths
from .recovery import _archive_gateway_request
from .request_worker import GatewayAskParams, submit_gateway_ask, wait_for_gateway_response

if TYPE_CHECKING:
    from ..core import SimpleAgent


@dataclass(frozen=True)
class _AdapterMessageContext:

    agent: SimpleAgent
    processing_path: Path
    payload: dict
    gateway_paths_obj: GatewayPaths
    adapter_paths_obj: AdapterPaths
    timeout: float


@dataclass(frozen=True)
class _AdapterTimeoutContext:

    request_id: str
    payload: dict
    request_path: Path
    started_at: float
    timeout: float


@dataclass(frozen=True)
class ProcessFileAdapterOptions:
    gateway_paths_obj: GatewayPaths
    adapter_paths_obj: AdapterPaths
    timeout: float
    limit: int = 20


def _process_single_adapter_message(
    context: _AdapterMessageContext,
) -> bool:
    agent = context.agent
    processing_path = context.processing_path
    payload = context.payload
    adapter_paths_obj = context.adapter_paths_obj
    message_id = _adapter_message_id(payload, processing_path)
    prompt = _adapter_message_prompt(payload)
    output_path = _adapter_output_path(adapter_paths_obj, message_id)
    started_at = time.time()
    if not prompt:
        write_json_file_atomic(output_path, _empty_prompt_adapter_response(message_id, payload, processing_path, started_at))
        _archive_adapter_message(processing_path, adapter_paths_obj.failed)
        return True
    request_id, request_path, gateway_response = _submit_adapter_gateway_request(
        agent, context.gateway_paths_obj, payload, prompt
    )
    response = wait_for_gateway_response(context.gateway_paths_obj, request_id, context.timeout)
    if not response:
        response = _timeout_adapter_gateway_response(
            _AdapterTimeoutContext(request_id, payload, request_path, started_at, context.timeout)
        )
        _record_late_pending(adapter_paths_obj, request_id, context.timeout)
    adapter_response = _build_adapter_outbox_response(
        {
            "message_id": message_id,
            "payload": payload,
            "processing_path": processing_path,
            "request_id": request_id,
            "request_path": request_path,
            "gateway_response": gateway_response,
            "response": response,
            "started_at": started_at,
        }
    )
    write_json_file_atomic(output_path, adapter_response)
    _archive_adapter_message(
        processing_path,
        adapter_paths_obj.done if adapter_response["ok"] else adapter_paths_obj.failed,
    )
    return True


def _empty_prompt_adapter_response(message_id: str, payload: dict, processing_path: Path, started_at: float) -> dict:
    return {
        "id": message_id,
        "ok": False,
        "status": "failed",
        "error_code": "ADAPTER_EMPTY_PROMPT",
        "error": "adapter message 缺少 prompt/text/message/content 字段。",
        "created_at": payload.get("created_at", 0),
        "started_at": started_at,
        "ended_at": time.time(),
        "source_file": str(processing_path),
    }


def _message_load_error_adapter_response(
    message_id: str,
    processing_path: Path,
    load_error: dict,
    started_at: float,
) -> dict:
    return {
        "id": message_id,
        "ok": False,
        "status": "failed",
        "error_code": "ADAPTER_MESSAGE_LOAD_ERROR",
        "error": "adapter message 文件读取失败，未作为用户空消息处理。",
        "created_at": 0,
        "started_at": started_at,
        "ended_at": time.time(),
        "source_file": str(processing_path),
        "message_load_error": load_error,
    }


# LLM: 文件通道读出的普通输入也经原认证HTTP，owner/准入在宿主；未知运输结果只观察同ID，不补写队列。
# 函数用途: 把原文件消息选项提交给Gateway，不自行执行业务或构造宿主owner。
def _submit_adapter_gateway_request(
    agent: SimpleAgent,
    gateway_paths_obj: GatewayPaths,
    payload: dict,
    prompt: str,
) -> tuple[str, Path, Path]:
    from functools import partial

    from .request_http_client import post_gateway_ask

    return submit_gateway_ask(
        gateway_paths_obj,
        params=GatewayAskParams(
            prompt=prompt,
            inject=[str(item) for item in payload.get("inject", [])],
            prompt_files=[str(item) for item in payload.get("prompt_files", [])],
            save=not bool(payload.get("no_save", False)),
            include_prompt=bool(payload.get("include_prompt", False)),
            agent=agent,
        ),
        submit_request=partial(post_gateway_ask, agent),
    )


def _timeout_adapter_gateway_response(context: _AdapterTimeoutContext) -> dict:
    return {
        "id": context.request_id,
        "kind": "ask",
        "ok": False,
        "status": "timeout",
        "error_code": "GATEWAY_TIMEOUT",
        "error": f"timeout after {context.timeout}s",
        "created_at": context.payload.get("created_at", 0),
        "started_at": context.started_at,
        "ended_at": time.time(),
        "response": "",
        "request_file": str(context.request_path),
    }


def _build_adapter_outbox_response(context: dict) -> dict:
    message_id = context["message_id"]
    payload = context["payload"]
    response = context["response"]
    return {
        "adapter_message_id": message_id,
        "conversation_id": payload.get("conversation_id", ""),
        "user": payload.get("user", ""),
        "gateway_request_id": context["request_id"],
        "gateway_request_file": str(context["request_path"]),
        "gateway_response_file": str(context["gateway_response"]),
        "source_file": str(context["processing_path"]),
        "ok": bool(response.get("ok", False)),
        "status": response.get("status", "unknown"),
        "error_code": response.get("error_code", ""),
        "response": response.get("response", ""),
        "error": response.get("error", ""),
        "user_error": response.get("user_error", ""),
        "payload": response,
        "created_at": payload.get("created_at", 0),
        "started_at": context["started_at"],
        "ended_at": time.time(),
    }


def process_file_adapter_once(
    agent: SimpleAgent,
    *,
    params: ProcessFileAdapterOptions | None = None,
    gateway_paths_obj: GatewayPaths,
    adapter_paths_obj: AdapterPaths,
    timeout: float,
    limit: int = 20,
) -> int:
    options = params or ProcessFileAdapterOptions(gateway_paths_obj, adapter_paths_obj, timeout, limit)
    _ensure_adapter_dirs(options.adapter_paths_obj)
    processed = 0
    for message_path in sorted(options.adapter_paths_obj.inbox.glob("*.json")):
        if options.limit > 0 and processed >= options.limit:
            break
        processing_path = _claim_adapter_message(message_path, options.adapter_paths_obj)
        if processing_path is None:
            continue
        _process_claimed_adapter_message(agent, options, processing_path)
        processed += 1
    return processed


# LLM: adapter 五个工作目录含提示词与回复正文，属宿主私有状态区；建目录一律走统一私有原语，
#   不在这里各写一套 mkdir。原语逐级建缺失段、每级 0700，已存在的目录一律不动（只动自己新建的东西）。
# 函数用途: 准备 adapter 的 inbox/processing/done/failed/outbox 五个目录，缺失时按 0700 建。
def _ensure_adapter_dirs(paths: AdapterPaths) -> None:
    for path in (paths.inbox, paths.processing, paths.done, paths.failed, paths.outbox):
        ensure_private_dir(path)


def _claim_adapter_message(message_path: Path, paths: AdapterPaths) -> Path | None:
    processing_path = paths.processing / message_path.name
    try:
        message_path.replace(processing_path)
        return processing_path
    except OSError as exc:
        _report_gateway_side_effect_error("adapter_claim_message", message_path.stem, exc)
        return None


def _process_claimed_adapter_message(
    agent: SimpleAgent,
    options: ProcessFileAdapterOptions,
    processing_path: Path,
) -> None:
    started_at = time.time()
    payload_report = read_json_file_report(processing_path, context="gateway.adapter.message.read")
    if payload_report.load_error is not None:
        message_id = processing_path.stem
        write_json_file_atomic(
            _adapter_output_path(options.adapter_paths_obj, message_id),
            _message_load_error_adapter_response(
                message_id,
                processing_path,
                payload_report.load_error,
                started_at,
            ),
        )
        _archive_adapter_message(processing_path, options.adapter_paths_obj.failed)
        return
    payload = payload_report.payload
    _process_single_adapter_message(
        _AdapterMessageContext(
            agent,
            processing_path,
            payload,
            options.gateway_paths_obj,
            options.adapter_paths_obj,
            options.timeout,
        )
    )


def _archive_adapter_message(path: Path, target_dir: Path) -> None:

    try:
        _archive_gateway_request(path, target_dir)
    except OSError as exc:
        _report_gateway_side_effect_error("archive_adapter_message", path.stem, exc)


def _adapter_message_id(payload: dict, path: Path) -> str:

    return str(payload.get("id") or payload.get("message_id") or path.stem).strip() or path.stem


def _adapter_message_prompt(payload: dict) -> str:

    for key in ("prompt", "text", "message", "content"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return ""


def _adapter_output_path(paths: AdapterPaths, message_id: str) -> Path:

    return paths.outbox / f"{message_id}.json"
