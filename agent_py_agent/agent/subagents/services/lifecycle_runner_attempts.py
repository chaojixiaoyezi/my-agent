# 模块用途: 维护原子代理写入与收口，原执行撤权后拒绝迟到副作用。
# LLM: 子代理换轮在原创建锁内复核canonical坏历史，拒绝先于DB激活/关联恢复；reducer再次核验，联测准入与UNKNOWN。
# 模块用途: 协调执行轮的领取、恢复和精确放弃，坏账不能靠恢复指令或用户停止资格绕过。
from __future__ import annotations

"""Runner attempt lifecycle helpers for subagent runs."""

import time
from typing import Any

from ...common.id_generator import new_id as _framework_new_id
from ...runtime_db.operations import RuntimeConflictError
from ...runtime_errors import DataCorruptionError
from ..models import (
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    FailureType,
    SubAgentTask,
    TaskStatus,
    task_status_in,
)
from ..recovery_eligibility import is_retired_audit_run, user_stopped_run_is_resumable
from ..task_control import task_control_blocks_execution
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
        return {"ready": True, "reason": "legacy_unregistered"}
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
    import logging
    from pathlib import Path

    from ...common.owner_write_errors import SubagentCreationGuardBusy
    from ...runtime_db.execution_mode import ExecutionMode
    from .persistence.run_index import SubagentRunIndexUnavailable

    if getattr(manager, "runtime_db", None) is None or getattr(manager, "execution_mode", None) is not ExecutionMode.MANAGED:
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
