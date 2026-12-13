"""在原 owner 巡视周期内，按页收口父已结束的静止子代并修正终态投影。"""
from __future__ import annotations

import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from ...common.opaque_id import validate_opaque_id
from ...common.subprocess_admission import runner_attempt_occupies_slot
from ...concurrency.interrupt import is_interruptible_registered
from ...contracts.protocol_status import SUBAGENT_TERMINAL_STATUSES
from ...conversation.store_wake_publication import _task_index_guard, root_wake_pending
from ...runtime_db.current_obligations import ChildBinding, runtime_evidence_paths
from ...runtime_db.execution_mode import ExecutionMode
from ...runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES, RUN_STATUS_LEGACY_CREATED
from ...user_space.directory_paging import directory_page
from ..task_control import task_control_blocks_execution, task_control_cleanup_pending_for
from .persistence.locator_hygiene import _pending_obligation, read_projection_object
from .persistence.projections import MAX_PROJECTION_STATE_CHECK_BYTES, repair_terminal_projection
from .runtime_closeout import closeout_target_run_status, pending_closeout

_LOG = logging.getLogger(__name__)
_BUSY = {"BLOCKED", "PLANNING", "PENDING", "RUNNING"}
_PAGE = 16


@dataclass
class _Cursor:
    runtime: str | None = ""
    membership: str | None = ""
    directory: dict | None = field(default_factory=dict)
    remaining: deque = field(default_factory=deque)


class _NotQuiet(Exception):
    """非终态、在途或身份不匹配，退出 reducer，不写规范版本。"""


def _binding(task, owner_id):
    attrs = task.attributes or {}
    authority = attrs.get("runtime_authority") or {}
    if (task.owner != owner_id or task.runner_active_attempt_id or pending_closeout(task)
            or task_control_blocks_execution(task) or _pending_obligation(attrs)
            or not all(authority.get(key) for key in ("task_id", "task_run_id", "agent_run_id"))
            or not isinstance(authority.get("attempt_id"), str)):
        raise _NotQuiet
    attempt = authority["attempt_id"]
    if (attrs.get("orphan_stop_pending") or task_control_cleanup_pending_for(task, attempt)
            or attrs.get("runner_pid") or attrs.get("pending_inputs")):
        raise _NotQuiet
    if (attempt and (runner_attempt_occupies_slot(task.id, attempt)
                     or is_interruptible_registered(f"subagent-runner-attempt:{task.id}:{attempt}"))):
        raise _NotQuiet
    start = attrs.get("background_start") or {}
    if start and start.get("status") not in {"completed", "failed", "cancelled", "exited"}:
        raise _NotQuiet
    session = attrs.get("runner_session") or {}
    history = attrs.get("runner_session_history") or ()
    if len(history) > 64 or session and session.get("attempt_id") != attempt:
        raise _NotQuiet
    for prior in (*history, *((session,) if session else ())):
        ended = prior.get("ended_at")
        if (prior.get("run_id") != task.id or not prior.get("attempt_id")
                or prior.get("status") not in {"completed", "failed"} or type(ended) not in (int, float)
                or not math.isfinite(ended) or ended <= 0 or ended < prior.get("started_at", 0)):
            raise _NotQuiet
    return ChildBinding(owner_id, authority["task_id"], authority["task_run_id"], authority["agent_run_id"],
                        task.id, attempt, task.parent_id, task.root_id, task.status in _BUSY)


def _reconcile(agent, key, home):
    from ..cancellation import CancelSubagentTaskRequest, _close_projection

    manager = agent.subagents
    repo = manager.runtime_db
    task = manager.load(key)
    if task.id != key or task.status not in _BUSY | SUBAGENT_TERMINAL_STATUSES:
        return
    binding = _binding(task, agent.home_paths.owner_id)
    prior = repo.quiet_child_status(binding)
    target = "cancelled" if task.status in _BUSY else closeout_target_run_status(None, None, task)
    if prior is None or not target or (prior in AGENT_RUN_TERMINAL_STATUSES and prior != target):
        return
    storage = agent.conversation_store.storage

    def confirm(current):
        if (current.status != task.status or _binding(current, binding.owner_id) != binding
                or tuple(runtime_evidence_paths(home)) != (repo.db_path,)):
            raise _NotQuiet
        # 与原唤醒发表共用索引门，不把读取不到的历史索引当成空队列。
        with _task_index_guard(storage, exclusive=True, blocking=False):
            if root_wake_pending(storage, binding.wake_ids(), "", 64):
                raise _NotQuiet
            if prior in RUN_STATUS_LEGACY_CREATED:
                result = repo.settle_agent_run(
                    agent_run_id=binding.agent_run_id, attempt_id=binding.attempt_id, status=target,
                    quiet_child=binding, payload={"status": target, "runtime_reason": "terminal_parent_quiescent_child",
                                                  "run_id": key, "parent_run_id": binding.parent_id},
                )
                if not result["settled"]:
                    raise _NotQuiet
            elif repo.quiet_child_status(binding) != prior:
                raise _NotQuiet

    with manager.creation_guard(blocking=False):
        if task.status in SUBAGENT_TERMINAL_STATUSES:
            repair_terminal_projection(manager, task, confirm)
        else:
            request = CancelSubagentTaskRequest(task, "terminal_parent_quiescent_child", kill_process=False,
                                                source="parent_lifecycle_reconciler")
            _close_projection(agent, request, {"status": "cancelled", "attempt_id": binding.attempt_id},
                              by_id={key: task}, confirm_quiescent=confirm)


def _candidates(manager, home, cursor, limit):
    # 三个续点各自走到末尾，不因某一处只有一页就反复读取它的首页。
    direct = {}
    if cursor.runtime is not None:
        ids, after = manager.runtime_db.unfinished_child_page(after=cursor.runtime, limit=limit)
        cursor.runtime = after or None
        direct.update(dict.fromkeys(ids, False))
    if cursor.membership is not None:
        page = manager.persistence.run_index.recovery_page(after=cursor.membership, limit=limit, tolerate_pending=True)
        cursor.membership = page.after or None
        direct.update(dict.fromkeys(page.run_ids, False))
    if cursor.directory is not None:
        names, following, complete = directory_page(home, ("agents",), cursor.directory, limit, require_dir_fd=False)
        for name in names:
            if not name.startswith("."):
                direct.setdefault(name, True)
        cursor.directory = None if complete else following
    cursor.remaining.extend(direct.items())


def _stale_projection(home, key):
    directory = home / "agents" / key
    if directory.is_symlink() or not directory.is_dir():
        return False
    row = read_projection_object(directory / "state.json", optional=True, max_bytes=MAX_PROJECTION_STATE_CHECK_BYTES)
    return row.get("status") in _BUSY and row.get("run_id") == key


def advance_stale_eligibility(agent, *, deadline, limit=_PAGE):
    """True 表示还欠一页；一个 owner 的原巡检单飞，冷重启重新取当前索引。"""
    manager = getattr(agent, "subagents", None)
    if getattr(manager, "execution_mode", None) is not ExecutionMode.MANAGED:
        return False
    home = Path(agent.home_paths.owner_home_dir)
    if (manager.owner_home_dir != str(home) or manager.runtime_db is None
            or not Path(manager.workspace).resolve().is_relative_to(home.resolve())):
        return False
    service = manager.persistence
    cursor = getattr(service, "_stale_eligibility_cursor", None)
    if cursor is None:
        cursor = _Cursor()
        # 只有旧版本留下的投影可能完全不在两个当前索引里。每个实例启动一次，兜底不早于两小时。
        if time.monotonic() < getattr(service, "_stale_projection_scan_at", 0):
            cursor.directory = None
        service._stale_eligibility_cursor = cursor
    limit = max(1, min(limit, _PAGE))
    if time.monotonic() >= deadline:
        return True
    if not cursor.remaining:
        scanning = cursor.directory is not None
        _candidates(manager, home, cursor, limit)
        if scanning and cursor.directory is None:
            service._stale_projection_scan_at = time.monotonic() + 7200
    for _ in range(min(limit, len(cursor.remaining))):
        if time.monotonic() >= deadline:
            break
        key, projection_only = cursor.remaining.popleft()
        try:
            if not projection_only or _stale_projection(home, key):
                _reconcile(agent, validate_opaque_id(key, kind="run_id"), home)
        except (_NotQuiet, FileNotFoundError):
            pass
        except Exception:
            # 只跳过这一条，下一轮从权威重新取；损坏的行不能挡住后继。
            _LOG.warning("stale child reconciliation deferred run_id=%s", key, exc_info=True)
            if projection_only:
                service._stale_projection_scan_at = 0
    if cursor.remaining or any(value is not None for value in (cursor.directory, cursor.runtime, cursor.membership)):
        return True
    service._stale_eligibility_cursor = None
    return False
