
from __future__ import annotations

"""human-readable status rendering helpers for local CLI commands."""

import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..agent.contracts.subagent_activity import is_recent_board_item
from .common import format_local_time
from .local_status_payload import SUBAGENT_BOARD_COUNT

_STATUS_GOAL_PREVIEW_CHARS = 160


def _format_takeover_view_section(panels: list[dict]) -> None:
    from .shared_progress import format_takeover_view_lines

    print("Takeover View")
    for line in format_takeover_view_lines(panels):
        print(line)


@dataclass
class StatusPrintContext:
    agent: Any
    paths: Any
    local_stats: dict
    board: Any
    timeline: list
    gateway_status: str
    pid: int | None
    alive: bool
    heartbeat_age: float
    active_work_summary: Any
    request_counts: dict
    archive_request_counts: dict
    suggested_actions: list
    gateway_state_load_error: dict | None = None
    gateway_heartbeat_load_error: dict | None = None
    unidentified_stale_attempts: int = 0
    surviving_background_sessions: int = 0
    gateway_build_identity: dict | None = None
    coverage: dict = field(default_factory=dict)


@dataclass
class _GatewaySectionRequest:
    status: str
    pid: int | None
    alive: bool
    heartbeat_age: float
    paths: Any
    state_load_error: dict | None = None
    heartbeat_load_error: dict | None = None
    unidentified_stale_attempts: int = 0
    surviving_background_sessions: int = 0


def print_status_human(ctx: StatusPrintContext):
    agent = ctx.agent
    print("MY-AGENT STATUS")
    print(f"agent={agent.config.agent_name}")
    print(f"workspace={agent.root}")
    print("")
    _format_gateway_section(
        _GatewaySectionRequest(
            ctx.gateway_status,
            ctx.pid,
            ctx.alive,
            ctx.heartbeat_age,
            ctx.paths,
            ctx.gateway_state_load_error,
            ctx.gateway_heartbeat_load_error,
            ctx.unidentified_stale_attempts,
            ctx.surviving_background_sessions,
        ),
        ctx.request_counts,
        ctx.archive_request_counts,
    )
    if ctx.gateway_build_identity is not None:
        print('- build_identity=' + json.dumps(ctx.gateway_build_identity, ensure_ascii=False, sort_keys=True))
    print("")
    print("Local Store")
    stats = ctx.local_stats
    records, events, fts = (stats[key] if stats[key] is not None else "未知"
                            for key in ("record_count", "event_count", "fts5_enabled"))
    print(f"- records={records} events={events} fts5={fts}")
    print(f"- db={ctx.local_stats['db_path']}")
    print("")
    if "active_work" in ctx.coverage:
        print("进行中任务")
        print("- 状态不可用")
    else:
        _format_active_work_block(ctx.active_work_summary)
    print("")
    if ctx.coverage.get("subagents", {}).get("status") == "unavailable":
        print("Subagents")
        print("- 状态不可用")
    else:
        _format_subagents_section(ctx.board, SUBAGENT_BOARD_COUNT)
    print("")
    if "shared_progress" in ctx.coverage:
        print("Shared Progress")
        print("- 状态不可用")
        print("")
        print("Takeover View")
        print("- 状态不可用")
    else:
        _format_shared_progress_section(getattr(ctx.board, "shared_progress", []))
        print("")
        _format_takeover_view_section(getattr(ctx.board, "shared_progress", []))
    print("")
    if ctx.coverage.get("timeline", {}).get("status") == "unavailable":
        print("Timeline")
        print("- 状态不可用")
    else:
        _format_timeline(ctx.timeline)
    print("")
    _format_suggested_actions(ctx.suggested_actions)
    if ctx.coverage:
        print("")
        print("快照覆盖")
        for section, detail in sorted(ctx.coverage.items()):
            print(f"- {section}=" + json.dumps(detail, ensure_ascii=False, sort_keys=True))


def _format_gateway_section(request: _GatewaySectionRequest, request_counts: dict, archive_request_counts: dict) -> None:
    print("Gateway")
    print(f"- status={request.status} pid={request.pid if request.pid else '-'} alive={request.alive}")
    if request.heartbeat_age:
        print(f"- heartbeat_age_seconds={request.heartbeat_age:.1f}")
    if request.state_load_error:
        print("- state_load_error=" + json.dumps(request.state_load_error, ensure_ascii=False, sort_keys=True))
    if request.heartbeat_load_error:
        print("- heartbeat_load_error=" + json.dumps(request.heartbeat_load_error, ensure_ascii=False, sort_keys=True))
    if request.unidentified_stale_attempts:
        # 无身份悬挂运行轮不自动结清（多运行版本共用 owner 库），这里只提醒并指出显式命令。
        print(
            f"- unidentified_stale_attempts={request.unidentified_stale_attempts}"
            "（无进程身份的悬挂运行轮，不自动结清；查看/结清: my-agent runtime-stale-attempts [--settle]）"
        )
    if request.surviving_background_sessions and not request.alive:
        # 受管后台进程按设计跨 Gateway 存活；停机时记下的数量提醒用户它们还在跑，停止要走显式控制。
        print(
            f"- background_sessions_after_stop={request.surviving_background_sessions}"
            "（Gateway 停机时仍在运行的后台进程会话；用 TUI /stop 或 background_process list/stop 查看与停止）"
        )
    print("- requests=" + json.dumps(request_counts, ensure_ascii=False, sort_keys=True))
    if archive_request_counts:
        print("- archive_requests=" + json.dumps(archive_request_counts, ensure_ascii=False, sort_keys=True))
    print(f"- workspace={request.paths.root}")


def _format_active_work_block(active_work_summary) -> None:
    if active_work_summary:
        _format_active_work(active_work_summary)
        return
    print("进行中任务")
    print("- 暂无")


# LLM: Active-work rendering reports automatic progress and must not advertise manual dispatch.
# 函数用途: 展示进行中任务，并告诉用户可以补充要求或中断而无需手动推进。
def _format_active_work(active_work_summary) -> None:
    from ..agent.startup_recovery import format_active_work_summary

    print("进行中任务")
    for line in format_active_work_summary(active_work_summary).splitlines():
        print(f"- {line}")
    if active_work_summary.active_task_count > 0:
        print("- 系统会自动推进；你可以在 TUI 继续发补充要求，或中断不再需要的任务")


def _format_subagents_section(board, limit: int) -> None:
    now = time.time()
    hot = [item for item in board.hot_list if is_recent_board_item(item, now=now)]
    print("Subagents")
    historical_hot = max(0, len(board.hot_list) - len(hot))
    if hot:
        print("- current_summary=" + json.dumps(_visible_subagent_summary([*hot, *board.recent[:limit]]), ensure_ascii=False, sort_keys=True))
        print("- history_summary=" + json.dumps(board.summary, ensure_ascii=False, sort_keys=True))
        print(f"- hot={len(hot)} historical_hot={historical_hot}")
        for item in hot[: limit]:
            risks = getattr(item, "risk_flags", [])
            flags = ",".join(str(risk) for risk in risks) if isinstance(risks, list) and risks else "ok"
            print(f"  - {item.id} {item.status}/{item.verification_status} flags={flags} :: {_status_preview(item.goal)}")
    else:
        print("- current_summary=" + json.dumps(_visible_subagent_summary(board.recent[:limit]), ensure_ascii=False, sort_keys=True))
        print("- history_summary=" + json.dumps(board.summary, ensure_ascii=False, sort_keys=True))
        print(f"- hot=0 historical_hot={historical_hot}")
    if board.recent:
        print("- recent:")
        for item in board.recent[: limit]:
            print(f"  - {item.id} {item.status}/{item.verification_status} :: {_status_preview(item.goal)}")


def _format_shared_progress_section(panels: list[dict]) -> None:
    from .shared_progress import format_shared_progress_lines

    print("Shared Progress")
    for line in format_shared_progress_lines(panels):
        print(line)


def _format_timeline(timeline) -> None:
    print("Timeline")
    if not timeline:
        print("- 暂无事件")
    for item in timeline:
        source = f"{item.source_type}/{item.source_id}".strip("/")
        try:
            created_at = format_local_time(item.created_at)
        except (OverflowError, OSError, ValueError):
            created_at = "-"
        print(f"- {created_at} {item.event_type} {source} :: {item.title}")


def _format_suggested_actions(suggested_actions: list) -> None:
    print("Suggested Actions")
    if suggested_actions:
        for item in suggested_actions:
            print(f"- {item}")
        return
    print("- 暂无，当前没有明显需要立刻处理的事项。")


def _status_preview(value: object) -> str:
    text = str(value or "").replace("\n", " ").strip()
    if len(text) <= _STATUS_GOAL_PREVIEW_CHARS:
        return text
    return text[:_STATUS_GOAL_PREVIEW_CHARS].rstrip() + "..."


def _visible_subagent_summary(items: list) -> dict:
    by_status: dict[str, int] = {}
    for item in items:
        status = str(getattr(item, "status", "") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
    return {"visible_total": len(items), "by_status": by_status}
