"""网关被强杀时正在跑的后台一步（例如子代理做完以后的汇总）：执行账逐项核对，没有说不清的操作就交还，原唤醒接着做完。

前台提问由请求恢复核对，定时轮次由调度恢复核对，都不在这里处理。
不核对就停在“结果未知”：要等本人再说一句话，或者满 24 小时才会继续，期间他收不到任何消息。
"""
from __future__ import annotations

import logging
import sqlite3

_LOGGER = logging.getLogger(__name__)


def resume_killed_background_turns(agent) -> None:
    """处理已由死亡证明标成未知的后台一步；核不清的保持未知，下次再核对。"""
    repo = agent.subagents.runtime_db
    for step in repo.killed_background_steps():
        try:
            result = _hand_back(agent, repo, step)
        except (OSError, sqlite3.Error) as exc:
            result = {"status": "unreadable", "reason": type(exc).__name__}
        _LOGGER.warning("BACKGROUND_KILLED_TURN run=%s status=%s reason=%s",
                        step["run_id"], result["status"], result.get("reason", ""))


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
        _reopen_if_unanswered(agent, step, link)
    return result


def _reopen_if_unanswered(agent, step, link) -> None:
    """这一步先把任务记成完成、再存答复，断在两者之间：任务改回进行中，原来的唤醒才会接着做，不然它会被当成过期的丢掉。

    答复已经存下的不动：冻结在唤醒上的由原来的重投补完，进了会话的只剩收尾。
    """
    from .background_delivery import cached_owner_delivery
    from .process_events import process_completion_delivery_state

    store = agent.conversation_store
    waiting = [wake for wake in store.wakes.pending(limit=0, thread_id=link.thread_id) if wake.root_task_id == link.task_id]
    if any(cached_owner_delivery(wake) is not None for wake in waiting):
        return
    if all(process_completion_delivery_state(agent, wake) for wake in waiting):
        return  # 任务结束以后也照样处理的唤醒（后台命令退出）不靠任务状态；一条都没有的更不用改。
    if any(message.role == "assistant" and message.created_at >= step["started_at"]
           and message.metadata.get("task_id") == link.task_id for message in store.messages.recent(link.thread_id)):
        return
    store.tasks.update_status({"task_id": link.task_id, "status": "active", "expected_status": "completed"})
