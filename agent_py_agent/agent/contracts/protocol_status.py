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


BACKGROUND_CLAIM_FINISH_STATUSES = frozenset({"finished", "failed", "cancelled"})


# ── Tool execution statuses ──────────────────────────────────────────────

TOOL_STATUS_DONE = "done"
TOOL_STATUS_FAILED = "failed"
# ── Compact auto-continue statuses ───────────────────────────────────────

COMPACT_STATUS_READY_AFTER_ACTION_GUARD = "ready_after_action_guard"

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
    "COMPACT_STATUS_READY_AFTER_ACTION_GUARD",
    "GUIDANCE_TARGET_TYPES",
    "TOOL_STATUS_DONE",
    "TOOL_STATUS_FAILED",
]
