# 模块用途: 维护原子代理写入与收口，原执行撤权后拒绝迟到副作用。
# LLM: 子代理换轮在原创建锁内复核canonical坏历史，拒绝先于DB激活/关联恢复；reducer再次核验，联测准入与UNKNOWN。
# 模块用途: 协调执行轮的领取、恢复和精确放弃，坏账不能靠恢复指令或用户停止资格绕过。
from __future__ import annotations

"""Runner attempt lifecycle helpers for subagent runs."""

import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...common.id_generator import new_id as _framework_new_id
from ...common.step_looks import step_real_path
from ...runtime_db.operations import RuntimeConflictError
from ...runtime_errors import DataCorruptionError
from ..model_capabilities import capability_request_requires_parent_resolution
from ..models import (
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    SUBAGENT_TERMINAL_STATUSES,
    FailureType,
    SubAgentTask,
    TaskStatus,
    task_status_in,
)
from ..recovery_eligibility import is_retired_audit_run, user_stopped_run_is_resumable
from ..task_control import task_control_blocks_execution, task_control_cleanup_pending_for
from .recovery.strategy import (
    SubagentRecoveryStrategyRequest,
    build_subagent_recovery_strategy,
    manager_no_progress_attempt_limit,
    recovery_count,
)


# LLM: 原启动边界的类型化拒绝，继承准确身份冲突合同；批次只捕获本类生成未应用记录，不吞其它冲突。
# 类用途: 明确表示坏恢复历史需要人工复核，不允许预留或激活执行轮。
class RunnerRecoveryHistoryUnknownError(RuntimeConflictError):
    reason = "recovery_history_unknown"


# LLM: 原创建锁覆盖 canonical 复读、准确激活和投影；文件消费与活动指针同次 mutate，先核对身份才可恢复链接与 Goal。
# 函数用途: 用原配置阈值生成恢复指令，在同一短事务里准备执行轮和恢复目标，避免取消或插话换代竞态。
def prepare_runner_attempt(
    manager: object, run_id: str, *, retry_reason: str = "",
    expected_attempt_id: str | None = None,
) -> SubAgentTask:
    no_progress_limit = manager_no_progress_attempt_limit(manager)
    with manager.creation_guard():
        task = manager.load(run_id)
        resumable_user_stop = user_stopped_run_is_resumable(task)
        _assert_runner_attempt_start_allowed(task, resumable_user_stop=resumable_user_stop)
        previous = f"{task.status}/{task.failure_type or 'none'}"
        strategy = build_subagent_recovery_strategy(
            SubagentRecoveryStrategyRequest(task=task, no_progress_attempt_limit=no_progress_limit)
        )
        attempt_id, runtime_task_id = _runtime_attempt_identity(manager, task, expected_attempt_id)
        if resumable_user_stop:
            _reactivate_user_stopped_conversation_link(manager, task)
        if not attempt_id:
            attempt_id = _framework_new_id("attempt_id")
        _recover_unsubmitted_agent_guidance(manager, task, attempt_id)
        now = time.time()
        continuation_event_payload: dict[str, Any] | None = None

        # LLM: reducer 只更新启动所属字段，不覆盖并发授权；文件接纳在锁内复验并与 RUNNING 一起落盘。
        # 函数用途: 在最新任务上发布准确执行轮，保留准备期间产生的其它状态。
        def activate(current: SubAgentTask) -> None:
            nonlocal continuation_event_payload
            # 受管模式在上面的 DB 激活处已取得本轮，不能因落盘期间到点而遗留只写了一半的执行轮。
            # 文件模式在这里才激活，仍须复核；两种模式进入业务前都由原停止探针再次核对。
            _assert_runner_attempt_start_allowed(current, resumable_user_stop=resumable_user_stop,
                                                 check_deadline=manager.runtime_db is None)
            if manager.runtime_db is None:
                from ..file_runner_start import activate_file_runner_start

                activate_file_runner_start(current, expected_attempt_id, attempt_id, now)
            guidance = (task.attributes or {}).get("guidance_recovery")
            if isinstance(guidance, dict) and guidance.get("recovered_attempt_id") == attempt_id:
                current.attributes = {**dict(current.attributes or {}), "guidance_recovery": guidance}
            current.status = "RUNNING"
            current.verification_status = "UNVERIFIED"
            current.failure_type = ""
            current.ended_at = 0.0
            current.runner_active_attempt_id = attempt_id
            current.runner_last_attempt_at = current.updated_at = current.heartbeat_at = now
            _record_runner_recovery_preflight(current, strategy, previous)
            if runtime_task_id:
                _persist_runtime_task_id(current, runtime_task_id)

            attrs = dict(current.attributes or {})
            cont = attrs.get("capability_resolution_continuation")
            if isinstance(cont, dict):
                cont_status = str(cont.get("status") or "")
                continuation_id = str(cont.get("continuation_id") or "").strip()
                if cont_status == "queued" and continuation_id:
                    updated_cont = dict(cont)
                    updated_cont["status"] = "resumed"
                    updated_cont["resumed_attempt_id"] = attempt_id
                    updated_cont["resumed_at"] = now
                    attrs["capability_resolution_continuation"] = updated_cont

                    req_ids = [str(r) for r in updated_cont.get("request_ids") or []]
                    decision = str(updated_cont.get("decision") or "")
                    by_request = dict(attrs.get("capability_resolution_continuations_by_request") or {})
                    for req_id in req_ids:
                        if req_id in by_request and isinstance(by_request[req_id], dict):
                            req_cont = dict(by_request[req_id])
                            req_cont["status"] = "resumed"
                            req_cont["resumed_attempt_id"] = attempt_id
                            req_cont["resumed_at"] = now
                            by_request[req_id] = req_cont
                        else:
                            by_request[req_id] = dict(updated_cont)
                    attrs["capability_resolution_continuations_by_request"] = by_request
                    current.attributes = attrs
                    continuation_event_payload = {
                        "continuation_id": continuation_id,
                        "request_ids": req_ids,
                        "decision": decision,
                    }

        task = manager.mutate(run_id, activate)
        if (
            not task_status_in(task.status, {TaskStatus.RUNNING.value})
            or task.runner_active_attempt_id != attempt_id
        ):
            raise RuntimeError(
                f"runner attempt rejected by canonical lifecycle: run_id={run_id}"
            )
        if continuation_event_payload is not None and getattr(manager, "runtime_db", None) is not None:
            _emit_capability_continuation_resumed_event(
                manager.runtime_db,
                run_id=run_id,
                attempt_id=attempt_id,
                payload=continuation_event_payload,
            )
        if resumable_user_stop:
            from ...conversation.goal_delegation import transition_delegated_goal

            transition_delegated_goal(manager, task, expected_status="paused", status="active")
        suffix = f" retry_reason={retry_reason}" if retry_reason else ""
        manager.actions._append_task_work_log(
            task,
            f"runner_attempt: start previous={previous} attempt={task.runner_attempts + 1} "
            f"attempt_id={attempt_id}{suffix}",
        )
        return task


# LLM: 发布能力裁决续跑绑定的权威运行事件；只由 prepare_runner_attempt 在成功激活时触发。
# 函数用途: 向 runtime_events 追加一条绑定到 (agent_run_id, attempt_id) 的 capability_continuation.resumed 事件。
def _emit_capability_continuation_resumed_event(
    repo: object,
    *,
    run_id: str,
    attempt_id: str,
    payload: dict[str, Any],
) -> None:
    append = getattr(repo, "append_event", None)
    if not callable(append):
        return
    lookup = getattr(repo, "agent_run_for_run_id", None)
    agent_run_id = ""
    if callable(lookup):
        try:
            row = lookup(run_id)
            if row is not None:
                agent_run_id = str(row["agent_run_id"] or "").strip()
        except Exception:
            agent_run_id = ""
    if not agent_run_id:
        return
    try:
        append(
            event_type="capability_continuation.resumed",
            attempt_id=attempt_id,
            agent_run_id=agent_run_id,
            payload=payload,
        )
    except Exception:
        pass


# LLM: 预留和激活在原写边界共用纯计数校验；坏账先于任何状态写入拒绝，用户停止只放宽终态，不覆盖坏账或准确attempt门。
# 函数用途: 检查最新canonical是否仍允许启动；坏历史抛类型化冲突，原生命周期及旧 /audit 退役规则继续生效。
def _assert_runner_attempt_start_allowed(
    task: SubAgentTask,
    *,
    resumable_user_stop: bool,
    check_deadline: bool = True,
) -> None:
    from ..runner_control import scheduled_remaining

    if check_deadline and scheduled_remaining(task) == 0:
        raise RuntimeConflictError(f"定时轮次已到时限，不能启动子代理：run_id={task.id}")
    if is_retired_audit_run(task):
        raise RuntimeConflictError(f"retired_audit_run: 旧 /audit 任务不能再启动：run_id={task.id}。可通过原任务记录查阅历史。")
    if recovery_count(task, "recovery_history_unknown_count"):
        raise RunnerRecoveryHistoryUnknownError(
            f"runner attempt requires recovery history review: run_id={task.id}"
        )
    # 显式暂停或已落盘未投影的控制挡住预留与最终激活；只有精确恢复发布 PENDING 后才可再启动。
    if task_control_blocks_execution(task):
        raise RuntimeConflictError(
            f"runner attempt not allowed under task control: run_id={task.id} status={task.status}"
        )
    if (
        task_status_in(task.status, SUBAGENT_RECOVERY_CLOSED_STATUSES)
        and not resumable_user_stop
    ):
        raise RuntimeConflictError(
            f"runner attempt not allowed for terminal run: run_id={task.id} "
            f"status={task.status}"
        )


def _reactivate_user_stopped_conversation_link(
    manager: object,
    task: SubAgentTask,
) -> None:
    """Move only the exact user-stopped child link back to active before its runner starts."""

    attrs = getattr(task, "attributes", {}) or {}
    if not isinstance(attrs, dict):
        return
    thread_id = str(attrs.get("conversation_thread_id") or "").strip()
    parent_task_id = str(attrs.get("conversation_task_id") or "").strip()
    if not thread_id and not parent_task_id:
        return
    if not thread_id or not parent_task_id:
        raise RuntimeError("user-stopped run has incomplete conversation identity")
    store = getattr(manager, "conversation_store", None)
    update = getattr(getattr(store, 'tasks', None), 'update_status', None)
    if not callable(update):
        raise RuntimeError("conversation store cannot reactivate a user-stopped run")
    link = update(
        {
            "task_id": str(task.id or ""),
            "status": "active",
            "expected_status": "cancelled",
        }
    )
    if link is None or str(getattr(link, "thread_id", "") or "") != thread_id:
        raise RuntimeError("user-stopped conversation run link could not be reactivated")


# LLM: 原创建锁与准备/控制共用；canonical mutate 只放弃显式旧 attempt，不能用旧快照清掉后来激活的 ID。
# 函数用途: 登记一个执行轮已放弃，仅当它仍是当前轮时清空指针，保留其它并发状态。
def abandon_runner_attempt(
    manager: object,
    run_id: str,
    attempt_id: str,
    *,
    reason: str = "",
) -> SubAgentTask:
    with manager.creation_guard():
        normalized = str(attempt_id or "").strip()
        if not normalized:
            return manager.load(run_id)

        # LLM: reducer 只操作最新 task 的 attempt 字段；不能在 canonical 锁里重新读取或获取 creation 锁。
        # 函数用途: 合并旧轮废弃记录，同时保护已经换代的新活动轮。
        def abandon(task: SubAgentTask) -> None:
            if normalized not in task.runner_abandoned_attempt_ids:
                task.runner_abandoned_attempt_ids.append(normalized)
            if task.runner_active_attempt_id == normalized:
                task.runner_active_attempt_id = ""
            task.updated_at = time.time()

        task = manager.mutate(run_id, abandon)
        if reason:
            manager.actions._append_task_work_log(
                task,
                f"runner_attempt: abandon attempt_id={normalized} reason={reason}",
            )
        return task


# LLM: Dead-runner supervision must reconcile the exact runtime.db attempt before
# it clears the task-file attempt and exposes the run to auto-start. A natural
# AgentRun terminal event is a monotonic closeout fact that must be projected,
# never treated as permission to rerun; recovery-generated terminal events stay
# requeueable. Keep create_attempt's duplicate/UNKNOWN fences intact.
# 函数用途: 核对子代理旧执行轮是否已安全封存；自然完成的轮次交给任务投影补写，真正崩溃的轮次才允许重新排队。
def reconcile_dead_runner_attempt(
    manager: object,
    run_id: str,
    attempt_id: str,
    *,
    reason: str = "",
) -> dict[str, object]:
    repo = getattr(manager, "runtime_db", None)
    normalized_attempt_id = str(attempt_id or "").strip()
    if repo is None or not normalized_attempt_id:
        return {"ready": True, "reason": "legacy_unmanaged"}
    run = repo.agent_run_for_run_id(str(run_id or "").strip())
    if run is None:
        task = manager.load(run_id)
        authority = task.attributes.get("runtime_authority")
        if not authority:
            return {"ready": True, "reason": "legacy_unregistered"}
        # 登记过、现在却查不到，是运行记录丢了：不知道它做到哪一步，按失败交还上级，不重跑。
        repo.register_lost_attempt(
            {**authority, "run_id": run_id, "attempt_id": normalized_attempt_id}, started_at=task.created_at,
            owner_id=task.owner, thread_id=str(task.attributes.get("conversation_thread_id") or ""), role=task.role)
        return {"ready": False, "reason": "runtime_records_lost", "terminal_projection": {
            "runtime_status": "failed", "runtime_reason": "runtime_records_lost",
            "message": "运行记录文件坏了，查不到这个子代理坏掉之前做到哪一步，结果未知；没有自动重做，需要时请先核对再重新派。",
        }}
    current_attempt_id = str(run["current_attempt_id"] or "").strip()
    if current_attempt_id != normalized_attempt_id:
        return {
            "ready": False,
            "reason": "runtime_attempt_mismatch",
            "current_attempt_id": current_attempt_id,
        }
    recovery_block = repo.agent_run_recovery_block_for_run_id(run_id)
    if recovery_block is not None:
        return {
            "ready": False,
            "reason": str(
                recovery_block.get("reason") or "authority_recovery_blocked"
            ),
            "recovery_block": recovery_block,
        }
    attempt = repo.get_attempt(normalized_attempt_id)
    status = str(attempt["status"] or "").strip() if attempt is not None else ""
    terminal_projection = _runtime_terminal_projection_fact(
        repo,
        normalized_attempt_id,
        run_status=str(run["status"] or "").strip(),
        attempt_status=status,
    )
    if terminal_projection is not None:
        return {
            "ready": False,
            "reason": "runtime_terminal_projection_required",
            "status": status,
            "terminal_projection": terminal_projection,
        }
    safe_statuses = {"pending", "done", "failed", "cancelled", "recovered"}
    if status in safe_statuses:
        return {"ready": True, "reason": "runtime_attempt_safe", "status": status}
    if status != "running":
        return {
            "ready": False,
            "reason": "runtime_attempt_not_reclaimable",
            "status": status,
        }
    result = repo.reclaim_orphaned_attempt(
        normalized_attempt_id,
        operator="subagent-supervision",
        reason=str(reason or "dead_runner_recovery"),
    )
    recovery_block = repo.agent_run_recovery_block_for_run_id(run_id)
    if recovery_block is not None:
        return {
            "ready": False,
            "reason": str(
                recovery_block.get("reason") or "authority_recovery_blocked"
            ),
            "recovery_block": recovery_block,
            "reclaim": result,
        }
    current = repo.agent_run_for_run_id(run_id)
    current_id = (
        str(current["current_attempt_id"] or "").strip()
        if current is not None
        else ""
    )
    if current_id != normalized_attempt_id:
        return {
            "ready": False,
            "reason": "runtime_attempt_changed_during_reclaim",
            "current_attempt_id": current_id,
            "reclaim": result,
        }
    attempt = repo.get_attempt(normalized_attempt_id)
    status = str(attempt["status"] or "").strip() if attempt is not None else ""
    ready = status in safe_statuses
    return {
        "ready": ready,
        "reason": (
            "runtime_attempt_safe"
            if ready
            else str(result.get("reason") or "runtime_attempt_busy")
        ),
        "status": status,
        "reclaim": result,
    }


# LLM: RuntimeDB terminal rows alone are not enough to close a logical child:
# explicit follow-up and source-worker slices may legitimately reopen a terminal
# AgentRun. Only the natural model-turn closeout event carries runtime_status and
# therefore proves that this stale RUNNING task projection missed its finalizer.
# 函数用途: 从当前 attempt 的追加式事件里提取“模型轮已自然结束、任务文件尚未补写”的精确恢复事实。
def _runtime_terminal_projection_fact(
    repo: object,
    attempt_id: str,
    *,
    run_status: str,
    attempt_status: str,
) -> dict[str, object] | None:
    normalized_run_status = str(run_status or "").strip().lower()
    normalized_attempt_status = str(attempt_status or "").strip().lower()
    if normalized_run_status not in {"done", "failed", "cancelled"}:
        return None
    if normalized_attempt_status != normalized_run_status:
        return None
    events_for_attempt = getattr(repo, "events_for_attempt", None)
    if not callable(events_for_attempt):
        return None
    events = list(events_for_attempt(attempt_id, limit=500) or [])
    for event in reversed(events):
        if str(event.get("event_type") or "") != "agent_run.completed":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return None
        runtime_status = str(payload.get("runtime_status") or "").strip()
        if not runtime_status:
            # reclaim_orphaned_attempt also settles AgentRun, but that event is
            # a recovery fence rather than proof that the model turn finished.
            return None
        return {
            "event_id": str(event.get("event_id") or ""),
            "run_status": normalized_run_status,
            "attempt_status": normalized_attempt_status,
            "runtime_status": runtime_status,
            "runtime_reason": str(payload.get("runtime_reason") or ""),
            "runtime_source": str(payload.get("runtime_source") or ""),
            "turn_end_reason": str(payload.get("turn_end_reason") or ""),
            "tool_rounds": max(0, int(payload.get("tool_rounds") or 0)),
        }
    return None


# LLM: managed 激活依赖 DB 原子条件；文件预留先验证再由 canonical reducer 消费，缺记录不得降级。
# 函数用途: 领取或核对本次准确执行身份，阻止迟到启动重新打开被停止的旧轮或新轮。
def _runtime_attempt_identity(
    manager: object, task: SubAgentTask, expected_attempt_id: str | None,
) -> tuple[str, str]:
    """受管派工只激活预留轮；同步入口未预留时沿原生命周期领取。

    返回数据库 attempt 与原 task 身份。显式预留遇到缺失记录必须拒绝，
    不能降级；无数据库模式核对原文件身份，消费由后续同次任务提交完成。
    """
    repo = getattr(manager, "runtime_db", None)
    if repo is None:
        from ..file_runner_start import assert_file_runner_attempt

        if expected_attempt_id is not None:
            assert_file_runner_attempt(task, expected_attempt_id, pending_only=True)
            return expected_attempt_id, ""
        if task.runner_active_attempt_id:
            raise RuntimeConflictError("文件执行轮仍在运行，不能重复启动")
        return _framework_new_id("attempt_id"), ""
    run_id = str(task.id or "").strip()
    if not run_id:
        return "", ""
    row = repo.agent_run_for_run_id(run_id)
    if row is None:
        if expected_attempt_id is not None:
            raise RuntimeError("预留执行轮缺少原 RuntimeDB run")
        return "", ""
    attempt = repo.create_attempt(
        str(row["agent_run_id"]),
        reuse_pending=True,
        reject_running=True,
        expected_pending_attempt_id=expected_attempt_id,
    )
    task_id = _runtime_authority_task_id(task) or repo.task_id_for_run_id(run_id)
    return str(attempt["attempt_id"] or ""), task_id


def _runtime_authority_task_id(task: SubAgentTask) -> str:
    attrs = getattr(task, "attributes", {})
    if not isinstance(attrs, dict):
        return ""
    authority = attrs.get("runtime_authority")
    if not isinstance(authority, dict):
        return ""
    return str(authority.get("task_id") or "").strip()


# LLM: 插话持久操作经 guidance 领域组件； Attempt recovery may transfer only receipt states that never reached provider I/O. The
# ConversationStore owns the atomic mailbox transition; this lifecycle seam supplies exact dead
# attempt ids from RuntimeDB and persists only a bounded diagnostic projection on the task.
# 函数用途: 子代理启动恢复轮次前，安全接续尚未提交模型的用户插话并记录恢复数量。
def _recover_unsubmitted_agent_guidance(
    manager: object,
    task: SubAgentTask,
    recovered_attempt_id: str,
) -> None:
    store = getattr(manager, "conversation_store", None)
    rebind = getattr(getattr(getattr(store, 'guidance', None), 'recovery', None), 'rebind_unsubmitted', None)
    dead_attempt_ids = _rebindable_previous_attempt_ids(
        manager,
        task,
        recovered_attempt_id,
    )
    if not callable(rebind) or not dead_attempt_ids:
        return
    summary = rebind(
        "agent_run",
        str(task.id or ""),
        dead_turn_ids=dead_attempt_ids,
        recovered_turn_id=recovered_attempt_id,
    )
    if int(summary.get("errors") or 0) > 0:
        raise DataCorruptionError(
            f"subagent guidance recovery failed: run_id={task.id} "
            f"errors={summary.get('errors')}"
        )
    if not any(
        int(summary.get(key) or 0) > 0
        for key in ("rebound", "legacy_submission_unknown", "submitted_unknown")
    ):
        return
    attributes = dict(getattr(task, "attributes", {}) or {})
    attributes["guidance_recovery"] = {
        "recovered_attempt_id": recovered_attempt_id,
        "dead_attempt_ids": list(dead_attempt_ids),
        "rebound": int(summary.get("rebound") or 0),
        "legacy_submission_unknown": int(
            summary.get("legacy_submission_unknown") or 0
        ),
        "submitted_unknown": int(summary.get("submitted_unknown") or 0),
        "observed_at": time.time(),
    }
    task.attributes = attributes


# LLM: UNKNOWN/running/pending attempts are deliberately excluded: their provider or execution
# outcome is not proven dead. RuntimeDB ancestry outranks task-file abandoned projections, while
# unmanaged mode may use only its explicit abandoned-attempt ledger.
# 函数用途: 列出同一子代理中已安全结束、允许把未提交插话接到新轮次的旧 attempt。
def _rebindable_previous_attempt_ids(
    manager: object,
    task: SubAgentTask,
    recovered_attempt_id: str,
) -> tuple[str, ...]:
    recovered = str(recovered_attempt_id or "").strip()
    repo = getattr(manager, "runtime_db", None)
    if repo is None:
        return tuple(
            sorted(
                {
                    str(item or "").strip()
                    for item in task.runner_abandoned_attempt_ids
                    if str(item or "").strip() and str(item or "").strip() != recovered
                }
            )
        )
    run = repo.agent_run_for_run_id(str(task.id or "").strip())
    if run is None:
        return ()
    safe_statuses = {"done", "failed", "cancelled", "recovered"}
    return tuple(
        str(row["attempt_id"] or "").strip()
        for row in repo.attempts_for_run(str(run["agent_run_id"] or "").strip())
        if str(row["attempt_id"] or "").strip() != recovered
        and str(row["status"] or "").strip().lower() in safe_statuses
    )


_LOG = logging.getLogger(__name__)
_PARENT_SETTLE_STATUSES = frozenset({"BLOCKED", "PLANNING", "PENDING"})
# 每轮同一 owner 结清候选条数上限。
_STALE_ELIGIBILITY_PAGE_LIMIT_COUNT = 16
# 兼容旧投影的目录兜底最短间隔（秒），日常只看当前索引。
_STALE_PROJECTION_REFRESH_SECONDS = 7200


@dataclass
class _StaleEligibilityCursor:
    runtime: str | None = ""
    membership: str | None = ""
    directory: dict | None = field(default_factory=dict)
    remaining: deque = field(default_factory=deque)


class _NotQuiet(Exception):
    """非终态、在途或身份不匹配，退出 reducer，不写规范版本。"""


def _quiet_child_binding(task, owner_id):
    from ...common.subprocess_admission import runner_attempt_occupies_slot
    from ...concurrency.interrupt import is_interruptible_registered
    from ...runtime_db.current_obligations import ChildBinding
    from ...tooling.process_registry import observed_process_identity_gone
    from .persistence.locator_hygiene import _pending_obligation
    from .runtime_closeout import pending_closeout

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
    abandoned = task.runner_abandoned_attempt_ids or ()
    if len(abandoned) > 64 or len(task.capability_requests) > 64:
        raise _NotQuiet
    if any(capability_request_requires_parent_resolution(req.status) for req in task.capability_requests):
        raise _NotQuiet
    for candidate in (attempt, *abandoned):
        if candidate and (runner_attempt_occupies_slot(task.id, candidate)
                          or is_interruptible_registered(f"subagent-runner-attempt:{task.id}:{candidate}")):
            raise _NotQuiet
    start = attrs.get("background_start") or {}
    if start and start.get("status") not in {"completed", "failed", "cancelled", "exited"}:
        raise _NotQuiet
    session = attrs.get("runner_session") or {}
    history = attrs.get("runner_session_history") or ()
    if len(history) > 64 or session and session.get("attempt_id") != attempt:
        raise _NotQuiet
    sessions = [*history, session] if session else history
    for prior in sessions:
        ended = prior.get("ended_at")
        if (prior.get("run_id") != task.id or not prior.get("attempt_id")
                or prior.get("status") not in {"completed", "failed"} or type(ended) not in (int, float)
                or not math.isfinite(ended) or ended <= 0 or ended < prior.get("started_at", 0)):
            raise _NotQuiet
    if sessions or start or attrs.get("cancel_subagents"):
        from ..cancellation import legacy_runner_exit_basis

        basis = legacy_runner_exit_basis(task)
        if (not basis or not basis.complete
                or any(not observed_process_identity_gone(pid, birth) for pid, birth in basis.hosts)):
            raise _NotQuiet
    return ChildBinding(owner_id, authority["task_id"], authority["task_run_id"], authority["agent_run_id"],
                        task.id, attempt, task.parent_id, task.root_id, task.status in _PARENT_SETTLE_STATUSES)


def _reconcile_quiet_child(agent, key, home):
    from ...conversation.store_wake_publication import _task_index_guard, root_wake_pending
    from ...runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES, RUN_STATUS_LEGACY_CREATED
    from ...runtime_db.schema import runtime_evidence_paths
    from ..cancellation import CancelSubagentTaskRequest, _close_projection
    from .persistence.projections import repair_terminal_projection
    from .runtime_closeout import closeout_target_run_status

    manager = agent.subagents
    repo = manager.runtime_db
    task = manager.load(key)
    if task.id != key or task.status not in _PARENT_SETTLE_STATUSES | SUBAGENT_TERMINAL_STATUSES:
        return
    binding = _quiet_child_binding(task, agent.home_paths.owner_id)
    prior = repo.quiet_child_status(binding)
    target = "cancelled" if task.status in _PARENT_SETTLE_STATUSES else closeout_target_run_status(None, None, task)
    if prior is None or not target or (prior in AGENT_RUN_TERMINAL_STATUSES and prior != target):
        return
    storage = agent.conversation_store.storage

    def confirm(current):
        if (current.status != task.status or _quiet_child_binding(current, binding.owner_id) != binding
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


def _stale_candidates(manager, home, cursor, limit):
    from ...user_space.directory_paging import directory_page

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
    from .persistence.locator_hygiene import read_projection_object
    from .persistence.projections import MAX_PROJECTION_STATE_CHECK_BYTES

    directory = home / "agents" / key
    if directory.is_symlink() or not directory.is_dir():
        return False
    row = read_projection_object(directory / "state.json", optional=True, max_bytes=MAX_PROJECTION_STATE_CHECK_BYTES)
    return row.get("status") in _PARENT_SETTLE_STATUSES | {"RUNNING"} and row.get("run_id") == key


def _persistence_for_orphan_check(manager: object) -> Any:
    try:
        return manager.persistence
    except AttributeError:
        return "absent"


def _stale_cursor_of(service: Any) -> Any:
    try:
        cursor = service._stale_eligibility_cursor
    except AttributeError:
        return "absent"
    return "absent" if cursor is None else cursor


def _service_workspace_empty(service: Any) -> bool:
    if service == "absent":
        return False
    try:
        checker = service.workspace_has_no_subagents
    except AttributeError:
        checker = "absent"
    if checker == "absent":
        return False
    return bool(checker(verify_disk=False))


def advance_stale_eligibility(agent, *, deadline, limit=_STALE_ELIGIBILITY_PAGE_LIMIT_COUNT):
    """True 表示还欠一页；一个 owner 的原巡检单飞，冷重启重新取当前索引。"""
    from ...common.opaque_id import validate_opaque_id
    from ...runtime_db.execution_mode import ExecutionMode

    manager = getattr(agent, "subagents", None)
    if getattr(manager, "execution_mode", None) is not ExecutionMode.MANAGED:
        return False
    home = Path(agent.home_paths.owner_home_dir)
    if manager.owner_home_dir != str(home) or manager.runtime_db is None:
        return False
    service = _persistence_for_orphan_check(manager)
    raw_cursor = _stale_cursor_of(service)
    cursor = None if raw_cursor == "absent" else raw_cursor
    if cursor is None and _service_workspace_empty(service):
        return False
    if not step_real_path(manager.workspace).is_relative_to(step_real_path(home)):
        return False
    if cursor is None:
        cursor = _StaleEligibilityCursor()
        # 只有旧版本留下的投影可能完全不在两个当前索引里。每个实例启动一次，兜底不早于两小时。
        if time.monotonic() < getattr(service, "_stale_projection_scan_at", 0):
            cursor.directory = None
        service._stale_eligibility_cursor = cursor
    limit = max(1, min(limit, _STALE_ELIGIBILITY_PAGE_LIMIT_COUNT))
    if time.monotonic() >= deadline:
        return True
    if not cursor.remaining:
        scanning = cursor.directory is not None
        _stale_candidates(manager, home, cursor, limit)
        if scanning and cursor.directory is None:
            service._stale_projection_scan_at = time.monotonic() + _STALE_PROJECTION_REFRESH_SECONDS
    for _ in range(min(limit, len(cursor.remaining))):
        if time.monotonic() >= deadline:
            break
        key, projection_only = cursor.remaining.popleft()
        try:
            if not projection_only or _stale_projection(home, key):
                _reconcile_quiet_child(agent, validate_opaque_id(key, kind="run_id"), home)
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


# LLM: Gateway 孤儿回收的子代理残留段：一页 RUNNING 候选来自本地运行索引的状态成员（有界、按 run_id 续读），
#   逐条在原创建锁内复核后收口；创建锁忙或到期就停在已处理的最后一条，下片接着读，不在锁外等待。
#   只处理托管且工作区位于本 owner home 下的管理器；索引覆盖不全时结束本轮，等下个回收周期，不在规划拍里热重试。
# 函数用途: 推进一页僵尸子代理结清，返回下一页游标；None 表示本轮已走完或本工作区不在 Gateway 权威范围内。
def settle_orphaned_running_page(
    manager: object,
    *,
    owner_home: object,
    after: str,
    deadline: float,
    limit: int,
    stale_after_seconds: object = None,
) -> str | None:
    from ...common.owner_write_errors import SubagentCreationGuardBusy
    from ...runtime_db.execution_mode import ExecutionMode
    from .persistence.run_index import SubagentRunIndexUnavailable

    if getattr(manager, "runtime_db", None) is None or getattr(manager, "execution_mode", None) is not ExecutionMode.MANAGED:
        return None
    if _service_workspace_empty(_persistence_for_orphan_check(manager)):
        return None
    try:
        if not Path(manager.workspace).resolve().is_relative_to(Path(str(owner_home)).resolve()):
            return None
    except (OSError, TypeError, ValueError):
        return None
    quiet_seconds = _orphan_quiet_seconds(stale_after_seconds)
    try:
        page = manager.persistence.run_index.candidate_page(
            statuses=(TaskStatus.RUNNING.value,), after=after, limit=limit, tolerate_pending=True,
        )
    except SubagentRunIndexUnavailable:
        return None
    cursor = after
    for run_id in page.run_ids:
        if time.monotonic() >= deadline:
            return cursor
        try:
            settle_orphaned_running_run(manager, run_id, stale_after_seconds=quiet_seconds)
        except SubagentCreationGuardBusy:
            return cursor
        except Exception:  # noqa: BLE001 单条坏记录只记诊断并跳过，不能卡住同页其它残留
            logging.getLogger(__name__).warning("orphaned running settle deferred run_id=%s", run_id, exc_info=True)
        cursor = run_id
    return page.after or None


# LLM: 只结清“执行者已退出、运行却仍挂 RUNNING”的托管子代理，证明全部取结构化事实并在同一把创建锁内复核：
#   - runner 会话仍是 starting/running 属崩溃形态，归死执行者监督（续派或按运行账补投影），这里不抢，避免把可续跑的运行判失败；
#   - 有新鲜心跳、未过期的后台启动预留、待重放的收口事实或待处理的停止/暂停控制都不动；
#   - 运行账仍有在册执行轮（running/pending）先交原孤儿 attempt 回收封存；unknown 等 recovery_block 只能人工恢复；
#   - 运行账已收口/已回收（proof=runtime_terminal），或任务上已没有活动执行轮（proof=runner_absent），且静默超过部署阈值才收口。
#   运行账已按完成收口（run=done、当前执行轮不是 failed/cancelled）时按 DONE 补齐投影，与 capability_auto_sweep
#   的运行账终态补投影同一口径；其余沿原结果服务按 FAILED 落账（不进自动重跑名单）。运行账已是终态时把读到的终态
#   随结果交给收口，只核对一致、不改写运行账，父级 TaskLink 与等待中的父会话照常收到交付。
#   运行索引与 owner 名额随原保存链释放，已有产出与工件不动。
# 函数用途: 复核一个子代理是否已证明无人执行；成立时按运行账终态收口并通知父级，返回证明类别，不成立返回空串。
def settle_orphaned_running_run(manager: object, run_id: str, *, stale_after_seconds: float) -> str:
    with manager.creation_guard(blocking=False):
        task = manager.load(run_id)
        cause = _orphaned_running_proof(manager, task, now=time.time(), stale_after_seconds=stale_after_seconds)
        if cause is None:
            return ""
        manager.runner_result.record_runner_result(_orphan_settlement_params(run_id, cause))
        settled = manager.load(run_id)
        if task_status_in(settled.status, {TaskStatus.RUNNING.value}):
            return ""
        manager.actions._append_task_work_log(
            settled, f"gateway_orphan_reclaim: settled RUNNING->{settled.status} proof={cause['proof']}",
        )
        return str(cause["proof"])


# LLM: observed 是创建锁内读到的运行账终态，随结果交给收口只做一致核对；运行账未收口时为空串，按目标终态正常结算。
# 函数用途: 按无人执行证明组装孤儿收口结果：运行账已完成的补 DONE（未经核验、无失败码），其余 FAILED + 结构化原因码。
def _orphan_settlement_params(run_id: str, cause: dict[str, Any]) -> Any:
    from ...contracts.errors import error_contract
    from ...runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from ..manager_runner_result_payload import RecordRunnerResultParams

    run_status = str(cause["runtime_run_status"])
    observed = run_status if run_status in AGENT_RUN_TERMINAL_STATUSES else ""
    if run_status == "done" and cause["runtime_attempt_status"] not in {"failed", "cancelled"}:
        return RecordRunnerResultParams(
            run_id=run_id, dry_run=False, ok=True,
            message=f"Gateway 孤儿回收：运行账已按完成收口，执行者已退出（静默 {cause['quiet_seconds']} 秒）；"
                    "已按运行账补齐完成投影，产出未经核验。",
            status=TaskStatus.DONE.value, turn_end_reason="completed", verification_status="UNVERIFIED",
            observed_run_status=observed,
        )
    code = "SUBAGENT_RUNNER_ORPHAN_SETTLED"
    hint = error_contract(code).recovery_hint
    return RecordRunnerResultParams(
        run_id=run_id, dry_run=False, ok=False,
        message=f"{code}：执行者已退出，运行静默 {cause['quiet_seconds']} 秒仍停在 RUNNING（{cause['proof']}）。{hint}",
        status=TaskStatus.FAILED.value, turn_end_reason="error", verification_status="UNVERIFIED",
        failure_type=FailureType.STATUS_FAILED.value, error_code=code,
        error_details={"phase": "gateway_orphan_reclaim", "cause": cause, "next_action": hint},
        observed_run_status=observed,
    )


# 函数用途: 只读判定一条 RUNNING 子代理的无人执行证明，返回结构化原因；任何一项不成立返回 None。
def _orphaned_running_proof(
    manager: object, task: SubAgentTask, *, now: float, stale_after_seconds: float,
) -> dict[str, object] | None:
    from ...runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from ..process_control import background_start_record_stale
    from ..runner_session_liveness import has_fresh_runner_session, runner_session_of
    from .runtime_closeout import pending_closeout

    repo = getattr(manager, "runtime_db", None)
    if repo is None or not task_status_in(task.status, {TaskStatus.RUNNING.value}):
        return None
    if pending_closeout(task) is not None or task_control_blocks_execution(task):
        return None
    session = runner_session_of(task)
    session_status = str(session.get("status") or "").strip()
    if session_status in {"starting", "running"} or has_fresh_runner_session(task, now=now):
        return None
    attrs = task.attributes if isinstance(task.attributes, dict) else {}
    start = attrs.get("background_start")
    start = start if isinstance(start, dict) else {}
    if str(start.get("status") or "").strip() in {"reserved", "launching", "running"} \
            and not background_start_record_stale(task, start):
        return None
    quiet_since = max(_orphan_timestamp(value) for value in (
        session.get("heartbeat_at"), session.get("ended_at"), start.get("updated_at"),
        getattr(task, "updated_at", 0.0), getattr(task, "heartbeat_at", 0.0),
    ))
    if now - quiet_since < stale_after_seconds:
        return None
    run_id = str(task.id or "").strip()
    active_attempt = str(getattr(task, "runner_active_attempt_id", "") or "").strip()
    run = repo.agent_run_for_run_id(run_id)
    run_status = attempt_status = ""
    if run is not None:
        if repo.agent_run_recovery_block_for_run_id(run_id) is not None:
            return None
        current = str(run["current_attempt_id"] or "").strip()
        attempt = repo.get_attempt(current) if current else None
        attempt_status = str(attempt["status"] or "").strip() if attempt is not None else ""
        run_status = str(run["status"] or "").strip()
        if attempt_status in {"running", "pending"}:
            return None
    if run_status in AGENT_RUN_TERMINAL_STATUSES or attempt_status in {"done", "failed", "cancelled", "recovered"}:
        proof = "runtime_terminal"
    elif not active_attempt:
        proof = "runner_absent"
    else:
        return None
    return {
        "proof": proof,
        "runtime_run_status": run_status or ("unregistered" if run is None else ""),
        "runtime_attempt_status": attempt_status,
        "runner_session_status": session_status or "absent",
        "quiet_seconds": int(now - quiet_since),
    }


# 函数用途: 取部署键 lease_stale_without_heartbeat_seconds 作静默阈值；缺失或非正数时用随包缺省值。
def _orphan_quiet_seconds(configured: object) -> float:
    if type(configured) in (int, float) and configured > 0:
        return float(configured)
    from ...settings.defaults import default_config_int

    return float(default_config_int("lease_stale_without_heartbeat_seconds"))


def _orphan_timestamp(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _persist_runtime_task_id(task: SubAgentTask, task_id: str) -> None:
    """回填权威链 task_id 到任务属性（旧 run 在 prepare 时补全，run scope 读取）。"""
    attributes = dict(getattr(task, "attributes", {}) or {})
    authority = attributes.get("runtime_authority")
    authority = dict(authority) if isinstance(authority, dict) else {}
    authority["task_id"] = task_id
    attributes["runtime_authority"] = authority
    task.attributes = attributes


def _record_runner_recovery_preflight(task: SubAgentTask, strategy: object, previous_status: str) -> None:
    attributes = dict(getattr(task, "attributes", {}) or {})
    attributes["runner_recovery_preflight"] = {
        "recovery_refs": list(getattr(strategy, "recovery_refs", []) or []),
        "runner_instruction": str(getattr(strategy, "runner_instruction", "") or ""),
        "previous_status": previous_status,
        "observed_at": time.time(),
    }
    task.attributes = attributes
