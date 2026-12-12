"""旧业务记录的结构化识别，仅用于只读历史和切代隔离。"""
from __future__ import annotations

import re

_LEGACY_TARGET = re.compile(r"thread-(?:bg|controller)-[0-9a-f]{32}\Z")
LEGACY_ASSIGNMENT_EFFECT_UNKNOWN = "BUSINESS_RETIREMENT_EFFECT_UNKNOWN"
SESSION_SPACE_KEY = "session_space.v1"


def legacy_business_thread(thread) -> bool:
    metadata = getattr(thread, "metadata", None) or {}
    return "background_agent" in metadata or metadata.get("business_controller") is True


def legacy_business_assignment(task) -> bool:
    return (
        "business_context" in task.metadata
        or "business_context_intent" in task.metadata
        or _LEGACY_TARGET.fullmatch(task.target_thread_id) is not None
    )


def business_execution_policy_scope(host) -> dict:
    """把旧执行范围送入授权拒绝，避免丢弃快照后落入普通 owner 工具授权。"""
    current = getattr(host, "_current_run_params", None)
    context = getattr(current, "business_context", None)
    return {"business_context": context} if context is not None else {}
