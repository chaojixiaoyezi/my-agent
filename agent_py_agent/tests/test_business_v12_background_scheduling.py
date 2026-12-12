# 模块用途: 普通会话派活的结果回报与后台收口回归，并提供隔离宿主夹具（native/add_echo_profile/refresh_projections）
#   与普通派活构造器供其它用例复用。原 /client/business 调度投影与命名后台代理用例随业务空间一并移除。只用 tmp 隔离
#   home 与离线 echo 模型档；不是线上端到端证据。
from __future__ import annotations

import json
import uuid

import pytest

from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.conversation.session_task_dispatch import (
    SessionTaskDispatchPlan,
    dispatch_session_task,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.owner_conversation_store import (
    refresh_owner_conversation_views,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture
def native(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=True,
                                    memory_path='memory.jsonl', my_agent_home=str(home)), tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
                               params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield server, agent
    finally:
        server.stop()


def add_echo_profile(agent, *, default=True):
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation

    profile_id = str(uuid.uuid4())
    execute_model_profile_operation(agent, 'add', {'profile_id': profile_id, 'profile': {
        'model_backend': 'echo', 'model_name': 'fixture-echo', 'transport': 'offline', 'capability': 'agentic'}})
    if default:
        execute_model_profile_operation(agent, 'set_default', {'profile_id': profile_id})
    return profile_id


def refresh_projections(host, *, store=None):
    # 测试的独立 HTTP server 没有 CLI 维护线程；写后走同一有界发表入口。
    refresh_owner_conversation_views(
        store if store is not None else host.conversation_store,
        config=host.config,
        run_slice=lambda operation: operation(),
        stop_requested=lambda: False,
    )


def ordinary_session_task(host, goal='compute order A total'):
    """同 owner 两个普通会话之间沿原派发事务建一条会话任务（取代已移除的空间与命名后台代理受理）。"""
    store = host.conversation_store
    owner = {'owner_id': str(host.home_paths.owner_id), 'owner_home': str(host.home_paths.owner_home_dir)}
    sender = store.threads.create(canonical_user_id='local-agent', **owner)
    target = store.threads.create(canonical_user_id='local-agent', **owner)
    outcome = dispatch_session_task(host, SessionTaskDispatchPlan(sender.thread_id, target.thread_id, goal),
                                    target, CapabilityConfig())
    assert outcome.ok, outcome.output
    return store.session_tasks.require(json.loads(outcome.output)['task_id'])


def test_task_result_view_redacts_bounds_and_reports_unreadable_receipts(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.background_scheduling_view import task_result_view

    def unreadable(thread_id, key):
        raise OSError('wake ledger locked')

    def broken_path(key):
        raise OSError('guidance ledger unavailable')

    guidance = SimpleNamespace(storage=SimpleNamespace(guidance_dedupe_path=broken_path))
    store = SimpleNamespace(wakes=SimpleNamespace(delivery_receipt=unreadable), guidance=guidance)
    secret = 'sk-' + 'a' * 40
    done = SimpleNamespace(task_id='stask-r1', status='done', summary=f'key {secret} ' + 'x' * 5000,
                           sender_thread_id='thread-origin')
    view = task_result_view(store, done)
    assert secret not in view['summary'] and len(view['summary']) == 4000
    assert view['summary_truncated'] is True and view['report'] == {'guidance': 'unknown', 'wake': 'unknown'}
    paths = {'session_task_result:stask-r3:done': tmp_path / 'corrupt.json'}
    paths['session_task_result:stask-r3:done'].write_text('{bad', encoding='utf-8')
    receipts = SimpleNamespace(
        wakes=SimpleNamespace(delivery_receipt=lambda thread_id, key: {
            'session_task_result:stask-r2:failed': 'handled'}.get(key, '')),
        guidance=SimpleNamespace(storage=SimpleNamespace(
            guidance_dedupe_path=lambda key: paths.get(key, tmp_path / 'absent.json'))))
    failed = SimpleNamespace(task_id='stask-r2', status='failed', summary='', sender_thread_id='thread-origin')
    assert task_result_view(receipts, failed) == {'summary': '', 'summary_truncated': False,
                                                  'report': {'guidance': 'absent', 'wake': 'handled'}}
    corrupt = SimpleNamespace(task_id='stask-r3', status='done', summary='ok', sender_thread_id='thread-origin')
    assert task_result_view(receipts, corrupt)['report'] == {'guidance': 'unknown', 'wake': 'absent'}
    orphan = SimpleNamespace(task_id='stask-r4', status='done', summary='ok', sender_thread_id='')
    assert task_result_view(receipts, orphan)['report'] == {'guidance': 'not_applicable', 'wake': 'not_applicable'}
    assert task_result_view(receipts, SimpleNamespace(task_id='stask-r5', status='pending', summary='',
                                                      sender_thread_id='thread-origin')) is None


# S9-R1：普通发送会话只收 next_turn 回报、没有主动唤醒；回报已发布不能被投影成“未发布”。
#   用真实临时 ConversationStore、真实结果回报 producer 与真实认领/提交/消费接口；重放不产生第二条回报。
@pytest.mark.parametrize(('sender_kind', 'wake'), [('ordinary', 'absent'), ('tui', 'pending'),
                                               ('feishu', 'pending')])
def test_result_view_keeps_guidance_and_wake_facts_separate(tmp_path, sender_kind, wake):
    from agent_py_agent.agent.conversation.background_scheduling_view import task_result_view
    from agent_py_agent.agent.conversation.session_task_report import (
        report_task_result,
        result_report_key,
    )
    from agent_py_agent.tests.test_bg_w3_session_wake_and_task_tools import _report_case

    agent, sender, task = _report_case(tmp_path, sender_kind=sender_kind, status='done', business=True)
    store = agent.conversation_store

    def view():
        return task_result_view(store, store.session_tasks.require(task.task_id))['report']

    def reports():
        rows, errors = store.guidance.pending_report('thread', sender.thread_id, limit=0)
        assert not errors
        return rows

    assert view() == {'guidance': 'absent', 'wake': 'absent'}
    assert report_task_result(agent, task) and report_task_result(agent, task)
    assert view() == {'guidance': 'pending', 'wake': wake}
    [entry] = reports()
    assert entry.metadata['session_task_id'] == task.task_id
    assert len(store.wakes.pending(limit=0)) == (wake == 'pending')
    assert store.guidance.claim_for_turn(entry, expected_turn_id='sender-turn', attempt_id='sender-attempt')
    assert view() == {'guidance': 'reserved', 'wake': wake}
    store.guidance.submissions.mark_submitted('sender-turn', [entry], attempt_id='sender-attempt',
                                              provider_call_id='sender-call')
    assert view() == {'guidance': 'submitted', 'wake': wake}
    store.guidance.acknowledgements.consume_submitted('sender-turn', [entry], provider_call_id='sender-call')
    assert view() == {'guidance': 'consumed', 'wake': wake}
    assert report_task_result(agent, task)
    assert view() == {'guidance': 'consumed', 'wake': wake} and reports() == []
    assert store.guidance.receipt(result_report_key(task)).status == 'consumed'
    assert len(store.wakes.pending(limit=0)) == (wake == 'pending')


# S9-R3：同一终态回报的重放与并发只在新发布时计一次会话对额度；真实临时 Store、真实限流器与真实 producer。
@pytest.mark.parametrize('sender_kind', ['ordinary', 'tui', 'feishu'])
def test_result_report_charges_the_pair_once_across_replay_and_concurrency(tmp_path, sender_kind):
    import threading

    from agent_py_agent.agent.conversation.session_task_report import report_task_result
    from agent_py_agent.tests.test_bg_w3_session_wake_and_task_tools import _report_case

    for index in range(6):
        agent, sender, task = _report_case(tmp_path / f'case-{index}', sender_kind=sender_kind, status='done',
                                           business=True)
        store = agent.conversation_store
        start, results = threading.Barrier(4), []

        def publish():
            start.wait()
            results.append(report_task_result(agent, task))

        workers = [threading.Thread(target=publish) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=60)
        assert results == [True] * 4
        assert report_task_result(agent, task)
        rows, errors = store.guidance.pending_report('thread', sender.thread_id, limit=0)
        assert not errors and len(rows) == 1
        assert store.session_pair_rate.count(task.target_thread_id, sender.thread_id) == 1
        assert len(store.wakes.pending(limit=0)) == (sender_kind != 'ordinary')


def test_child_scheduling_canonical_scope_current_attempt_and_bounded_page(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.background_scheduling_view import _child_activity
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    repo = RuntimeRepository(tmp_path / 'runtime.db')
    task = SimpleNamespace(task_id='task-view')
    repo.record_run_creation(owner_id='local/main', conversation_task_id=task.task_id,
        thread_id='thread-view', run_id='actual-parent-run', role='main')
    child = repo.record_run_creation(owner_id='local/main', conversation_task_id=task.task_id,
        thread_id='thread-view', run_id='actual-child-run', role='assistant', parent_run_id='actual-parent-run')
    assert _child_activity(repo, task, owner_id='local/main', thread_id='thread-view') == (True, True)
    assert _child_activity(repo, task, owner_id='local/other', thread_id='thread-view') == (False, True)
    assert _child_activity(repo, task, owner_id='local/main', thread_id='other-thread') == (False, True)
    repo.settle_agent_attempt(agent_run_id=child['agent_run_id'], attempt_id=child['attempt_id'])
    assert _child_activity(repo, task, owner_id='local/main', thread_id='thread-view') == (False, True)
    for index in range(3):
        repo.record_run_creation(owner_id='local/main', conversation_task_id=task.task_id,
            thread_id='thread-view', run_id=f'bounded-child-{index}', role='assistant',
            parent_run_id='actual-parent-run', attempt_status='pending')
    assert _child_activity(repo, task, owner_id='local/main', thread_id='thread-view', limit=2) == (False, False)
    assert _child_activity(None, task, owner_id='local/main', thread_id='thread-view') == (False, False)


@pytest.mark.parametrize('variant', ['valid', 'handler_entered', 'old_attempt', 'other_task', 'missing_index', 'child'])
def test_closed_failed_turn_uses_canonical_no_handler_proof(native, variant):
    from agent_py_agent.agent.agent_core.run_task_workspace_writer import (
        attach_run_task_workspace_context,
    )
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.background_failed_task import (
        closed_failure_without_handlers,
    )
    from agent_py_agent.agent.conversation.runtime import (
        BackgroundExecutionResult,
        BackgroundRunRequest,
        _close_out_session_task_turn,
    )
    from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
        ExternalizeToolOutputRequest,
        externalize_tool_output_record,
    )

    _, host = native
    add_echo_profile(host)
    task = ordinary_session_task(host)
    task_id, target = task.task_id, task.target_thread_id
    store, repo = host.conversation_store, host.subagents.runtime_db
    root = repo.record_run_creation(owner_id=host.home_paths.owner_id, conversation_task_id=task_id,
        thread_id=target, run_id=task_id, role='main',
        task_run_metadata={'session_task_ref': task_id})
    store.session_tasks.bind_execution(task_id, task_run_id=root['task_run_id'], target_thread_id=target)
    store.session_tasks.bind_turn(task_id, turn_id=task_id)
    task = store.session_tasks.require(task_id)
    params = RunParams(source='background_main_agent', task_id=task_id, run_id=task_id, request_id=task_id,
        attempt_id=root['attempt_id'],
        task_attributes={'conversation_task_id': task_id, 'conversation_session_task_id': task_id,
                         'conversation_thread_id': target})
    prepared = attach_run_task_workspace_context(host, params, task.goal)
    work = __import__('pathlib').Path(prepared.task_attributes['run_workspace']['work_dir'])
    if variant != 'missing_index':
        externalize_tool_output_record(ExternalizeToolOutputRequest(root=work, tool='send_session_message',
            call_id='rejected-before-handler', output='authorization rejected', ok=False, error_code='CAPABILITY_DENIED',
            run_id=task_id, task_id=task_id, request_id=task_id, attempt_id=root['attempt_id'],
            result_envelope={'tool_execution': {'handler_executed': variant == 'handler_entered',
                                               'failure_stage': 'authorization', 'duration_ms': 1}}))
    if variant == 'child':
        child = repo.record_run_creation(owner_id=host.home_paths.owner_id, conversation_task_id=task_id,
            thread_id=target, run_id='failure-proof-child', role='assistant', parent_run_id=task_id)
        repo.settle_agent_run(agent_run_id=child['agent_run_id'], status='done', attempt_id=child['attempt_id'])
    repo.settle_agent_run(agent_run_id=root['agent_run_id'], status='failed', attempt_id=root['attempt_id'])
    repo.settle_task_run_if_agent_tree_terminal(task_run_id=root['task_run_id'])
    identity = {'run_id': task_id, 'task_id': task_id, 'request_id': task_id, 'attempt_id': root['attempt_id']}
    if variant == 'old_attempt':
        identity['attempt_id'] = 'old-attempt'
    elif variant == 'other_task':
        identity['task_id'] = 'other-task'
    assert closed_failure_without_handlers(host, task, identity) is (variant == 'valid')
    if variant == 'valid':
        from agent_py_agent.agent.conversation.background_failed_task import (
            recover_failed_task_result,
        )
        from agent_py_agent.agent.conversation.claim_execution_binding import (
            ClaimExecutionBinding,
            bind_claim_execution,
        )

        message = store.messages.append({'thread_id': target, 'role': 'assistant',
            'content': '合法结果42；回传未开始，外发没有成功证明。',
            'metadata': {'task_id': task_id, 'operation_verification': {'status': 'uncertain'}}})
        store.session_tasks.record_turn_reply_linkage(task_id, reply_message_id=message.message_id)
        claim = store.claims.acquire({'thread_id': target, 'reason': 'session_task', 'lease_seconds': 300})
        binding = ClaimExecutionBinding(store.claims, target, claim['claim_id'], target)
        try:
            with bind_claim_execution(binding):
                recovered = recover_failed_task_result(host, target, task_id)
            assert recovered is not None and recovered.runtime_status == 'failed'
            assert recovered.operation_verification == {'status': 'uncertain'}
            assert store.session_tasks.require(task_id).status == 'failed'
        finally:
            store.claims.finish({'thread_id': target, 'claim_id': claim['claim_id'], 'status': 'failed'})
    execution = BackgroundExecutionResult(response='合法结果42；回传未开始，外发没有成功证明。', tool_call_count=1,
        tool_success_count=0, material_progress_count=0, delivery_artifacts=(), message_tool_deliveries=(),
        operation_verification={'status': 'uncertain'}, assistant_commentaries=(), display_snapshot={},
        runtime_status='blocked', execution_identity=identity)
    _close_out_session_task_turn(host, BackgroundRunRequest(thread_id=target, task_id=task_id,
        reason='session_task'), execution, turn_id=task_id)
    current = store.session_tasks.require(task_id)
    # 只有准确的“已关闭且处理器均未进入”证明才把阻塞回合收成失败；其余情形沿普通会话任务的成功回合收口。
    assert current.status == ('failed' if variant == 'valid' else 'done')
    if variant == 'valid':
        assert current.summary == execution.response and current.result_refs == ()
