"""验证当前运行身份、停泊恢复与跨线程交接。"""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.action_protocol import RunScope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _RuntimeSteps, current_prompt_scope
from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
    _capture_parallel_thread_context,
    run_with_parallel_thread_context,
)
from agent_py_agent.agent.conversation.decision_observe_nonblocking import (
    NonblockingObserve,
    _execute,
)
from agent_py_agent.agent.runtime_context import (
    RunScopeBinding,
    RuntimeStepScope,
    ThreadLocalAgentAttribute,
    bind_run_scope,
    current_run_scope,
    current_subagent_attempt_id,
    current_subagent_run_id,
    current_task_attributes,
    snapshot_run_scope,
)


class _Host:
    _current_user_prompt = ThreadLocalAgentAttribute("_current_user_prompt")
    _current_run_params = ThreadLocalAgentAttribute("_current_run_params")
    _current_skill_snapshot = ThreadLocalAgentAttribute("_current_skill_snapshot")

    def __init__(self):
        self.home_paths = SimpleNamespace(owner_kind="user", owner_id="owner-a")


def test_nested_scope_restores_by_agent_and_revokes_copied_context():
    agent, other = _Host(), _Host()
    outer = RunScope(run_id="parent", attempt_id="parent-attempt")
    inner = RunScope(run_id="child", attempt_id="child-attempt", parent_run_id="parent")
    attrs = {"agent_thread_id": "child-thread"}
    with bind_run_scope(agent, RunScopeBinding(outer)):
        with pytest.raises(LookupError, match="end child"), bind_run_scope(agent, RunScopeBinding(inner, True, attrs)):
            with bind_run_scope(other, RunScopeBinding(outer)):
                assert current_run_scope(agent) is inner
                assert current_run_scope(other) is outer
                assert current_subagent_run_id(agent) == "child"
                assert current_subagent_attempt_id(agent) == "child-attempt"
                assert current_task_attributes(agent) is attrs
                copied = copy_context()
                raise LookupError("end child")
        assert current_run_scope(other) is None
        assert current_run_scope(agent) is outer
        assert current_subagent_run_id(agent) == ""
        assert copied.run(current_run_scope, agent) is None
    assert current_run_scope(agent) is None


def test_foreground_prompt_scope_binds_real_run_params_and_restores_outer():
    agent = _Host()
    first = RunParams(request_id="request-1", run_id="run-1", task_id="task-1", attempt_id="attempt-1")
    second = RunParams(request_id="request-2", run_id="run-2", task_id="task-2", attempt_id="attempt-2",
                       task_attributes={"conversation_thread_id": "thread-2"})
    with current_prompt_scope(agent, "outer", first):
        assert current_run_scope(agent).request_id == "request-1"
        assert agent._current_run_params is first
        with current_prompt_scope(agent, "inner", second):
            active = current_run_scope(agent)
            assert (active.request_id, active.run_id, active.task_id, active.attempt_id) == (
                "request-2", "run-2", "task-2", "attempt-2",
            )
            assert (active.session_id, active.root_run_id, active.owner_type, active.owner_id) == (
                "thread-2", "run-2", "user", "owner-a",
            )
            assert current_subagent_run_id(agent) == ""
            assert agent._current_run_params is second
        assert current_run_scope(agent).attempt_id == "attempt-1"
        assert agent._current_run_params is first
    assert current_run_scope(agent) is None
    assert not hasattr(agent, "_current_run_params")


def test_inherited_thread_context_requires_explicit_tool_handoff():
    agent = _Host()
    scope = RunScope(request_id="request", run_id="child", task_id="task", attempt_id="attempt")
    attrs = {"agent_thread_id": "original-thread"}
    with bind_run_scope(agent, RunScopeBinding(scope, True, attrs)):
        handoff = _capture_parallel_thread_context(agent)
        attrs["agent_thread_id"] = "later-thread"
        inherited = copy_context()

        def invoke():
            assert current_run_scope(agent) is scope
            assert not hasattr(agent, "_current_run_params")
            assert current_task_attributes(agent)["agent_thread_id"] == "original-thread"
            raise LookupError("end tool")

        def worker():
            assert current_run_scope(agent) is None
            assert current_subagent_run_id(agent) == ""
            other = RunScope(run_id="worker-own-run")
            other_params = RunParams(run_id="worker-own-run")
            agent._current_run_params = other_params
            with bind_run_scope(agent, RunScopeBinding(other)):
                with pytest.raises(LookupError, match="end tool"):
                    run_with_parallel_thread_context(agent, handoff, invoke)
                assert current_run_scope(agent) is other
                assert agent._current_run_params is other_params
            assert current_run_scope(agent) is None

        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(inherited.run, worker).result(timeout=10)
        assert current_run_scope(agent) is scope


def test_parked_step_keeps_exact_scope_across_threads_then_clears_it():
    agent = _Host()
    run = RunScope(run_id="child", root_run_id="parent", parent_run_id="parent")
    params = RunParams(run_id="child", request_id="request", task_id="task", attempt_id="attempt")
    observations = []

    def steps():
        assert current_run_scope(agent) is run
        with current_prompt_scope(agent, "child", params):
            assert current_subagent_run_id(agent) == "child"
            observations.append(copy_context())
            try:
                yield current_run_scope(agent)
            finally:
                assert current_run_scope(agent).attempt_id == "attempt"
                assert current_subagent_attempt_id(agent) == "attempt"

    with bind_run_scope(agent, RunScopeBinding(run, True)):
        scope = RuntimeStepScope(agent)
        runtime = _RuntimeSteps(steps(), scope.capture_context(), scope)
    assert current_run_scope(agent) is None

    active = next(runtime)
    assert (active.run_id, active.task_id, active.attempt_id, active.parent_run_id) == (
        "child", "task", "attempt", "parent",
    )
    assert current_run_scope(agent) is None

    def worker():
        own_scope = RunScope(run_id="worker")
        with bind_run_scope(agent, RunScopeBinding(own_scope)):
            runtime.close()
            assert current_run_scope(agent) is own_scope

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(worker).result(timeout=10)
    assert observations[0].run(current_run_scope, agent) is None


def test_decision_observer_binds_captured_stage_only_during_send():
    agent = _Host()
    stage = SimpleNamespace(run_id="observed", task_id="task", thread_id="thread")
    calls = []

    def send(deadline):
        active = current_run_scope(agent)
        assert (active.run_id, active.task_id, active.session_id, active.request_id, active.attempt_id) == (
            "observed", "task", "thread", "decision-observe:request", "attempt",
        )
        assert current_subagent_run_id(agent) == "observed"
        assert current_task_attributes(agent) == {"task_id": "task"}
        return deadline

    job = NonblockingObserve(
        agent, stage, "point", 5, "decision-observe:request", send,
        lambda: calls.append(current_run_scope(agent)),
        {"run_id": "observed", "attempt_id": "attempt", "task_attributes": {"task_id": "task"}},
    )
    unrelated = RunScope(run_id="unrelated")
    with bind_run_scope(agent, RunScopeBinding(unrelated)):
        assert _execute(job, 42) == 42
        assert current_run_scope(agent) is unrelated
    assert calls == [unrelated]
    assert snapshot_run_scope(agent) is None
