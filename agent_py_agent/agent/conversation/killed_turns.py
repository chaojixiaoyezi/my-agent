"""网关被强杀时正在跑的后台一步（例如子代理做完以后的汇总）：执行账逐项核对，没有说不清的操作就交还，原唤醒接着做完。

前台提问由请求恢复核对，定时轮次由调度恢复核对，都不在这里处理。
不核对就停在“结果未知”：要等本人再说一句话，或者满 24 小时才会继续，期间他收不到任何消息。
"""
from __future__ import annotations

import logging
import sqlite3

from ..runtime_errors import DataCorruptionError

_LOGGER = logging.getLogger(__name__)


def resume_killed_background_turns(agent) -> None:
    """处理已由死亡证明标成未知的后台一步；核不清的保持未知，下次再核对。"""
    repo = agent.subagents.runtime_db
    for step in repo.killed_background_steps():
        try:
            result = _hand_back(agent, repo, step)
        # keep: 单条消息或执行记录损坏只挂起这一步，其他待核对的任务继续。
        except (OSError, sqlite3.Error, DataCorruptionError, ValueError) as exc:
            result = {"status": "unreadable", "reason": type(exc).__name__}
        _LOGGER.warning("BACKGROUND_KILLED_TURN run=%s status=%s reason=%s",
                        step["run_id"], result["status"], result.get("reason", ""))
    _resume_unanswered_summaries(agent, repo)


# 函数用途: 执行已结账、答复还没存下时，只从仍待处理的唤醒找被中断的汇总。
def _resume_unanswered_summaries(agent, repo) -> None:
    from .background_delivery import cached_owner_delivery
    from .models import SUBAGENT_LIFECYCLE_WAKE_REASONS

    store = agent.conversation_store
    waiting = {}
    for wake in store.wakes.pending(limit=0):
        if wake.root_task_id:
            waiting.setdefault((wake.thread_id, wake.root_task_id), []).append(wake)
    for (thread_id, task_id), signals in waiting.items():
        if any(cached_owner_delivery(wake) is not None for wake in signals):
            continue
        try:
            for wake in signals:
                if wake.reason not in SUBAGENT_LIFECYCLE_WAKE_REASONS:
                    continue
                step = _abandoned_summary(store, repo, wake)
                if step is None:
                    continue
                link = store.tasks.load(task_id)
                if link is not None and link.thread_id == thread_id and link.status == "completed":
                    _reopen_if_unanswered(agent, step, link, signals)
                break
        # keep: 单条唤醒的凭据读不清时不重开任务，保留原账供下次核对。
        except (OSError, sqlite3.Error, DataCorruptionError, ValueError, LookupError) as exc:
            _LOGGER.warning("BACKGROUND_SUMMARY_UNREADABLE task=%s error=%s", task_id, type(exc).__name__)


# 函数用途: 用在途唤醒、失主租约和当前执行三方的编号核实同一次无工具汇总，不重放已做过的操作。
def _abandoned_summary(store, repo, wake):
    from ..runtime_db.repository import attempt_row_invocation_source
    from .runtime import _background_claim_scope_id
    from .store_io import read_json_object_report
    from .store_wake_attempts import WAKE_ATTEMPTS_SCHEMA, _in_flight_abandoned

    ledger, error = read_json_object_report(store.storage.wake_attempt_path(wake.wake_signal_id),
                                            context="conversation.wake_attempts.read")
    if error:
        raise DataCorruptionError(f"唤醒尝试账不可读 {wake.wake_signal_id}")
    flight = ledger.get("in_flight")
    if (ledger.get("schema") != WAKE_ATTEMPTS_SCHEMA or ledger.get("wake_signal_id") != wake.wake_signal_id
            or ledger.get("thread_id") != wake.thread_id or not _in_flight_abandoned(flight)):
        return None
    scope = _background_claim_scope_id(store, wake.thread_id, wake.root_task_id) or wake.thread_id
    claim, error = store.claims.load_report(wake.thread_id, claim_scope_id=scope)
    if error:
        raise DataCorruptionError(f"后台租约不可读 {scope}")
    binding = claim.get("runtime_authority")
    if (claim.get("status") != "running" or claim.get("cancel_requested") or not isinstance(binding, dict)
            or claim.get("claim_scope_id") != scope
            or claim.get("thread_id") != wake.thread_id or binding.get("schema_version") != "conversation_claim_execution.v1"
            or claim.get("task_id") != wake.root_task_id or claim.get("owner_process") != flight["owner_process"]
            or not flight.get("claim_id") or claim.get("claim_id") != flight["claim_id"]
            or binding.get("claim_id") != flight["claim_id"] or binding.get("task_id") != wake.root_task_id):
        return None
    run = repo.main_agent_run_for_task(wake.root_task_id)
    if (run is None or run["status"] != "done" or run["run_id"].startswith("srun_")
            or run["agent_run_id"] != binding.get("agent_run_id") or run["run_id"] != binding.get("run_id")
            or run["current_attempt_id"] != binding.get("attempt_id")):
        return None
    step = repo.get_attempt(run["current_attempt_id"])
    if (step is None or step["status"] != "done" or attempt_row_invocation_source(step) != "background_main_agent"
            or repo.main_agent_run_stop_fenced(wake.root_task_id) or repo.operations_for_attempt(step["attempt_id"])):
        return None
    return step


def _hand_back(agent, repo, step) -> dict:
    if repo.attempt_has_uncertain_operation_effects(step["attempt_id"]):
        return {"status": "blocked", "reason": "operation_effect_uncertain"}
    from .runtime import killed_step_carry

    # 接着做的可能是这条唤醒，也可能是目标、进度或者刚到的另一条。到哪里读它做过的事，随执行账一起交下去，谁接着做都看得到。
    link, _damaged = agent.conversation_store.tasks.load_report(step["task_id"])
    told = {"root": link.task_path, "task": step["task_id"], "attempts": step["attempts"]} if link is not None and link.task_path else None
    records = killed_step_carry(told).records if told else ()
    facts = {row["operation_id"]: {"status": row["tool_operation_status"], "operation_type": row["tool"]}
             for row in records if "operation_id" in row}
    result = repo.recover_recorded_active_turn_attempt(
        task_id=step["task_id"], run_id=step["run_id"], operator="background-killed-turn",
        recorded_operation_facts=facts, expected_attempt_id=step["attempt_id"], expected_agent_run_id=step["agent_run_id"],
        next_step_is_told={**told, "operations": list(facts)} if told else None, unless_stopped=True)
    if result["status"] == "recovered" and link is not None and link.status == "completed":
        signals = agent.conversation_store.wakes.pending(limit=0, thread_id=link.thread_id)
        _reopen_if_unanswered(agent, step, link, [wake for wake in signals if wake.root_task_id == link.task_id])
    return result


def _reopen_if_unanswered(agent, step, link, waiting) -> None:
    """这一步先把任务记成完成、再存答复，断在两者之间：任务改回进行中，原来的唤醒才会接着做，不然它会被当成过期的丢掉。

    答复已经存下的不动：冻结在唤醒上的由原来的重投补完，进了会话的只剩收尾。
    """
    from .background_delivery import cached_owner_delivery
    from .process_events import process_completion_delivery_state

    store = agent.conversation_store
    if any(cached_owner_delivery(wake) is not None for wake in waiting):
        return
    if all(process_completion_delivery_state(agent, wake) for wake in waiting):
        return  # 任务结束以后也照样处理的唤醒（后台命令退出）不靠任务状态；一条都没有的更不用改。
    # 原生历史只供下次模型读取，尚未投递用户答复。
    messages, errors = store.messages.recent_report(link.thread_id)
    if errors:
        _LOGGER.warning("BACKGROUND_SUMMARY_TRANSCRIPT_UNREADABLE task=%s count=%d", link.task_id, len(errors))
        return
    if any(message.role == "assistant" and message.metadata.get("assistant_part_id") != "native"
           and message.created_at >= step["started_at"]
           and message.metadata.get("task_id") == link.task_id for message in messages):
        return
    # 最近一页全在本次开工以后，旧版已写的答复可能被后续消息挤出窗口。按原写端的去重键核实冷热段。
    if messages and messages[0].created_at >= step["started_at"]:
        from .background_delivery import background_delivery_idempotency_key
        from .message_scan import find_message_dedupe
        from .runtime import BackgroundRunRequest

        path = store.storage.message_path(link.thread_id)
        for wake in waiting:
            request = BackgroundRunRequest(thread_id=link.thread_id, task_id=link.task_id, reason=wake.reason,
                                           wake_signal=wake.to_dict())
            key = background_delivery_idempotency_key(request)
            if find_message_dedupe(path, f"owner_delivery:{key}") is not None:
                return
    updated = store.tasks.update_status({"task_id": link.task_id, "status": "active", "expected_status": "completed"})
    if updated is not None and updated.status == "active":
        _LOGGER.warning("BACKGROUND_SUMMARY_REOPENED task=%s attempt=%s", link.task_id, step["attempt_id"])
