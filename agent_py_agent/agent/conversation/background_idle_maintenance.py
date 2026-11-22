"""沿现有 owner 维护轮次和规范会话库，推进一页后台身份闲置核验。"""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from ..runtime_errors import RecoverableRuntimeError

_PAGE_SIZE = 8


def _idle_config_hours(config):
    from ..settings.live_switches import refresh_live_switches

    if config is None or not hasattr(config, "background_agent_idle_retire_hours"):
        return 0
    if getattr(config, "config_path", None):
        refresh_live_switches(config)
    value = config.background_agent_idle_retire_hours
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        return 0
    return value


def _idle_host(home, config):
    from ..user_space.owner_resolver import owner_identity_from_config, owner_identity_from_owner_id
    from ..user_space.runtime_paths import resolve_runtime_paths_for_agent
    from .store import ConversationStore

    same_owner = owner_identity_from_config(config) == owner_identity_from_owner_id(home.owner_id)
    # 外部 owner 使用本人的默认规范路径，不能继承 Gateway 本主的已解析路径。
    scoped_config = config if same_owner else SimpleNamespace()
    owner_root = Path(home.owner_home_dir).resolve()
    paths = resolve_runtime_paths_for_agent(scoped_config, owner_root, home).paths
    root = paths["conversation_workspace"]
    if not root.resolve().is_relative_to(owner_root):
        raise ValueError("BACKGROUND_AGENT_MAINTENANCE_OWNER_STORE_MISMATCH")
    store = ConversationStore(root, initialize=False, compact_root=home.owner_compact_dir)
    return SimpleNamespace(home_paths=home, config=config, conversation_store=store,
                           idle_subagent_workspace=paths["subagent_workspace"])


def _candidate_page(host, prior, *, commit):
    from .background_agent_quota import BackgroundAgentQuota
    from .background_agents import BackgroundAgentService

    service = BackgroundAgentService(host)
    quota = BackgroundAgentQuota(service)
    after = prior.get("after_thread")
    after = after if isinstance(after, str) else ""
    tracked, next_after, complete = quota.maintenance_active_page(after, limit=_PAGE_SIZE)
    legacy_next = None
    legacy_pending = False
    candidate_ids = list(tracked)
    if not complete:
        cursor = prior.get("legacy_cursor")
        cursor = cursor if isinstance(cursor, str) else None
        page = commit(lambda: service._index().page(limit=_PAGE_SIZE, cursor=cursor, filter_key=quota.owner_id))
        legacy_next = page["next_cursor"]
        legacy_pending = legacy_next is not None or page["coverage"] != "complete"
        candidate_ids.extend(
            row["thread_id"] for row in page["items"]
            if row.get("owner_id") == quota.owner_id and isinstance(row.get("thread_id"), str)
        )
    return tuple(dict.fromkeys(candidate_ids)), next_after, legacy_next, legacy_pending


def maintain_background_idle_page(home, config, prior, *, now, commit_transition=None):
    """只保留规范身份定位续点，逐候选交原 retire 入口复核和提交。"""
    try:
        if not _idle_config_hours(config) or not home.owner_id:
            return None
        host = _idle_host(home, config)
        if not host.conversation_store.storage.threads_dir.is_dir():
            return None
    except (OSError, ValueError, RecoverableRuntimeError) as error:
        return {**prior, "pending": False, "unavailable": type(error).__name__}

    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from .background_team_lifecycle import retire_idle_background_identity

    def commit(operation):
        return commit_transition(operation) if commit_transition is not None else operation()

    try:
        candidates, after, legacy, more = _candidate_page(host, prior, commit=commit)
        if candidates:
            budget = RetentionScanBudget.default(config)
            tasks = commit(lambda: host.conversation_store.session_tasks.refresh_list_index(budget=budget))
            if tasks["coverage"] != "complete":
                return {**prior, "pending": True, "task_projection": tasks}
    except (OSError, sqlite3.Error, ValueError, RecoverableRuntimeError) as error:
        return {**prior, "pending": False, "unavailable": type(error).__name__}

    retired = unavailable = 0
    for identifier in candidates:
        def attempt(identifier=identifier):
            return retire_idle_background_identity(host, identifier, now=now)

        try:
            retired += bool(commit(attempt))
        except (OSError, sqlite3.Error, ValueError, RecoverableRuntimeError):
            # 坏引用只保留自己的状态。当前页的其他身份仍能经过正式核验。
            unavailable += 1
    return {"after_thread": after, "legacy_cursor": legacy, "pending": bool(after or more),
            "examined": len(candidates), "retired": retired, "unavailable": unavailable}
