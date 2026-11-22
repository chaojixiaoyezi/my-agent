"""沿现有 owner 维护轮次和规范会话库，推进一页后台身份闲置核验。"""

from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

from ..runtime_errors import RecoverableRuntimeError

# 限制一次候选定位的页长，维护按原游标继续处理后页。
_IDLE_RETIREMENT_CANDIDATE_PAGE_MAX_ENTRIES = 8
# 每份只保存当前 owner 的有限策略来源。已在分页的证明不被新 owner 挤出。
_IDLE_POLICY_CACHE_MAX_OWNER_COUNT = 16
_POLICY_CACHE_LOCK = Lock()
_POLICY_CACHES = {}


def _policy_cache_for(host):
    from .background_idle_policy_evidence import IdlePolicyEvidenceCache

    key = host.home_paths.owner_home_dir
    now = time.monotonic()
    interval = getattr(host.config, "owner_maintenance_scan_interval_seconds", 0)
    lifetime = max(3600, 3 * interval) if type(interval) in (int, float) and math.isfinite(interval) else 3600
    with _POLICY_CACHE_LOCK:
        for owner, (_, expires) in tuple(_POLICY_CACHES.items()):
            if now >= expires:
                del _POLICY_CACHES[owner]
        prior = _POLICY_CACHES.get(key)
        if prior is None and len(_POLICY_CACHES) >= _IDLE_POLICY_CACHE_MAX_OWNER_COUNT:
            return None
        cache = prior[0] if prior is not None else IdlePolicyEvidenceCache()
        _POLICY_CACHES[key] = cache, now + lifetime
    return cache


def _release_policy_cache(home, cache=None):
    with _POLICY_CACHE_LOCK:
        prior = _POLICY_CACHES.get(home.owner_home_dir)
        if prior is not None and (cache is None or prior[0] is cache):
            del _POLICY_CACHES[home.owner_home_dir]


def _idle_config_hours(config):
    from ..settings.live_switches import read_live_background_agent_idle_retire_hours

    if config is None or not hasattr(config, "background_agent_idle_retire_hours"):
        return 0
    value = read_live_background_agent_idle_retire_hours(config)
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
    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from .background_agent_quota import BackgroundAgentQuota
    from .background_agents import BackgroundAgentService

    service = BackgroundAgentService(host)
    quota = BackgroundAgentQuota(service)
    after = prior.get("after_thread")
    after = after if isinstance(after, str) else ""
    tracked, next_after, complete = quota.maintenance_active_page(after, limit=_IDLE_RETIREMENT_CANDIDATE_PAGE_MAX_ENTRIES)
    legacy_next = None
    legacy_pending = False
    candidate_ids = list(tracked)
    if not complete:
        cursor = prior.get("legacy_cursor")
        cursor = cursor if isinstance(cursor, str) else None
        index = service._index()
        budget = RetentionScanBudget.default(host.config)
        publication = commit(lambda: index.refresh_page(budget=budget))
        page = index.page(limit=_IDLE_RETIREMENT_CANDIDATE_PAGE_MAX_ENTRIES, cursor=cursor, filter_key=quota.owner_id, projection_only=True)
        legacy_next = page["next_cursor"]
        legacy_pending = (legacy_next is not None or publication["coverage"] != "complete"
                          or page["coverage"] != "complete")
        candidate_ids.extend(
            row["thread_id"] for row in page["items"]
            if row.get("owner_id") == quota.owner_id and isinstance(row.get("thread_id"), str)
        )
    return tuple(dict.fromkeys(candidate_ids)), next_after, legacy_next, legacy_pending


def maintain_background_idle_page(home, config, prior, *, now, commit_transition=None):
    """只保留规范身份定位续点，逐候选交原 retire 入口复核和提交。"""
    try:
        if not _idle_config_hours(config) or not home.owner_id:
            _release_policy_cache(home)
            return None
        host = _idle_host(home, config)
        if not host.conversation_store.storage.threads_dir.is_dir():
            return None
    except (OSError, ValueError, RecoverableRuntimeError) as error:
        return {**prior, "pending": False, "unavailable": 1,
                "unavailable_reason": getattr(error, "error_code", type(error).__name__)}

    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from .background_team_lifecycle import retire_idle_background_identity

    def commit(operation):
        return commit_transition(operation) if commit_transition is not None else operation()

    try:
        committed_pending = prior.get("pending_thread")
        if not isinstance(committed_pending, str):
            committed_pending = ""
        if committed_pending and prior.get("candidate_page_done") is True:
            candidates, after, legacy, more = (), "", None, False
        else:
            candidates, after, legacy, more = _candidate_page(host, prior, commit=commit)
        if committed_pending:
            candidates = (committed_pending, *(identifier for identifier in candidates if identifier != committed_pending))
        if candidates:
            budget = RetentionScanBudget.default(config)
            tasks = commit(lambda: host.conversation_store.session_tasks.refresh_list_index(budget=budget))
            if tasks["coverage"] != "complete":
                return {**prior, "pending": True, "task_projection": tasks}
    except (OSError, sqlite3.Error, ValueError, RecoverableRuntimeError) as error:
        return {**prior, "pending": False, "unavailable": 1,
                "unavailable_reason": getattr(error, "error_code", type(error).__name__)}

    cache = _policy_cache_for(host) if candidates else None
    if candidates and cache is None:
        return {**prior, "pending": True, "unavailable": 1,
                "unavailable_reason": "BACKGROUND_AGENT_IDLE_POLICY_SCAN_CAPACITY"}
    host.idle_policy_evidence_cache = cache
    retired = unavailable = 0
    pending_thread = ""
    pending_reason = ""
    policy_pending = False
    try:
        for identifier in candidates:
            evidence = {}
            try:
                retired += bool(retire_idle_background_identity(
                    host, identifier, now=now, report=evidence.update, commit_transition=commit_transition,
                ))
            except (OSError, sqlite3.Error, ValueError, RecoverableRuntimeError):
                # 坏引用只保留自己的状态。当前页的其他身份仍能经过正式核验。
                unavailable += 1
            if evidence.get("scan_pending") is True:
                reason = evidence.get("reason", "")
                policy_pending |= reason == "idle_policy_scan_pending"
                if not pending_thread:
                    pending_thread, pending_reason = identifier, reason
    finally:
        if not policy_pending:
            _release_policy_cache(home, cache)
    page_done = not (after or more)
    return {"after_thread": after, "legacy_cursor": legacy, "candidate_page_done": page_done,
            "pending_thread": pending_thread, "pending_reason": pending_reason,
            "pending": bool(pending_thread) or not page_done,
            "examined": len(candidates), "retired": retired, "unavailable": unavailable}
