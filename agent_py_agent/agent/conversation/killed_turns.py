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
    return repo.recover_recorded_active_turn_attempt(
        task_id=step["task_id"], run_id=step["run_id"], operator="background-killed-turn",
        recorded_operation_facts=facts, expected_attempt_id=step["attempt_id"], expected_agent_run_id=step["agent_run_id"],
        next_step_is_told={**told, "operations": list(facts)} if told else None, unless_stopped=True)
