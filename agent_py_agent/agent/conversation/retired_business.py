"""旧业务记录的结构化识别，仅用于只读历史和切代隔离。"""
from __future__ import annotations

import re

_LEGACY_TARGET = re.compile(r"thread-(?:bg|controller)-[0-9a-f]{32}\Z")
SESSION_SPACE_KEY = "session_space.v1"


def legacy_business_thread(thread) -> bool:
    metadata = thread.metadata
    return "background_agent" in metadata or metadata.get("business_controller") is True


def legacy_business_assignment(task) -> bool:
    return (
        "business_context" in task.metadata
        or "business_context_intent" in task.metadata
        or _LEGACY_TARGET.fullmatch(task.target_thread_id) is not None
    )
