"""网关被强杀时正在跑的后台一步（例如子代理做完以后的汇总）：执行账逐项核对，没有说不清的操作就交还，原唤醒接着做完。

前台提问由请求恢复核对，定时轮次由调度恢复核对，都不在这里处理。
不核对就停在“结果未知”：要等本人再说一句话，或者满 24 小时才会继续，期间他收不到任何消息。
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

_LOGGER = logging.getLogger(__name__)


def resume_killed_background_turns(agent, agent_run_ids) -> None:
    """只处理刚由死亡证明标成未知的执行；核不清的保持未知。"""
    repo = agent.subagents.runtime_db
    for agent_run_id in agent_run_ids:
        run = repo.get_agent_run(agent_run_id)
        attempt_id, run_id = run["current_attempt_id"], run["run_id"]
        if (run["role"] != "main" or run_id.startswith("srun_")
                or repo.attempt_invocation_source(attempt_id) != "background_main_agent"):
            continue
        task_id = repo.get_task_run(run["task_run_id"])["task_id"]
        if repo.attempt_has_uncertain_operation_effects(attempt_id):
            result = {"status": "blocked", "reason": "operation_effect_uncertain"}
        else:
            result = repo.recover_recorded_active_turn_attempt(
                task_id=task_id, run_id=run_id, operator="background-killed-turn",
                recorded_operation_facts=_operations_the_next_step_is_told(agent, task_id),
                expected_attempt_id=attempt_id, expected_agent_run_id=agent_run_id, unless_stopped=True)
        _LOGGER.warning("BACKGROUND_KILLED_TURN run=%s status=%s reason=%s", run_id, result["status"], result.get("reason", ""))


def _operations_the_next_step_is_told(agent, task_id: str) -> dict[str, dict[str, str]]:
    """读下一步会带给模型的操作。同一任务有几条唤醒待处理时，先轮到哪条说不准，只算每条都会带上的；
    带不过去的操作不算有记录，恢复核对会因此拒绝。"""
    from .runtime import _background_active_turn_tool_calls, _background_task_continuation_fields

    store = agent.conversation_store
    told = []
    for signal in store.wakes.pending(limit=0):
        if signal.root_task_id != task_id:
            continue
        objective, task_path, _error = _background_task_continuation_fields(store, signal.thread_id, task_id)
        carry = _background_active_turn_tool_calls(
            SimpleNamespace(reason=signal.reason, task_id=task_id, wake_signal={"metadata": signal.metadata}),
            SimpleNamespace(task_objective=objective, task_path=task_path))
        told.append({row["operation_id"]: {"status": row["tool_operation_status"], "operation_type": row["tool"]}
                     for row in carry.records if "operation_id" in row})
    if not told:
        return {}
    return {key: facts for key, facts in told[0].items() if all(facts == other.get(key) for other in told)}
