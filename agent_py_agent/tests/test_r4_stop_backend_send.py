"""父线程停止提交后，排队中的子代理不得再提交输入或触网。"""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.llm_scale import hot_path
from agent_py_agent.agent.observability import metrics
from agent_py_agent.agent.runtime_context import (
    restore_current_subagent_context,
    set_current_subagent_context,
)
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_tool_model_generation import _tool_loop_params


def _runner(host, name):
    repo = host.subagents.runtime_db
    task_id, thread_id = f"task-{name}", f"thread-{name}"
    parent = host.subagents.create_run(goal=f"root-{name}", role="main",
                                       attributes={"conversation_task_id": task_id, "conversation_thread_id": thread_id})
    parent_attempt = host.subagents.lifecycle.prepare_runner_attempt(parent.id).runner_active_attempt_id
    root = repo.agent_run_for_run_id(parent.id)
    child = host.subagents.create_run(goal=name, parent_id=parent.id, root_id=parent.id, depth=1)
    attempt = host.subagents.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    return [thread_id, root["agent_run_id"], parent_attempt], child.id, attempt


def _call(agent, runner, parked, *, guidance=None):
    _, run_id, attempt_id = runner
    params = replace(_tool_loop_params(), run_id=run_id, attempt_id=attempt_id, request_id=run_id,
                     context_scope="task_local", live_archive_state=guidance)
    request = generation.ModelGenerateParams(agent, params, run_id, 2)
    previous = set_current_subagent_context(agent, run_id=run_id, attempt_id=attempt_id)
    try:
        if not parked:
            return generation.generate_model_response(request)
        steps = generation.generate_model_response_steps(request, park=True)
        try:
            waiting = next(steps)
            ready = threading.Event()
            waiting.notify_when_ready(ready.set)
            waiting.start()
            assert ready.wait(10)
            outcome = waiting.try_result()
            assert outcome is not None
            try:
                steps.send(outcome)
            except StopIteration as completed:
                return completed.value
            pytest.fail("单次已完成的物理调用不应再停泊")
        finally:
            steps.close()
    finally:
        restore_current_subagent_context(agent, previous)


@pytest.mark.parametrize(("mode", "decision"), [
    ("sync", "stop"), ("park", "stop"), ("retry", "stop"),
    ("sync", "read_refused"), ("retry", "read_refused"), ("sync", "missing"),
])
def test_stop_while_waiting_for_physical_model_slot(tmp_path, monkeypatch, mode, decision):
    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", metrics.MetricsRegistry())
    monkeypatch.setattr(llm_metrics, "_METRICS", None)
    host = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner")), tmp_path)
    stopped, live = _runner(host, "stopped"), _runner(host, "live")
    repo = host.subagents.runtime_db
    monkeypatch.setenv("LLM_MAX_INFLIGHT", "1")
    monkeypatch.setattr(hot_path, "_RESOLVED", False)
    monkeypatch.setattr(hot_path, "_LIMITER", None)
    limiter = hot_path._limiter()
    original_slot, original_wait = hot_path.global_llm_admission_slot, limiter._condition.wait
    target, compete, blocked = threading.Event(), threading.Event(), threading.Event()
    admissions, sends = [], []
    target_number = 2 if mode == "retry" else 1

    @contextmanager
    def observe_slot(**kwargs):
        admissions.append(None)
        if len(admissions) == target_number:
            target.set()
            assert compete.wait(10)
        with original_slot(**kwargs):
            yield

    def observe_wait(*args, **kwargs):
        blocked.set()
        return original_wait(*args, **kwargs)

    def backend(prompt, **kwargs):
        sends.append(prompt)
        if mode == "retry" and len(sends) == 1:
            raise ProviderTimeoutError("首次已发送的供应商请求超时", stage="wall_clock")
        return ModelResponse(text="ok", backend="echo")

    monkeypatch.setattr(hot_path, "global_llm_admission_slot", observe_slot)
    monkeypatch.setattr(limiter._condition, "wait", observe_wait)
    agent = SimpleNamespace(backend=SimpleNamespace(name="echo", generate=backend), subagents=host.subagents,
                            conversation_store=host.conversation_store, config=SimpleNamespace(request_timeout=0))
    guidance = None
    if mode != "retry":
        store = host.conversation_store.guidance
        entry = store.append_once(dict(target_type="request", target_id=stopped[1], message="补充",
                                       metadata={"expected_turn_id": stopped[1]}), dedupe_key=stopped[1])
        assert store.claim_for_turn(entry, expected_turn_id=stopped[1], attempt_id=stopped[2])
        guidance = {"_guidance_ack_ids": {entry.guidance_id}, "_guidance_ack_entries": {entry.guidance_id: entry}}
    rejection = RuntimeDatabaseDeferred("connection_generation_conflict")
    ledger = generation.model_call_ledger(agent)
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(_call, agent, stopped, mode == "park", guidance=guidance)
        try:
            if not target.wait(10):
                if future.done():
                    future.result()
                pytest.fail("模型调用未到达实际准入等待")
            with original_slot():
                compete.set()
                assert blocked.wait(10)
                if decision != "stop":
                    read_stop = repo.runner_attempt_stop_status

                    def read(run_id, attempt_id):
                        if (run_id, attempt_id) == stopped[1:]:
                            if decision == "missing":
                                return None
                            raise rejection
                        return read_stop(run_id, attempt_id)

                    monkeypatch.setattr(repo, "runner_attempt_stop_status", read)
                else:
                    assert repo.publish_thread_stop([stopped[0]], "stop-model")
                    assert repo.runner_attempt_stop_status(*stopped[1:])["stop_requested"]
                assert not repo.runner_attempt_stop_status(*live[1:])["stop_requested"]
        finally:
            compete.set()
        expected_type = {"stop": InterruptedError, "read_refused": RuntimeDatabaseDeferred, "missing": RuntimeError}
        with pytest.raises(expected_type[decision]) as outcome:
            future.result(timeout=10)
        if decision == "read_refused":
            assert outcome.value is rejection
        elif decision == "missing":
            assert str(outcome.value) == "runner 原执行权记录不可读"
    assert sends == [stopped[1]] * (target_number - 1)
    records = ledger.records()
    assert len(records) == target_number
    if mode == "retry":
        assert records[0].call_id != records[1].call_id
        assert records[0].timeout_at is not None
    else:
        assert store.receipt(stopped[1]).status == "reserved"
    denied = records[-1]
    error_code = {"stop": "MODEL_CALL_ABANDONED_BEFORE_SEND", "read_refused": rejection.error_code, "missing": "RuntimeError"}[decision]
    assert (denied.run_id, denied.status, denied.error_code) == (stopped[1], "failed", error_code)
    assert denied.provider_attempt_count == 0
    assert ("submission_skipped_after_abandon" in denied.events) == (decision == "stop")
    assert 'agent_llm_calls_total{backend="SimpleNamespace",outcome="not_sent"} 1' in metrics.default_registry().render()
    assert not ledger._retained_calls and limiter.in_flight() == 0

    assert _call(agent, live, mode == "park").text == "ok"
    assert sends == [stopped[1]] * (target_number - 1) + [live[1]]
    assert ledger.records()[-1].status == "finished"
    assert not ledger._retained_calls and limiter.in_flight() == 0
