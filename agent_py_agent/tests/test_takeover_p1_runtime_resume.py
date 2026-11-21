from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from threading import get_ident

import pytest

from agent_py_agent.agent.agent_core import runtime_mixin
from agent_py_agent.agent.runtime_context import ThreadLocalAgentAttribute, current_subagent_run_id
from agent_py_agent.agent.settings.model_scope import (
    model_dependency_lifetime,
    model_dependency_lifetime_active,
)

_OWNER = ContextVar("test_runtime_owner")


class _Agent(runtime_mixin.SimpleAgentRuntimeMixin):
    _current_user_prompt = ThreadLocalAgentAttribute("_current_user_prompt")


@pytest.mark.parametrize("ending", ["result", "error", "close"])
def test_turn_scope_reenters_on_another_thread_without_leaking(monkeypatch, ending):
    effects = []

    def run(agent, prompt, params, *, park):
        assert park
        with model_dependency_lifetime(agent):
            agent._current_user_prompt = prompt
            assert current_subagent_run_id(agent) == ""
            effects.append(("start", _OWNER.get(), get_ident()))
            try:
                result = yield prompt
                assert result == prompt
                effects.append(("effect", _OWNER.get(), get_ident()))
                return result
            finally:
                assert model_dependency_lifetime_active(agent)
                assert not copy_context().run(model_dependency_lifetime_active, agent)
                assert agent._current_user_prompt == prompt
                effects.append(("finish", _OWNER.get(), get_ident()))

    monkeypatch.setattr(runtime_mixin, "_run_scoped_steps", run)
    agent_a, agent_b = _Agent(), _Agent()
    token = _OWNER.set("A")
    try:
        turn_a = agent_a.run_steps("a")
    finally:
        _OWNER.reset(token)
    token = _OWNER.set("B")
    try:
        turn_b = agent_b.run_steps("b")
        assert next(turn_a) == "a"
        assert next(turn_b) == "b"
        assert _OWNER.get() == "B"
        assert not hasattr(agent_a, "_current_user_prompt")
        assert not hasattr(agent_b, "_current_user_prompt")
    finally:
        _OWNER.reset(token)

    def finish_from_worker():
        sentinel = "worker"
        agent_a._current_user_prompt = sentinel
        if ending == "result":
            with pytest.raises(StopIteration) as stop:
                turn_a.send("a")
            assert stop.value.value == "a"
        elif ending == "error":
            with pytest.raises(InterruptedError, match="cancelled"):
                turn_a.throw(InterruptedError("cancelled"))
        else:
            turn_a.close()
        assert agent_a._current_user_prompt == sentinel
        assert not model_dependency_lifetime_active(agent_a)
        turn_a.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(finish_from_worker).result(timeout=5)
    turn_b.close()
    assert [(phase, owner) for phase, owner, _ in effects] == [
        ("start", "A"),
        ("start", "B"),
        *([("effect", "A")] if ending == "result" else []),
        ("finish", "A"),
        ("finish", "B"),
    ]
    assert effects[0][2] != effects[-2][2]
