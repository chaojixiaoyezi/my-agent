"""普通会话派活/会话消息→消耗正文→真实child通知，恢复不假造用户历史或重报结果。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.guidance import (
    acknowledge_injected_turn_input,
    inject_pending_guidance,
    mark_injected_turn_input_submitted,
)
from agent_py_agent.agent.conversation.runtime import (
    BackgroundRunRequest,
    _background_request_objective,
    _business_context_from_wake,
    _goal_runtime_context,
    _run_params,
)
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot
from agent_py_agent.tests.test_business_v12_background_scheduling import native as native
from agent_py_agent.tests.test_business_v12_background_scheduling import ordinary_session_task


def _case(native, *, consume=True, finished=True):
    _, agent = native
    store = agent.conversation_store
    task = ordinary_session_task(agent, '原始独立任务')
    store.session_tasks.bind_turn(task.task_id, turn_id=task.task_id)
    store.tasks.bind({'thread_id': task.target_thread_id, 'task_id': task.task_id,
                      'goal': 'Structured session_task host event', 'status': 'active'})
    if consume:
        params = _run_params(task.target_thread_id, BackgroundRunRequest(thread_id=task.target_thread_id,
            task_id=task.task_id, reason='session_task', wake_signal={'metadata': {'session_task_id': task.task_id}}), agent)
        params.tool_protocol_snapshot = make_test_protocol_snapshot(run_id=task.task_id)
        params.live_archive_state, params.tool_context, params.runtime_injections = {}, [], []
        assert inject_pending_guidance(agent, params)
        assert mark_injected_turn_input_submitted(agent, params, provider_call_id='original-main-provider') == 1
        assert acknowledge_injected_turn_input(agent, params) == 1
    child = agent.subagents.create_run(goal='独立完成', thought='', plan=['核对'], owner=agent.home_paths.owner_id,
        parent_id=task.task_id, root_id=task.task_id, attributes={
            'conversation_thread_id': task.target_thread_id, 'conversation_request_id': task.task_id,
            'conversation_task_id': task.task_id})
    agent.subagents.lifecycle.set_status(child.id, 'DONE' if finished else 'RUNNING')
    child = agent.subagents.load(child.id)
    store.tasks.bind({'thread_id': task.target_thread_id, 'task_id': child.id,
                      'goal': child.goal, 'task_path': child.agent_run_workspace_dir})
    return agent, task, child, _publish(agent, task, child) if finished else None


def _publish(agent, task, child):
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier
    store = agent.conversation_store
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    assert notifier.notify_result(child, SimpleNamespace(status='DONE', run_id=child.id, dry_run=False,
        message='independent complete', turn_end_reason='completed'), {}, attempt_id='original-child-attempt') == 'delivered'
    [signal] = [value for value in store.wakes.pending(limit=20) if value.source_agent_id == child.id]
    return BackgroundRunRequest(thread_id=task.target_thread_id, task_id=task.task_id,
                                reason=signal.reason, wake_signal=signal.to_dict())


def test_session_task_child_reuses_original_consumed_task_and_context_without_user_row(native):
    agent, task, child, request = _case(native)
    store = agent.conversation_store
    from agent_py_agent.agent.conversation.session_task_report import (
        TaskTurnOutcome,
        close_out_turn,
    )
    # 子事件恢复必须在原TaskLink仍active时读取。
    before = store.session_tasks.require(task.task_id).to_dict()
    context = _goal_runtime_context(agent, store, request)
    assert context.task_objective == task.goal
    assert context.durable_task_id == task.task_id and context.durable_task_objective == task.goal
    assert _business_context_from_wake(agent, request.thread_id, request) is None
    params = _run_params(request.thread_id, request, agent, goal_context=context)
    assert params.business_context is None and params.request_id == task.task_id
    assert params.task_id == task.task_id
    assert not any(row.role == 'user' for row in store.messages.recent(request.thread_id, limit=20))
    # 恢复读取不消费第二次正文，也不复活/覆盖已结案的SessionTask或重发同状态结果。
    assert store.guidance.receipt(task.body_dedupe_key).status == 'consumed'
    assert store.session_tasks.require(task.task_id).to_dict() == before
    # 本单元用例未运行模型执行体；显式补其原TaskLink完成事实，而不是靠close_out猜完成。
    store.tasks.update_status({'task_id': task.task_id, 'status': 'completed'})
    assert close_out_turn(agent, task.task_id, TaskTurnOutcome(ok=True, summary='original cycle')) is not None
    completed = store.session_tasks.require(task.task_id).to_dict()
    assert close_out_turn(agent, task.task_id, TaskTurnOutcome(ok=True, summary='must not overwrite')) is None
    assert store.session_tasks.require(task.task_id).to_dict() == completed
    assert request.wake_signal['source_agent_id'] == child.id


@pytest.mark.parametrize('ordinary', ['present', 'missing'])
def test_session_task_origin_does_not_hide_coalesced_ordinary_input(native, ordinary, monkeypatch):
    agent, task, _child, request = _case(native)
    request.wake_signal['metadata']['events'] = [{'metadata': {'conversation_request_id': 'ordinary-request'}}]
    if ordinary == 'missing':
        with pytest.raises(DataCorruptionError, match='background request input is missing'):
            _background_request_objective(agent.conversation_store, request)
    else:
        agent.conversation_store.messages.append({'thread_id': request.thread_id, 'role': 'user',
            'content': '真实额外输入', 'metadata': {'conversation_request_id': 'ordinary-request'}})
        assert _background_request_objective(agent.conversation_store, request) == task.goal + '\n\n真实额外输入'
        from agent_py_agent.agent.conversation import execution_threads
        original = execution_threads.lifecycle_session_task_origin
        reads = []

        def observe(*args, **kwargs):
            reads.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(execution_threads, 'lifecycle_session_task_origin', observe)
        context = _goal_runtime_context(agent, agent.conversation_store, request)
        params = _run_params(request.thread_id, request, agent, goal_context=context)
        assert len(reads) == 1
        assert params.root_user_prompt == task.goal + '\n\n真实额外输入'
        assert params.business_context is None
        assert params.task_id == task.task_id



@pytest.mark.parametrize('corruption', ['root', 'source', 'parent', 'owner', 'cancelled', 'failed', 'body', 'completed_link'])
def test_session_task_lifecycle_rejects_wrong_source_or_terminal_order(native, corruption):
    agent, task, child, request = _case(native, consume=corruption != 'body')
    from dataclasses import replace

    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate
    if corruption == 'root':
        request.wake_signal['root_task_id'] = 'different-root'
    elif corruption == 'source':
        request.wake_signal['source_agent_id'] = 'missing-child'
    elif corruption == 'parent':
        request.wake_signal['parent_agent_id'] = 'another-parent'
    elif corruption == 'owner':
        sender = agent.conversation_store.threads.require(task.sender_thread_id)
        agent.conversation_store.threads.write(replace(sender, owner_id='foreign-owner'))
    elif corruption == 'completed_link':
        agent.conversation_store.tasks.update_status({'task_id': task.task_id, 'status': 'completed'})
    elif corruption in {'cancelled', 'failed'}:
        agent.conversation_store.session_tasks.advance(task.task_id, SessionTaskUpdate(status=corruption))
    with pytest.raises((DataCorruptionError, ValueError)):
        _goal_runtime_context(agent, agent.conversation_store, request)
    assert agent.conversation_store.session_tasks.require(task.task_id).status == (
        corruption if corruption in {'cancelled', 'failed'} else 'accepted')


def test_session_task_main_cycle_then_real_child_event_continues_without_repeating_result(native, monkeypatch):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.conversation import FakeDeliveryService
    from agent_py_agent.agent.conversation.session_task_report import (
        TaskTurnOutcome,
        close_out_turn,
        result_report_key,
    )
    from agent_py_agent.cli.gateway_loops import _build_background_scheduler
    from agent_py_agent.tests.test_business_v12_background_scheduling import add_echo_profile
    add_echo_profile(native[1])
    agent, task, child, _ = _case(native, finished=False)
    store = agent.conversation_store
    seen, contexts = [], []
    original_run = agent.run
    def observe_run(prompt, *, params):
        contexts.append(params.business_context)
        return original_run(prompt, params=params)
    monkeypatch.setattr(agent, 'run', observe_run)
    def generate(backend, prompt, **kwargs):
        seen.append(prompt)
        return ModelResponse(text='one bounded main cycle', backend=backend.name)
    monkeypatch.setattr(EchoBackend, 'generate', generate)
    scheduler = _build_background_scheduler(agent, FakeDeliveryService())
    scheduler.tick_thread(task.target_thread_id)
    saved = store.session_tasks.require(task.task_id)
    # 普通会话任务按首个成功回合收口并回报一次；子代理仍在运行，原TaskLink保持active等子事件。
    assert saved.status == 'done'
    assert store.tasks.load_report(task.task_id)[0].status == 'active'
    result_key = result_report_key(saved)
    reported = store.guidance.receipt(result_key)
    assert reported is not None
    agent.subagents.lifecycle.set_status(child.id, 'DONE')
    child = agent.subagents.load(child.id)
    request = _publish(agent, task, child)
    import time

    from agent_py_agent.agent.conversation.runtime import COMPLETION_COALESCE_WINDOW_SECONDS
    scheduler.tick_thread(request.thread_id, now=time.time() + COMPLETION_COALESCE_WINDOW_SECONDS + 1)
    assert len(seen) == 2
    assert contexts[-1] is None
    assert task.goal in seen[-1]
    completed = store.session_tasks.require(task.task_id)
    assert completed.status == 'done'
    # 真实第二轮finalizer完成原link，不在此测试手工补账。
    assert store.tasks.load_report(task.task_id)[0].status == 'completed'
    assert store.guidance.receipt(result_key).entry.guidance_id == reported.entry.guidance_id
    assert close_out_turn(agent, task.task_id, TaskTurnOutcome(ok=True, summary='must not repeat')) is None
    assert store.guidance.receipt(result_key).entry.guidance_id == reported.entry.guidance_id


@pytest.mark.parametrize('fault', ['', 'conflicting_request', 'coalesced_conflict', 'wrong_capability'])
def test_legacy_capability_wake_requires_exact_canonical_child_request(native, fault):
    from agent_py_agent.agent.subagents.model_capabilities import CapabilityRequest
    agent, task, child, request = _case(native)
    current = agent.subagents.load(child.id)
    current.capability_requests.append(CapabilityRequest('original-capability', child.id, 'test', 'read'))
    agent.subagents.save(current)
    wake = request.wake_signal
    wake['reason'] = 'subagent_capability_request_open'
    wake['metadata'] = {'request_id': 'original-capability'}
    if fault == 'conflicting_request':
        wake['metadata']['conversation_request_id'] = 'another-request'
    elif fault == 'coalesced_conflict':
        wake['metadata']['events'] = [{**wake, 'metadata': {'conversation_request_id': 'another-request'}}]
    elif fault == 'wrong_capability':
        wake['metadata']['request_id'] = 'another-capability'
    if fault:
        with pytest.raises(DataCorruptionError):
            _goal_runtime_context(agent, agent.conversation_store, request)
    else:
        context = _goal_runtime_context(agent, agent.conversation_store, request)
        assert context.task_objective == task.goal
        assert context.durable_task_id == task.task_id
