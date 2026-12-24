# 模块用途: 维护 Gateway 请求的检索投影，索引故障保留独立诊断。

from __future__ import annotations

"""Projects Gateway request payloads into LocalStore for search.

文件队列是 gateway 的事实源，LocalStore 是方便搜索和排查的索引。
请求和响应进入检索投影，索引失败会报告，但不会弄坏主请求。
side-effect 错误统一输出 runtime_error_report JSON。
"""

import json
import queue
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.derived_record_facts import derived_notification_pending, derived_terminal_expired
from ..local_storage.diagnostics import local_store_stage
from ..local_storage.records import (
    DERIVED_RECORD_TTL_SECONDS,
    LocalRecordInput,
    LocalRecordLogInput,
)
from ..local_storage.waiting_rows import hold
from ..runtime_errors import runtime_error_report

if TYPE_CHECKING:
    from ..core import SimpleAgent


@dataclass(frozen=True)
class _GatewayPayloadRenderContext:

    payload: dict
    request_id: str
    kind: str
    status: str
    request_path: Path | None
    response_path: Path | None


@dataclass(frozen=True)
class GatewayIndexPayloadOptions:
    request_path: Path | None = None
    response_path: Path | None = None
    event_type: str = "gateway_request_rebuilt"


@dataclass(frozen=True)
class GatewayPayloadLogParams:
    event_type: str
    request_path: Path | None = None
    response_path: Path | None = None


# LLM: 检索库只是投影：规范会话正文和请求终态都在别处。一问一答合成一笔，答完时排进本人运行库的队里，攒够一组才写检索库
#   （local_storage/waiting_rows.py），谁来查都先收队里的；要动用工具的回合可能跑很久，第一个工具开始时先排一次，
#   别的会话随即搜得到这个问题。进程中途被杀，没排进去的行由接着做这个请求的那一次补上。
#   几个工具同时开始会同时来写，所以用队列，每行只被取走一次。写失败照原来的办法报告，不抛给回合。
class RequestIndexRows:
    """一次请求要写进检索库的行：先攒着，合成一笔写。"""

    def __init__(self, agent: SimpleAgent, request_id: str) -> None:
        self._agent, self._request_id = agent, request_id
        self._rows: queue.SimpleQueue[LocalRecordInput | LocalRecordLogInput] = queue.SimpleQueue()

    def add(self, row: LocalRecordInput | LocalRecordLogInput) -> None:
        self._rows.put(row)

    def write(self, row: LocalRecordInput | LocalRecordLogInput | None = None) -> None:
        if row is not None:
            self._rows.put(row)
        batch = []
        while not self._rows.empty():
            try:
                batch.append(self._rows.get_nowait())
            except queue.Empty:  # absent: 另一个工具线程刚取走最后一行，由它写
                break
        if not batch:
            return
        try:
            if not hold(self._agent.local_store, batch):
                self._agent.local_store.upsert_records(batch)
        except Exception as exc:
            _report_gateway_side_effect_error("request_index_rows", self._request_id, exc)


def log_gateway_payload(
    agent: SimpleAgent,
    payload: dict,
    *,
    params: GatewayPayloadLogParams | None = None,
    event_type: str,
    request_path: Path | None = None,
    response_path: Path | None = None,
    write: Callable[[LocalRecordLogInput], None] | None = None,
) -> None:
    log_params = params or GatewayPayloadLogParams(event_type, request_path, response_path)
    request_id = str(payload.get("id") or "")
    if not request_id:
        return
    try:
        status = str(payload.get("status") or "queued")
        kind = str(payload.get("kind") or "unknown")
        with local_store_stage("gateway_audit_render_ms"):
            context = _GatewayPayloadRenderContext(
                payload, request_id, kind, status, log_params.request_path, log_params.response_path
            )
            content = _gateway_payload_content(context)
            metadata = _gateway_payload_metadata(context)
        fields = dict(
            source_type="gateway_request",
            source_id=request_id,
            title=f"Gateway {kind} {status} {request_id}",
            content=content,
            metadata=metadata,
            event_type=log_params.event_type,
        )
        if write is None:
            agent.local_store.log_record(**fields)
        else:
            write(LocalRecordLogInput(**fields))
    except Exception as exc:
        _report_gateway_side_effect_error("log_gateway_payload", request_id, exc)


# 计时、用量和租约在请求自己的记录里都有，检索时读的也是那份原件；抄进检索正文，每个问题要多写十几页检索库。
_MEASURED_GROUPS = frozenset({"stages_ms", "model_usage_breakdown", "model_call_status_counts"})
_MEASURED_PREFIXES = (
    "model_", "lease_", "provider_http_", "memory_resume_context_", "physical_model_", "logical_model_",
)
_MEASURED_SUFFIXES = ("_ms", "_token_estimate")
_HEADER_KEYS = frozenset({
    "id", "kind", "status", "ok", "backend", "tool_rounds", "prompt", "response", "error_code", "error",
})


# 函数用途: 检索正文下半部分的字段：去掉上半部分已经写过的和只是计量的，其余原样保留。
def _searched_payload(payload: dict) -> dict:
    kept = {
        key: value for key, value in payload.items()
        if key not in _HEADER_KEYS and key not in _MEASURED_GROUPS and not (
            isinstance(value, (int, float)) and (key.startswith(_MEASURED_PREFIXES) or key.endswith(_MEASURED_SUFFIXES)))
    }
    delivery = kept.get("channel_delivery")
    if isinstance(delivery, dict) and delivery.get("content") == payload.get("response"):
        kept["channel_delivery"] = {key: value for key, value in delivery.items() if key != "content"}
    return kept


def _gateway_payload_content(context: _GatewayPayloadRenderContext) -> str:
    payload = context.payload
    return "\n".join(
        [
            "# Gateway Request",
            f"id: {context.request_id}",
            f"kind: {context.kind}",
            f"status: {context.status}",
            f"ok: {payload.get('ok', '')}",
            f"backend: {payload.get('backend', '')}",
            f"tool_rounds: {payload.get('tool_rounds', '')}",
            f"prompt: {payload.get('prompt', '')}",
            f"response: {payload.get('response', '')}",
            f"error_code: {payload.get('error_code', '')}",
            f"error: {payload.get('error', '')}",
            f"request_file: {context.request_path or payload.get('request_file', '')}",
            f"response_file: {context.response_path or ''}",
            "",
            "## Payload",
            json.dumps(_searched_payload(payload), ensure_ascii=False, sort_keys=True),
        ]
    )


# LLM: Gateway metadata is a searchable projection, not a second task authority. Preserve only
# the host-authored request/thread/task/path tuple so session_search can point back to canonical files.
# 函数用途: 生成 Gateway 历史索引元数据，并保留后续续作所需的精确任务目录引用。
def _gateway_payload_metadata(context: _GatewayPayloadRenderContext) -> dict:
    payload = context.payload
    metadata = {
        "request_id": context.request_id,
        "kind": context.kind,
        "status": context.status,
        "ok": bool(payload.get("ok", False)),
        "backend": str(payload.get("backend", "")),
        "tool_rounds": int(payload.get("tool_rounds", 0) or 0),
        "error_code": str(payload.get("error_code", "")),
        "created_at": float(payload.get("created_at", 0) or 0),
        "started_at": float(payload.get("started_at", 0) or 0),
        "ended_at": float(payload.get("ended_at", 0) or 0),
        "request_path": str(context.request_path or payload.get("request_file", "")),
        "response_path": str(context.response_path or ""),
    }
    if isinstance(turn_phase := payload.get("turn_phase"), str):
        metadata["turn_phase"] = turn_phase
        if "completed_at" in payload:
            metadata["completed_at"] = payload["completed_at"]
        if derived_notification_pending(payload):
            metadata["completion_notice_pending"] = True
    conversation_runtime = _gateway_conversation_runtime(
        payload,
        request_id=context.request_id,
    )
    if conversation_runtime:
        metadata["conversation_runtime"] = conversation_runtime
    return metadata


# LLM: Do not infer task identity from prompt/response text or legacy filenames. The Gateway
# request is the only source allowed to populate this index projection.
# 函数用途: 从 Gateway 请求载荷中筛出可供历史检索返回的结构化会话任务字段。
def _gateway_conversation_runtime(
    payload: dict,
    *,
    request_id: str,
) -> dict[str, str]:
    runtime = payload.get("conversation_runtime")
    if not isinstance(runtime, dict):
        return {}
    result = {
        key: str(runtime.get(key) or "").strip()
        for key in ("thread_id", "task_id", "task_path")
        if str(runtime.get(key) or "").strip()
    }
    if request_id:
        result["request_id"] = request_id
    return result


# LLM: 重建只更新派生索引；老于30天的可信终态不回填，不碰canonical归档或正常实时日志。
# 函数用途: 从请求或响应归档补索引，保留原时间窗而非把历史刷成今天。
def _index_gateway_payload(
    agent: SimpleAgent,
    payload: dict,
    options: GatewayIndexPayloadOptions | None = None,
) -> bool:

    options = options or GatewayIndexPayloadOptions()
    if _gateway_rebuild_expired(payload, options):
        return False
    request_path = options.request_path
    response_path = options.response_path
    event_type = options.event_type
    request_id = str(payload.get("id") or (request_path.stem if request_path else "")).strip()
    if not request_id:
        return False
    log_gateway_payload(
        agent,
        {
            **payload,
            "id": request_id,
            "kind": str(payload.get("kind") or "ask"),
            "status": str(payload.get("status") or "rebuilt"),
            "ok": bool(payload.get("ok", False)),
        },
        event_type=event_type,
        request_path=request_path,
        response_path=response_path,
    )
    return True


# LLM: 仅重建/归档入口检查TTL；时间未知或状态未结束继续保留，mtime不能覆盖有效载荷时间。
# 函数用途: 阻止30天外的请求全文在重建时重新进入LocalStore。
def _gateway_rebuild_expired(payload, options):
    if options.event_type != "gateway_request_rebuilt" and not (options.request_path or options.response_path):
        return False
    from .io import gateway_record_mtime

    mtimes = []
    for path in (options.request_path, options.response_path):
        if path is None:
            continue
        try:
            mtimes.append(gateway_record_mtime(path))
        except OSError:
            continue
    return derived_terminal_expired(
        payload, time.time() - DERIVED_RECORD_TTL_SECONDS, max(mtimes, default=None), source_type="gateway_request",
    )


def _report_gateway_side_effect_error(operation: str, request_id: str, exc: Exception) -> None:
    try:
        report = runtime_error_report(exc, context=f"gateway.side_effect.{operation}")
        report["operation"] = operation
        report["request_id"] = request_id
        print(
            "[gateway-side-effect-error] "
            + json.dumps(report, ensure_ascii=False, sort_keys=True),
            file=sys.stderr,
        )
    except Exception:
        pass
