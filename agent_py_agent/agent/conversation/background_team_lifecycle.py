"""持久后台身份的接单/退休策略；执行权、子树停止和交付仍使用原账本。"""
from __future__ import annotations

import logging
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from threading import Lock, local

from ..common.json_io import locked_json_path
from ..gateway_parts.io import locked_file_transition
from ..runtime_errors import DataCorruptionError
from .business_contracts import BackgroundAgentIdentity
from .session_tasks import SESSION_TASK_TERMINAL_STATUSES, _open_obligation
from .session_tasks import has_open_obligation as session_task_has_open_obligation

BACKGROUND_IDENTITY_KEY = "background_agent"
_IDENTITY_ADMISSION = local()


def _identity_admission_path(store, thread_id):
    return store.storage.thread_path(thread_id).with_suffix(".admission")


def background_identity_admission_held(store, thread_id):
    return _identity_admission_path(store, thread_id) in getattr(_IDENTITY_ADMISSION, "paths", ())


@contextmanager
def background_identity_transition(store, thread_id, *, blocking=True):
    # 短控制事务只串行接单与身份变更，不领执行租约、不调用模型、不增加第二执行车道。
    path = _identity_admission_path(store, thread_id)
    active = getattr(_IDENTITY_ADMISSION, "paths", ())
    with locked_file_transition(path, blocking=blocking):
        _IDENTITY_ADMISSION.paths = (*active, path)
        try:
            yield
        finally:
            _IDENTITY_ADMISSION.paths = active


def background_identity(thread):
    raw = (getattr(thread, "metadata", None) or {}).get(BACKGROUND_IDENTITY_KEY)
    if raw is None:
        return None
    identity = BackgroundAgentIdentity.from_dict(raw)
    if identity.agent_id != thread.thread_id:
        raise ValueError("BACKGROUND_IDENTITY_MISMATCH")
    return identity


def has_open_obligation(record: Mapping[str, object]) -> bool:
    return _open_obligation(record, terminal=("retired",), status_key="identity_state")


def background_identity_allows_work(thread, *, existing: bool = False) -> bool:
    identity = background_identity(thread)
    return identity is None or identity.identity_state == "available" or (
        existing and identity.identity_state == "retiring"
        and thread.metadata.get("background_retirement", {}).get("disposition") == "drain")


class SessionTaskCoverageUnknown(RuntimeError):
    """当前分页链不完整；不能把已读前缀当作完整责任范围。"""


# LLM: 原游标绑定同一索引修订；只逐页读取canonical，不跨失效/partial页拼接快照。
# 函数用途: 有界读取一份完整任务分页链，覆盖不明时显式中止。
def session_task_pages(task_store, *, target_thread_id=None):
    cursor, seen = None, set()
    while True:
        try:
            page = task_store.list_page(limit=100, cursor=cursor, target_thread_id=target_thread_id)
            if page["coverage"] != "complete" or page["load_errors"]:
                raise SessionTaskCoverageUnknown("SESSION_TASK_COVERAGE_UNKNOWN")
            following = page["next_cursor"]
            if following and following in seen:
                raise SessionTaskCoverageUnknown("SESSION_TASK_CURSOR_CYCLE")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SessionTaskCoverageUnknown("SESSION_TASK_COVERAGE_UNKNOWN") from exc
        yield page["items"]
        if not following:
            return
        seen.add(following)
        cursor = following


# LLM: 终态历史逐页释放，只保留真实未结任务；分页失效仍显式保留未知责任。
# 函数用途: 汇总身份在原任务、执行、唤醒和交付存储里的当前义务。
def bound_subscription_controller(state, row, owner_id):
    """仅从同一catalog当前快照的正式来源绑定解析控制器。"""
    binding = state.get('bindings', {}).get(row.get('source_ref'))
    if (row.get('owner_id') == owner_id and isinstance(binding, dict)
            and binding.get('owner_id') == owner_id and binding.get('state') == 'bound'
            and binding.get('default_space_id') == row.get('space_id')
            and row.get('space_id') in binding.get('space_ids', [])
            and binding.get('controller', {}).get('mode') == 'agent'):
        return binding.get('controller_thread_id') or binding['controller'].get('agent_id')
    return None


# 缓存同一规范目录代次的无义务前缀或完整证明，正式身份提交仍复核原代次。
_RETIREMENT_CURSORS = OrderedDict()
_RETIREMENT_CURSOR_LOCK = Lock()


def _retirement_task_scan(task_store, thread_id, config):
    from ..memory_store.retention_scan_budget import RetentionScanBudget

    version = task_store.obligation_source_version()
    key = (str(task_store.storage.session_tasks_dir), thread_id)
    with _RETIREMENT_CURSOR_LOCK:
        saved = _RETIREMENT_CURSORS.get(key)
        if saved is not None and saved[0] == version and saved[2]:
            _RETIREMENT_CURSORS.move_to_end(key)
            return None, True, version
        _RETIREMENT_CURSORS.pop(key, None)
    cursor = saved[1] if saved is not None and saved[0] == version else None
    budget = RetentionScanBudget.default(config)
    complete = False
    while not budget.exhausted():
        page = task_store.list_page(limit=min(100, budget.max_entries - budget.entries),
                                    cursor=cursor, target_thread_id=thread_id, read_only=True)
        if (page["coverage"] != "complete" or page["load_errors"]
                or task_store.obligation_source_version() != version):
            raise SessionTaskCoverageUnknown("SESSION_TASK_COVERAGE_UNKNOWN")
        for task in page["items"]:
            if session_task_has_open_obligation(task.to_dict()):
                return task, False, version
        budget.charge(entries=max(1, page["read_count"]))
        following = page["next_cursor"]
        if following is None:
            cursor = None
            complete = True
            break
        if following == cursor:
            raise SessionTaskCoverageUnknown("SESSION_TASK_CURSOR_CYCLE")
        cursor = following
    # 状态探测扫到末页时保留证明，后续CAS可复用同一代次而无需从头重扫。
    with _RETIREMENT_CURSOR_LOCK:
        _RETIREMENT_CURSORS[key] = version, cursor, complete
        _RETIREMENT_CURSORS.move_to_end(key)
        while len(_RETIREMENT_CURSORS) > 100:
            _RETIREMENT_CURSORS.popitem(last=False)
    return None, complete, version


def _task_obligation_refs(task):
    control = task.metadata.get("cancellation_control")
    owed = list(control.get("outstanding_refs", [])) if isinstance(control, Mapping) else []
    learning = task.metadata.get("task_learning_enqueue")
    if isinstance(learning, Mapping) and learning.get("status") == "pending":
        completion = task.metadata.get("trusted_task_completion")
        ref = completion.get("completion_ref") if isinstance(completion, Mapping) else None
        owed.append(str(ref or task.task_id))
    return owed or [task.task_id]


def identity_outstanding(host, thread, *, session_tasks_verified=False, stop_on_first_task=False,
                         idle_sources_verified=False) -> tuple[list[str], list]:
    """原存储的当前义务；partial/坏账/未知副作用都阻止retired，不拿PID/TTL猜已结束。"""
    store = host.conversation_store
    refs, tasks = [], []
    try:
        if stop_on_first_task and not session_tasks_verified:
            task, complete, _ = _retirement_task_scan(store.session_tasks, thread.thread_id, getattr(host, "config", None))
            if task is not None:
                refs = _task_obligation_refs(task)
                return refs, [task] if task.status not in SESSION_TASK_TERMINAL_STATUSES else []
            if not complete:
                return ["session_tasks:scan_pending"], []
            session_tasks_verified = True
        pages = () if session_tasks_verified else session_task_pages(
            store.session_tasks, target_thread_id=thread.thread_id,
        )
        for items in pages:
            for task in items:
                if not session_task_has_open_obligation(task.to_dict()):
                    continue
                refs.extend(_task_obligation_refs(task))
                if task.status not in SESSION_TASK_TERMINAL_STATUSES:
                    tasks.append(task)
    except (OSError, ValueError, TypeError, KeyError, SessionTaskCoverageUnknown):
        refs.append("session_tasks:coverage_unknown")
        tasks.clear()
    links, errors = store.tasks.active_report(thread.thread_id)
    refs.extend(link.task_id for link in links)
    if errors:
        refs.append("task_links:unreadable")
    claim, error = store.claims.load_report(thread.thread_id)
    if error:
        refs.append("claim:unreadable")
    elif claim.get("status") in {"running", "unknown"}:
        refs.append(str(claim.get("claim_id") or "claim:unknown"))
    if not idle_sources_verified:
        wakes, errors = store.wakes.pending_report(limit=0)
        refs.extend(wake.wake_signal_id for wake in wakes if wake.thread_id == thread.thread_id)
        if errors:
            refs.append("wake:unreadable")
        policies, errors = store.progress.list_report(enabled_only=True)
        refs.extend(policy.policy_id for policy in policies if policy.thread_id == thread.thread_id)
        if errors:
            refs.append("subscriptions:unreadable")
    if not idle_sources_verified:
        inputs, errors = store.guidance.pending_report("thread", thread.thread_id, limit=100)
        refs.extend(entry.guidance_id for entry in inputs)
        if errors:
            refs.append("guidance:unreadable")
    repository = getattr(host, "scheduler_repository", None)
    if repository is not None and not idle_sources_verified:
        jobs, errors = repository.list_jobs()
        from .managed_subscriptions import has_open_obligation as subscription_has_open_obligation

        refs.extend(str(job["job_id"]) for job in jobs
                    if thread.thread_id in {job.get("thread_id"), job.get("source_thread_id")}
                    and subscription_has_open_obligation({**job, "state": job.get("status")}))
        if errors:
            refs.append("subscriptions:unreadable")
    manager = getattr(host, "subagents", None)
    if manager is not None and not idle_sources_verified:
        from ..subagents.model_capabilities import capability_request_requires_parent_resolution
        from ..subagents.models import TaskStatus, task_status_in

        current = getattr(manager, "list_current_runs_report", None)
        report = (current(statuses=tuple(status.value for status in TaskStatus
                                        if status.value not in {"DONE", "FAILED", "CANCELLED", "STOPPED"}),
                          thread_id=thread.thread_id, include_open_capabilities=True)
                  if callable(current) else manager.list_runs_report())
        if report.load_errors:
            refs.append("subagents:unreadable")
        for task in report.runs:
            attrs = task.attributes or {}
            if attrs.get("conversation_thread_id") != thread.thread_id:
                continue
            if not task_status_in(task.status, {"DONE", "FAILED", "CANCELLED", "STOPPED"}):
                refs.append(task.id)
            pending = [r for r in task.capability_requests if capability_request_requires_parent_resolution(r.status)]
            refs.extend(str(r.id) for r in pending)
        # runtime_db 活跃子代理执行轮核验（三态核验：未知状态保守阻止退休）
        repo = getattr(manager, "runtime_db", None)
        if repo is not None and callable(getattr(repo, "_runtime_connection", None)):
            try:
                with repo._runtime_connection() as conn:
                    rows = conn.execute(
                        "SELECT ar.agent_run_id, ar.status "
                        "FROM agent_runs ar "
                        "JOIN task_runs tr ON tr.task_run_id = ar.task_run_id "
                        "JOIN tasks t ON t.task_id = tr.task_id "
                        "WHERE t.thread_id = ? AND tr.closed_at = 0 "
                        "AND ar.parent_agent_run_id != ''",
                        (str(thread.thread_id),),
                    ).fetchall()
                    for row in rows:
                        status = str(row["status"] or "").strip().lower()
                        if status not in {"done", "failed", "cancelled", "stopped"}:
                            refs.append(f"child_agent_run:{row['agent_run_id']}")
            except Exception:
                refs.append("runtime_db:unreadable")
    if not idle_sources_verified:
        # 启用的 ManagedSubscriptionService 订阅核验
        catalog = getattr(host, "business_spaces_catalog", None)
        if catalog is None:
            try:
                from .business_spaces import BusinessSpaceService
                owner_home = getattr(getattr(host, "home_paths", None), "owner_home_dir", None)
                owner_id = str(getattr(getattr(host, "home_paths", None), "owner_id", "") or "")
                if owner_home and owner_id:
                    catalog = BusinessSpaceService(owner_home, owner_id=owner_id, enabled=True)
            except Exception:
                catalog = None
        if catalog is not None and callable(getattr(catalog, "_read", None)):
            try:
                cstate = catalog._read()
                subs = cstate.get("subscriptions", {}) if isinstance(cstate, dict) else {}
                for sub_id, sub in subs.items():
                    if isinstance(sub, dict) and sub.get("state") == "active":
                        target_id = sub.get("agent_id") or sub.get("target_agent_id") or sub.get("thread_id")
                        # 正式订阅只保存source_ref；复用已读catalog的精确绑定，不扫描线程或历史补猜控制器。
                        target_id = bound_subscription_controller(cstate, sub, thread.owner_id) or target_id
                        if target_id == thread.thread_id:
                            refs.append(f"subscription:{sub_id}")
            except Exception:
                refs.append("subscriptions:unreadable")
    # 根任务来自同线程已读取的active TaskLink，不把thread_id当root，也不扫描历史补找。
    # 各根共用一次50ms/128条预算；不完整仍保留未知义务，不签空。
    try:
        from .agent_tool_approval import list_pending_agent_tool_approvals_report
        deadline, budget = time.monotonic() + 0.05, 128
        roots = {link.task_id for link in links if link.thread_id == thread.thread_id}
        for root in sorted(roots):
            if time.monotonic() >= deadline or budget <= 0:
                refs.append("approvals:incomplete")
                break
            progress: dict = {}
            pending, complete = list_pending_agent_tool_approvals_report(
                host, root_task_id=root, deadline=deadline, scan_limit=budget, scan_progress=progress)
            budget -= max(int(progress.get("entries", 0)), len(pending))
            for approval in pending:
                refs.append(f"approval:{approval['request']['permission_id']}")
            if not complete:
                refs.append("approvals:incomplete")
    except Exception:
        refs.append("approvals:unreadable")
    # 委派任务未投递的结果回报与未结唤醒核验
    from .execution_threads import IM_TASK_EXECUTION_KEY
    if IM_TASK_EXECUTION_KEY in (thread.metadata or {}):
        from .im_delegation_delivery import delegated_delivery_task
        from .session_task_report import (
            SESSION_TASK_DONE,
            SESSION_TASK_FAILED,
            delegated_result_report_pending,
            result_report_key,
        )

        try:
            dtask = delegated_delivery_task(host, thread.thread_id)
            if dtask is not None and dtask.status in {SESSION_TASK_DONE, SESSION_TASK_FAILED}:
                key = result_report_key(dtask)
                if delegated_result_report_pending(host, thread.thread_id):
                    refs.append(f"undelivered_report:{dtask.task_id}")
                elif store.wakes.delivery_receipt(dtask.sender_thread_id, key) == "pending":
                    refs.append(f"undelivered_wake:{dtask.task_id}")
        except Exception:
            refs.append("session_tasks:coverage_unknown")
    # 附加来源只允许宿主提供读取适配器；返回unknown不能被当作空列表。
    probe = getattr(host, "background_identity_obligations", None)
    if callable(probe):
        try:
            try:
                observed = probe(host, thread.thread_id)
            except TypeError:
                observed = probe(thread.thread_id)
            if isinstance(observed, list):
                refs.extend(str(ref) for ref in observed)
            elif isinstance(observed, dict):
                if observed.get("coverage") != "complete":
                    refs.append("host_obligations:unknown")
                else:
                    refs.extend(str(ref) for ref in observed.get("outstanding_refs", ()))
            elif observed is not None:
                refs.append("host_obligations:unknown")
        except Exception:
            refs.append("host_obligations:unreadable")
    return list(dict.fromkeys(refs)), tasks


def reconcile_background_identity(host, thread_id: str):
    """只处理已请求的after_task/退休；不主动调用模型，不关闭未知交付/子树。"""
    with background_identity_transition(host.conversation_store, thread_id):
        return _reconcile_background_identity_locked(host, thread_id)


def retire_idle_background_identity(host, thread_id: str, *, now: float, report=None,
                                    commit_transition=None) -> bool:
    """宿主维护入口：仅退休已证实闲置的原身份，不创建操作员身份，也不撤销工作。"""
    from ..settings.live_switches import read_live_background_agent_idle_retire_hours
    from .background_agent_quota import BackgroundAgentQuota
    from .background_agents import BackgroundAgentService
    from .background_idle_evidence import idle_activity_evidence

    config = getattr(host, "config", None)
    if not hasattr(config, "background_agent_idle_retire_hours"):
        return False
    try:
        hours = read_live_background_agent_idle_retire_hours(config)
    except (OSError, ValueError):
        return False
    if type(hours) not in (int, float) or not 0 < hours < float("inf"):
        return False
    store = host.conversation_store
    quota = BackgroundAgentQuota(BackgroundAgentService(host))
    pending_reason = None
    quota_error_type = None
    try:
        # 分页与冷索引证据先在锁外推进；只有完整快照才进入正式提交。
        thread = store.threads.load(thread_id)
        if thread is None or thread.owner_id != quota.owner_id:
            return False
        identity = background_identity(thread)
        if identity is None or identity.identity_state not in {"available", "suspended", "retired"}:
            return False
        retired = identity.identity_state == "retired"
        if not retired:
            evidence = idle_activity_evidence(host, thread, now=now, idle_seconds=hours * 3600)
            if not evidence.eligible:
                pending_reason = evidence.reason
                return False

        def commit():
            nonlocal quota_error_type
            with quota.guard(blocking=False), background_identity_transition(store, thread_id, blocking=False):
                applied = False

                def apply(latest):
                    nonlocal pending_reason, applied
                    if (read_live_background_agent_idle_retire_hours(config) != hours
                            or latest.owner_id != quota.owner_id or latest.updated_at != thread.updated_at
                            or background_identity(latest) != identity):
                        return latest
                    current = idle_activity_evidence(host, latest, now=now, idle_seconds=hours * 3600)
                    if not current.eligible:
                        pending_reason = current.reason
                        return latest
                    if current != evidence:
                        return latest
                    metadata = {**latest.metadata,
                                "background_retirement": {"disposition": "drain", "reason": "idle"}}
                    applied = True
                    return _commit_background_identity_state(replace(latest, metadata=metadata), identity, "retired")

                if retired:
                    # 已退休的旧引用只补配额；同一Owner＋准入门排除并发restore，不重写线程。
                    current = store.threads.load(thread_id)
                    if current is None or current.owner_id != quota.owner_id or background_identity(current) != identity:
                        return False
                else:
                    # 独立通知可先追加正文再写线程活动，以原顺序消息锁→线程锁排除最后一刻的追加。
                    with locked_json_path(store.storage.message_path(thread_id), blocking=False):
                        updated = store.threads.update_atomic(thread_id, apply, blocking=False)
                    result = background_identity(updated)
                    if (not applied or result is None or result.identity_state != "retired"
                            or result.identity_revision != identity.identity_revision + 1):
                        return False
                try:
                    quota.release_retired(thread_id)
                except (OSError, ValueError, TypeError, sqlite3.Error) as error:
                    # 规范退休已提交；下次查询/预留可按原规范回读清理旧引用。
                    quota_error_type = type(error).__name__
                return applied

        return bool(commit() if commit_transition is None else commit_transition(commit))

    except (OSError, ValueError, TypeError, KeyError, DataCorruptionError, SessionTaskCoverageUnknown):
        return False
    finally:
        if quota_error_type is not None:
            logging.getLogger(__name__).warning(
                "BACKGROUND_IDLE_QUOTA_CLEANUP_PENDING canonical_retired=true type=%s", quota_error_type,
            )
        if report is not None and pending_reason in {
            "idle_session_task_scan_pending", "idle_current_obligation_scan_pending",
            "idle_policy_scan_pending", "idle_child_inventory_scan_pending",
            "idle_child_index_scan_pending", "idle_runtime_child_scan_pending",
        }:
            report({"scan_pending": True, "reason": pending_reason})


def _commit_background_identity_state(thread, identity, state):
    updated = replace(identity, identity_state=state, identity_revision=identity.identity_revision + 1)
    return replace(thread, metadata={**thread.metadata, BACKGROUND_IDENTITY_KEY: updated.to_dict()},
                   updated_at=time.time())


# LLM: 复用中的可用身份没有迁移，不读全历史；实际迁移仍在原准入锁和身份CAS内完成。
# 函数用途: 仅在请求退休或任务后策略确有状态变化时核对责任并迁移身份。
def _reconcile_background_identity_locked(host, thread_id):
    store = host.conversation_store
    thread = store.threads.require(thread_id)
    identity = background_identity(thread)
    if identity is None or identity.identity_state in {"suspended", "retired"}:
        return thread
    if identity.identity_state == "available" and identity.after_task == "reuse":
        return thread
    from ..gateway_parts.session_task_stop import reconcile_business_session_task_cancellation

    task_store = store.session_tasks
    config = getattr(host, "config", None)
    try:
        task, complete, version = _retirement_task_scan(task_store, thread_id, config)
        if task is not None and task.metadata.get("cancellation_control", {}).get("execution_ref"):
            reconcile_business_session_task_cancellation(host, task)
            task, complete, version = _retirement_task_scan(task_store, thread_id, config)
    except (OSError, ValueError, TypeError, KeyError, SessionTaskCoverageUnknown):
        return thread
    if task is None and not complete:
        return thread
    refs = [task.task_id] if task is not None else identity_outstanding(host, thread, session_tasks_verified=True)[0]
    if refs:
        if identity.identity_state == "available" and identity.after_task == "retire":
            target = "retiring"
        else:
            return thread
    else:
        target = ("retired" if identity.identity_state == "retiring" or identity.after_task == "retire"
                  else "suspended" if identity.after_task == "suspend" else "available")
    if target == identity.identity_state:
        return thread

    def apply(latest):
        current = background_identity(latest)
        if current != identity or task_store.obligation_source_version() != version:
            return latest
        return _commit_background_identity_state(latest, current, target)

    return store.threads.update_atomic(thread_id, apply)


# LLM: 检查指定线程在后台身份下的全部未结清义务；供宿主或测试直接查验。
# 函数用途: 返回线程的未结清义务清单，不修改线程状态。
def background_identity_obligations(host: object, thread_id: str) -> list[str]:
    store = getattr(host, "conversation_store", None)
    if store is None:
        return []
    thread = store.threads.load(thread_id)
    if thread is None:
        return []
    refs, _ = identity_outstanding(host, thread)
    return refs
