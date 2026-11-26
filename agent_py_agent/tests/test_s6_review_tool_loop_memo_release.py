"""T6-18：工具循环入口中断与收尾抛错都必须释放请求私有的上下文估算 memo。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as tool_loop_service
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation import task_rejected_actions


# 函数用途: 构造可在测试里跑完一轮的最小工具循环参数。
def _params() -> ToolLoopExecuteParams:
    return ToolLoopExecuteParams(
        user_prompt="hello", memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
        tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
        write_boundary=None, task_attributes=None, request_id="req-t618", run_id="run-t618", task_id="task-t618",
        one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[], live_archive_state={},
        tool_ir_history=[],
    )


# 函数用途: 入口同步拒绝记录时被中断，memo 照样释放，延迟交付标记不残留。
def test_entry_abort_releases_memo(monkeypatch):
    params = _params()

    def interrupted(_agent, _params):
        raise InterruptedError("stopped at loop entry")

    monkeypatch.setattr(task_rejected_actions, "sync_task_rejected_actions", interrupted)
    agent = SimpleNamespace(backend=SimpleNamespace(name="fake"), config=SimpleNamespace())
    with pytest.raises(InterruptedError, match="stopped at loop entry"):
        tool_loop_service.execute_tool_loop(agent, params)
    assert params._context_estimate_memo._closed is True
    assert "_defer_assistant_delivery_confirmation" not in params.live_archive_state


# 函数用途: memo 释放之前的收尾步骤抛错时 memo 仍被释放，收尾错误照常上抛。
def test_cleanup_error_still_releases_memo(monkeypatch):
    params = _params()
    monkeypatch.setattr(tool_loop_service, "is_interrupted", lambda: False)
    monkeypatch.setattr(tool_loop_service, "_renew_exec_lock_if_held", lambda *_a, **_kw: None)
    monkeypatch.setattr(tool_loop_service, "_pending_drain_outcome",
                        lambda _agent, _params, rounds: (rounds, None, False, ""))

    # 函数用途: 一轮就给出最终回复。
    def final_turn(_agent, loop_params, _rounds, repairs):
        return tool_loop_service._ModelTurnOutcome(
            prompt="p", response=ModelResponse(text="done", backend="fake"), should_stop=True,
            retry_after_provider_response=False, provider_response_repairs=repairs, params=loop_params,
        )

    # 函数用途: 模拟 memo 释放之前的收尾步骤失败。
    def broken_cleanup(_params):
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(tool_loop_service, "_model_turn_or_retry", final_turn)
    monkeypatch.setattr(tool_loop_service, "_clear_first_turn_empty_repair", broken_cleanup)
    agent = SimpleNamespace(backend=SimpleNamespace(name="fake"), config=SimpleNamespace())
    with pytest.raises(RuntimeError, match="cleanup failed"):
        tool_loop_service.execute_tool_loop(agent, params)
    assert params._context_estimate_memo._closed is True
