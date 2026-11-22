"""记忆候选和日记的持久枚举，供业务校验和命令选项使用。"""

PROPOSED_ACTIONS = frozenset({"add", "replace", "remove", "merge", "none"})
PROMOTION_TARGETS = frozenset(
    {"user", "long_term", "lesson", "hot", "soul", "agents", "none"}
)
CANDIDATE_STATUSES = frozenset(
    {
        "observed",
        "pending_review",
        "approved",
        "promoted",
        "rejected",
        "superseded",
        "expired",
        "withdrawn",
        "blocked_missing_evidence",
        "blocked_conflict",
    }
)
DAILY_EVENT_TYPES = frozenset(
    {
        "conversation",
        "decision",
        "task_progress",
        "tool_result",
        "lesson",
        "todo",
        "summary",
        "warning",
        "error",
    }
)
DAILY_ACTORS = frozenset({"user", "main_agent", "subagent", "tool", "system"})
