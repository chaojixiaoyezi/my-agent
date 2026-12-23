"""网关被强杀时正在跑的后台一步（例如子代理做完以后的汇总）：执行账逐项核对，没有说不清的操作就交还，原唤醒接着做完。

前台提问由请求恢复核对，定时轮次由调度恢复核对，都不在这里处理。
不核对就停在“结果未知”：要等本人再说一句话，或者满 24 小时才会继续，期间他收不到任何消息。
"""
from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

_LOGGER = logging.getLogger(__name__)


def resume_killed_background_turns(agent) -> None:
    """处理已由死亡证明标成未知的后台一步；核不清的保持未知，下次再核对。"""
    repo = agent.subagents.runtime_db
    steps = repo.killed_background_steps()
    waiting = agent.conversation_store.wakes.pending(limit=0) if steps else ()
    for step in steps:
        try:
            result = _hand_back(agent, repo, step, waiting)
        except (OSError, sqlite3.Error) as exc:
            result = {"status": "unreadable", "reason": type(exc).__name__}
        _LOGGER.warning("BACKGROUND_KILLED_TURN run=%s status=%s reason=%s",
                        step["run_id"], result["status"], result.get("reason", ""))


def _hand_back(agent, repo, step, waiting) -> dict:
    if repo.attempt_has_uncertain_operation_effects(step["attempt_id"]):
        return {"status": "blocked", "reason": "operation_effect_uncertain"}
    from .runtime import killed_step_carry

    # 接着做的可能是这条唤醒，也可能是目标、进度或者刚到的另一条。读这些记录的地方随执行账一起交下去，谁接着做都看得到。
    told = _where_the_work_is_recorded(agent, step["task_id"], waiting)
    records = killed_step_carry(told, step["task_id"]).records if told else ()
    facts = {row["operation_id"]: {"status": row["tool_operation_status"], "operation_type": row["tool"]}
             for row in records if "operation_id" in row}
    return repo.recover_recorded_active_turn_attempt(
        task_id=step["task_id"], run_id=step["run_id"], operator="background-killed-turn",
        recorded_operation_facts=facts, expected_attempt_id=step["attempt_id"], expected_agent_run_id=step["agent_run_id"],
        next_step_is_told={**told, "operations": list(facts)} if told else None, unless_stopped=True)


def _where_the_work_is_recorded(agent, task_id: str, waiting) -> dict:
    """做过的工具记在任务目录和提问编号下面；编号写在这个任务还没处理的唤醒里。"""
    from .runtime import _background_active_turn_request_ids, _background_task_continuation_fields

    store, told = agent.conversation_store, {}
    for signal in waiting:
        if signal.root_task_id == task_id:
            _objective, root, _error = _background_task_continuation_fields(store, signal.thread_id, task_id)
            ids = _background_active_turn_request_ids(SimpleNamespace(wake_signal={"metadata": signal.metadata}))
            told = {"root": root or told.get("root", ""), "requests": list(dict.fromkeys((*told.get("requests", ()), *ids)))}
    return told if told.get("root") else {}
