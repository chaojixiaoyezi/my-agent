
from __future__ import annotations

"""JSON payload helpers for the local status command."""

import math
import sys
import sysconfig
import time
from dataclasses import dataclass
from typing import Any

from ..agent.contracts.subagent_activity import is_recent_board_item

# 子代理看板里 goal 文本预览最多 180 字符
_SUBAGENT_GOAL_PREVIEW_CHARS = 180
# 参数减量第 3 批：status 看板展示多少条子代理不再是配置项；local_status_view 共用同一常量。
SUBAGENT_BOARD_COUNT = 5


@dataclass(frozen=True)
class GatewayStatusRequest:
    alive: bool
    gateway_state: dict
    heartbeat: dict
    stale_seconds: float
    now: float


def resolve_gateway_status(request: GatewayStatusRequest) -> tuple[str, float]:
    try:
        heartbeat_at = float(request.heartbeat.get("updated_at", 0) or 0)
    except (ValueError, TypeError, OverflowError):
        heartbeat_at = 0
    if not math.isfinite(heartbeat_at):
        heartbeat_at = 0
    heartbeat_age = request.now - heartbeat_at if heartbeat_at else 0
    state_status = request.gateway_state.get("status", "stopped")
    gateway_status = "stopped" if not request.alive and state_status == "running" else state_status
    if gateway_status == "running" and request.alive and heartbeat_at and heartbeat_age > request.stale_seconds:
        gateway_status = "stale"
    return gateway_status, heartbeat_age


@dataclass
class StatusPayloadContext:
    agent: Any
    paths: Any
    local_stats: dict
    board: Any
    timeline: list
    pid: int | None
    alive: bool
    gateway_status: str
    heartbeat_age: float
    active_work_summary: Any
    request_counts: dict
    archive_request_counts: dict | None = None
    gateway_state_load_error: dict | None = None
    gateway_heartbeat_load_error: dict | None = None
    unidentified_stale_attempts: int = 0
    surviving_background_sessions: int = 0
    http_capacity: dict | None = None


# LLM: Build the CLI status snapshot; read this interpreter's live GIL state on every call.
# 函数用途: 汇总状态，并区分解释器是否支持自由线程与此刻是否实际开启 GIL。
def build_status_payload(ctx: StatusPayloadContext) -> dict:
    from .local_delivery_status import host_discard_status

    return {
        "host_delivery_discards": host_discard_status(ctx.agent, ctx.paths.root),
        "agent_name": ctx.agent.config.agent_name,
        "workspace_root": str(ctx.agent.root),
        "interpreter": {
            "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)(),
            "free_threaded_build": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
        },
        "gateway": _gateway_payload(ctx),
        "local_store": ctx.local_stats,
        "subagents": _subagents_payload(ctx),
        "active_work": _active_work_payload(ctx.active_work_summary),
        "timeline": [item.__dict__ for item in ctx.timeline],
    }


def _gateway_payload(ctx: StatusPayloadContext) -> dict:
    payload = {
        "status": ctx.gateway_status,
        "pid": ctx.pid,
        "alive": ctx.alive,
        "heartbeat_age_seconds": round(ctx.heartbeat_age, 1) if ctx.heartbeat_age else 0,
        "request_counts": ctx.request_counts,
        "archive_request_counts": ctx.archive_request_counts or {},
        "workspace": str(ctx.paths.root),
        "unidentified_stale_attempts": int(ctx.unidentified_stale_attempts or 0),
        "surviving_background_sessions": int(ctx.surviving_background_sessions or 0),
    }
    if ctx.gateway_state_load_error:
        payload["state_load_error"] = ctx.gateway_state_load_error
    if ctx.gateway_heartbeat_load_error:
        payload["heartbeat_load_error"] = ctx.gateway_heartbeat_load_error
    if isinstance(ctx.http_capacity, dict):
        payload["http_capacity"] = ctx.http_capacity
    return payload


def _active_work_payload(active_work_summary: Any) -> dict | None:
    if not active_work_summary:
        return None
    payload = {
        "gateway_alive": active_work_summary.gateway_alive,
        "active_task_count": active_work_summary.active_task_count,
        "stale_request_count": active_work_summary.stale_request_count,
        "recent_tasks": active_work_summary.recent_tasks,
    }
    errors = list(getattr(active_work_summary, "detection_errors", []) or [])
    if errors:
        payload["detection_errors"] = errors
    return payload


def _subagents_payload(ctx: StatusPayloadContext) -> dict:
    hot = _current_hot_items(ctx.board.hot_list, now=time.time())
    recent = list(ctx.board.recent[: SUBAGENT_BOARD_COUNT])
    return {
        "summary": ctx.board.summary,
        "current_summary": _status_items_summary([*hot, *recent]),
        "hot_count": len(hot),
        "historical_hot_count": max(0, len(ctx.board.hot_list) - len(hot)),
        "recent_count": len(ctx.board.recent),
        "hot": [_board_item_payload(item) for item in hot[: SUBAGENT_BOARD_COUNT]],
        "recent": [_board_item_payload(item) for item in recent],
        "shared_progress": getattr(ctx.board, "shared_progress", []),
    }


def _current_hot_items(items: list[Any], *, now: float) -> list[Any]:
    return [item for item in items if is_recent_board_item(item, now=now)]


def _status_items_summary(items: list[Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {"visible_total": len(items), "by_status": {}}
    by_status: dict[str, int] = summary["by_status"]
    for item in items:
        status = str(getattr(item, "status", "") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
    return summary


def _board_item_payload(item: Any) -> dict[str, Any]:
    goal = str(getattr(item, "goal", "") or "")
    payload: dict[str, Any] = {
        "id": str(getattr(item, "id", "") or ""),
        "agent_name": str(getattr(item, "agent_name", "") or ""),
        "status": str(getattr(item, "status", "") or ""),
        "verification_status": str(getattr(item, "verification_status", "") or ""),
        "channel_status": str(getattr(item, "channel_status", "") or ""),
        "role": str(getattr(item, "role", "") or ""),
        "depth": _int_attr(item, "depth"),
        "owner": str(getattr(item, "owner", "") or ""),
        "final_owner": str(getattr(item, "final_owner", "") or ""),
        "parent_id": str(getattr(item, "parent_id", "") or ""),
        "root_id": str(getattr(item, "root_id", "") or ""),
        "goal": _goal_preview(goal),
        "goal_truncated": len(goal.replace("\n", " ").strip()) > _SUBAGENT_GOAL_PREVIEW_CHARS,
        "progress": _float_attr(item, "progress"),
        "created_at": _float_attr(item, "created_at"),
        "updated_at": _float_attr(item, "updated_at"),
        "heartbeat_at": _float_attr(item, "heartbeat_at"),
        "running_seconds": _float_attr(item, "running_seconds"),
        "seconds_since_progress": _float_attr(item, "seconds_since_progress"),
        "evidence_count": _int_attr(item, "evidence_count"),
        "open_request_count": _int_attr(item, "open_request_count"),
        "open_gap_count": _int_attr(item, "open_gap_count"),
        "blocker_count": _int_attr(item, "blocker_count"),
        "finding_count": _int_attr(item, "finding_count"),
        "child_count": _int_attr(item, "child_count"),
        "risk_flags": _string_list(getattr(item, "risk_flags", []), limit=8),
        "artifact_refs": _string_list(getattr(item, "artifact_refs", []), limit=3),
        "evidence_refs": _string_list(getattr(item, "evidence_refs", []), limit=3),
    }
    return payload


def _goal_preview(value: object) -> str:
    text = str(value or "").replace("\n", " ").strip()
    if len(text) <= _SUBAGENT_GOAL_PREVIEW_CHARS:
        return text
    return text[:_SUBAGENT_GOAL_PREVIEW_CHARS].rstrip() + "..."


def _int_attr(item: Any, name: str) -> int:
    try:
        return int(getattr(item, name, 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _float_attr(item: Any, name: str) -> float:
    try:
        return float(getattr(item, name, 0.0) or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _string_list(values: object, *, limit: int) -> list[str]:
    if not isinstance(values, list | tuple | set):
        return []
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text:
            result.append(text)
        if len(result) >= limit:
            break
    return result


# LLM: Suggestions may expose observation and repair commands, but child execution stays host-owned.
# 函数用途: 根据本地健康事实给普通用户可执行建议，不要求用户手动催跑子代理。
def build_status_suggestions(payload: dict) -> list[str]:

    suggestions: list[str] = []
    gateway = payload["gateway"]
    counts = gateway["request_counts"]
    archive_counts = gateway.get("archive_request_counts", {})
    local_store = payload["local_store"]
    hot_count = int(payload["subagents"]["hot_count"])
    if gateway["status"] == "stopped" and (counts.get("pending", 0) or counts.get("processing", 0)):
        suggestions.append("gateway 停止但队列里还有请求：运行 `my-agent gateway start`。")
    elif gateway["status"] == "stopped":
        suggestions.append("需要后台值班时运行 `my-agent gateway start`，或直接执行 `my-agent`。")
    if gateway["status"] == "stale":
        suggestions.append("gateway heartbeat 已过期：运行 `my-agent gateway restart --force`。")
    if archive_counts.get("failed", counts.get("failed", 0)):
        suggestions.append("gateway failed 队列非空：运行 `my-agent gateway logs` 和 `my-agent timeline --source-type gateway_request` 排查。")
    coverage = payload.get("coverage", {})
    if local_store["record_count"] == 0 and (
        any(counts.values()) or any(archive_counts.values()) or payload["subagents"].get("summary", {}).get("total")
    ):
        suggestions.append("LocalStore 为空但已有文件事实源：运行 `my-agent local-rebuild`。")
    if hot_count:
        suggestions.append("存在红灯 subagent：运行 `my-agent subagents-due-check` 查看事实；启动和可恢复重试由系统自动处理。")
    if not payload["timeline"] and local_store["record_count"] and "timeline" not in coverage:
        suggestions.append("LocalStore 有记录但 timeline 为空：运行 `my-agent local-rebuild --reset` 从文件事实源重建事件索引。")
    return suggestions
