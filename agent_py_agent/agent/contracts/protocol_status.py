"""Protocol-level status constants — canonical string values for tool results,
packet statuses, and runtime states.

These replace scattered inline string literals ("ready", "failed", "done", etc.)
with a single source of truth. The values stay as plain strings because they are
wire protocol values in JSON/dict payloads; new code should reference these
constants instead of raw string literals.

Natural-language status text (e.g. "完成了", "success", model-generated summaries)
must NOT be used for state-machine decisions; only these protocol values are valid.
"""

from __future__ import annotations

from enum import StrEnum


class TaskStatus(StrEnum):
    """子代理运行的持久化和线协议状态。"""

    PLANNING = "PLANNING"
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    BLOCKED = "BLOCKED"
    PAUSED = "PAUSED"
    ABANDONED = "ABANDONED"
    CANCELLED = "CANCELLED"
    TAKEN_OVER = "TAKEN_OVER"
    DONE = "DONE"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    CHANNEL_ERROR = "CHANNEL_ERROR"


SUBAGENT_TASK_STATUSES = frozenset(status.value for status in TaskStatus)
SUBAGENT_HANDLED_TERMINAL_STATUSES = frozenset({
    TaskStatus.ABANDONED.value, TaskStatus.CANCELLED.value, TaskStatus.TAKEN_OVER.value,
})
SUBAGENT_FAILED_RESULT_STATUSES = frozenset({
    TaskStatus.FAILED.value, TaskStatus.CHANNEL_ERROR.value, TaskStatus.TIMEOUT.value,
})
# 成功或已处置的运行关闭恢复。失败是否可同 run 恢复，仍由执行证明和恢复规则判定。
SUBAGENT_RECOVERY_CLOSED_STATUSES = SUBAGENT_HANDLED_TERMINAL_STATUSES | {TaskStatus.DONE.value}
SUBAGENT_TERMINAL_STATUSES = SUBAGENT_RECOVERY_CLOSED_STATUSES | SUBAGENT_FAILED_RESULT_STATUSES
# BLOCKED 可以结束当前执行轮次，仍可由授权或恢复接续，也继续占用原 run 的控制范围。
SUBAGENT_ENDED_STATUSES = SUBAGENT_TERMINAL_STATUSES | {TaskStatus.BLOCKED.value}
SUBAGENT_DISPATCH_READY_STATUSES = frozenset({TaskStatus.PLANNING.value, TaskStatus.PENDING.value})
SUBAGENT_REUSABLE_STATUSES = SUBAGENT_DISPATCH_READY_STATUSES | {
    TaskStatus.RUNNING.value, TaskStatus.DONE.value, TaskStatus.BLOCKED.value, TaskStatus.PAUSED.value,
}


# ── Tool execution statuses ──────────────────────────────────────────────

TOOL_STATUS_DONE = "done"
TOOL_STATUS_FAILED = "failed"
TOOL_STATUS_RUNNING = "running"
TOOL_STATUS_PENDING = "pending"
TOOL_STATUS_TIMEOUT = "timeout"

TOOL_TERMINAL_STATUSES = frozenset({TOOL_STATUS_DONE, TOOL_STATUS_FAILED, TOOL_STATUS_TIMEOUT})


def is_tool_terminal(status: str) -> bool:
    """True when a tool execution has definitively finished (success or failure)."""
    return str(status or "").strip() in TOOL_TERMINAL_STATUSES


def is_tool_failed(status: str) -> bool:
    """True when tool execution resulted in a failure."""
    return str(status or "").strip() == TOOL_STATUS_FAILED


def is_tool_done(status: str) -> bool:
    """True when tool execution completed successfully."""
    return str(status or "").strip() == TOOL_STATUS_DONE


# ── Packet / continuation statuses ───────────────────────────────────────

PACKET_STATUS_READY = "ready"
PACKET_STATUS_NOT_READY = "not_ready"
PACKET_STATUS_DELIVERY_COMPLETE = "delivery_complete"

PACKET_READY_STATUSES = frozenset({PACKET_STATUS_READY})


def is_packet_ready(status: str) -> bool:
    """True when a continue packet is ready for resumption."""
    return str(status or "").strip() in PACKET_READY_STATUSES


# ── Compact auto-continue statuses ───────────────────────────────────────

COMPACT_STATUS_READY_AFTER_ACTION_GUARD = "ready_after_action_guard"
COMPACT_STATUS_ALLOWED_TO_CONTINUE = "allowed_to_continue"


# ── Background claim statuses ────────────────────────────────────────────

CLAIM_STATUS_RUNNING = "running"
CLAIM_STATUS_FINISHED = "finished"
CLAIM_STATUS_FAILED = "failed"
CLAIM_STATUS_CANCELLED = "cancelled"

CLAIM_FINISH_STATUSES = frozenset({CLAIM_STATUS_FINISHED, CLAIM_STATUS_FAILED, CLAIM_STATUS_CANCELLED})


# ── Wake signal statuses ─────────────────────────────────────────────────

WAKE_STATUS_PENDING = "pending"
WAKE_STATUS_HANDLED = "handled"


# ── Runtime guidance ─────────────────────────────────────────────────────

GUIDANCE_TARGET_TYPES = frozenset({"agent_run", "thread", "task", "case"})


__all__ = [
    "TaskStatus",
    "SUBAGENT_DISPATCH_READY_STATUSES",
    "SUBAGENT_ENDED_STATUSES",
    "SUBAGENT_FAILED_RESULT_STATUSES",
    "SUBAGENT_HANDLED_TERMINAL_STATUSES",
    "SUBAGENT_RECOVERY_CLOSED_STATUSES",
    "SUBAGENT_REUSABLE_STATUSES",
    "SUBAGENT_TASK_STATUSES",
    "SUBAGENT_TERMINAL_STATUSES",
    "CLAIM_FINISH_STATUSES",
    "CLAIM_STATUS_CANCELLED",
    "CLAIM_STATUS_FAILED",
    "CLAIM_STATUS_FINISHED",
    "CLAIM_STATUS_RUNNING",
    "COMPACT_STATUS_ALLOWED_TO_CONTINUE",
    "COMPACT_STATUS_READY_AFTER_ACTION_GUARD",
    "GUIDANCE_TARGET_TYPES",
    "PACKET_READY_STATUSES",
    "PACKET_STATUS_DELIVERY_COMPLETE",
    "PACKET_STATUS_NOT_READY",
    "PACKET_STATUS_READY",
    "TOOL_STATUS_DONE",
    "TOOL_STATUS_FAILED",
    "TOOL_STATUS_PENDING",
    "TOOL_STATUS_RUNNING",
    "TOOL_STATUS_TIMEOUT",
    "TOOL_TERMINAL_STATUSES",
    "WAKE_STATUS_HANDLED",
    "WAKE_STATUS_PENDING",
    "is_packet_ready",
    "is_tool_done",
    "is_tool_failed",
    "is_tool_terminal",
]
