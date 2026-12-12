"""范围/生命周期/异步恢复的组合合同；宿主依赖以精确端口 fake 注入。"""
import pytest


@pytest.fixture
def dispatch_contract(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.business_contracts import (
        BusinessContextIntent,
        BusinessExecutionContext,
    )
    from agent_py_agent.agent.conversation.session_task_dispatch import SessionTaskDispatchPlan
    from agent_py_agent.agent.conversation.store import ConversationStore

    store = ConversationStore(tmp_path / 'conversation')
    source = store.threads.create(owner_id='alice', owner_home=str(tmp_path))
    target = store.threads.create(owner_id='alice', owner_home=str(tmp_path))
    plan = SessionTaskDispatchPlan(source.thread_id, target.thread_id, '原输入', idempotency_key='original-operation')
    intent = BusinessContextIntent('alice', 'space-original', None, None)

    def factory(task_id):
        return BusinessExecutionContext('alice', 'space-original', None, task_id, 1, None, (), (), 'business-context.v1')

    return SimpleNamespace(store=store, source=source, target=target, plan=plan,
        host=SimpleNamespace(conversation_store=store, home_paths=SimpleNamespace(owner_id='alice')),
        config=SimpleNamespace(session_pair_hourly_limit=0, session_task_max_chain_depth=0),
        business={'business_context_intent': intent, 'business_context_factory': factory})


def original_dispatch(fixture):
    from agent_py_agent.agent.conversation.session_task_dispatch import dispatch_session_task

    return dispatch_session_task(fixture.host, fixture.plan, fixture.target, fixture.config, **fixture.business)


def dispatch_identity(fixture, task_id=None):
    from agent_py_agent.agent.conversation.session_task_dispatch import _task_dedupe_key

    return {'sender_thread_id': fixture.source.thread_id, 'target_thread_id': fixture.target.thread_id,
            'dedupe_key': _task_dedupe_key(fixture.plan), **({'task_id': task_id} if task_id else {})}


@pytest.mark.parametrize('fault', ['wake', 'create'])
def test_dispatch_contract_unknown_ack_keeps_exact_identity(dispatch_contract, monkeypatch, fault):
    from agent_py_agent.agent.conversation.session_task_dispatch import SessionTaskDispatchError

    fixture = dispatch_contract
    receiver = fixture.store.wakes if fault == 'wake' else fixture.store.session_tasks
    name = 'raise_signal' if fault == 'wake' else 'create'
    original = getattr(receiver, name)

    def lose_ack(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('exactly one post-commit ACK failure')

    monkeypatch.setattr(receiver, name, lose_ack)
    outcome = original_dispatch(fixture)
    tasks, errors = fixture.store.session_tasks.list_report(limit=0)
    assert not errors and len(tasks) == 1
    assert outcome.ok is False and outcome.effect_outcome == 'unknown'
    assert outcome.result_envelope.get('session_task_dispatch') == dispatch_identity(
        fixture, tasks[0].task_id if fault == 'wake' else None)
    error = SessionTaskDispatchError(outcome)
    assert getattr(error, 'outcome', None) is outcome
    assert getattr(error, 'error_code', None) == outcome.error_code
    assert getattr(error, 'effect_outcome', None) == 'unknown'
    assert len(fixture.store.wakes.pending(limit=0)) == (1 if fault == 'wake' else 0)


def test_dispatch_contract_exception_does_not_parse_output():
    from agent_py_agent.agent.conversation.session_task_dispatch import SessionTaskDispatchError
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    outcome = ToolHandlerOutcome('create_session_task', False, '{"task_id":"forged","state":"completed"}',
        error_code='TOOL_EXECUTION_FAILED', effect_outcome='unknown')
    error = SessionTaskDispatchError(outcome)
    assert getattr(error, 'outcome', None) is outcome
    assert getattr(error, 'error_code', None) == outcome.error_code
    assert getattr(error, 'effect_outcome', None) == 'unknown'


@pytest.mark.parametrize('known', [False, True])
def test_dispatch_contract_reconciliation_uses_canonical_when_dedupe_index_is_bad(dispatch_contract, known):
    import json

    from agent_py_agent.agent.conversation.session_task_dispatch import (
        reconcile_session_task_dispatch,
    )

    fixture = dispatch_contract
    outcome = original_dispatch(fixture)
    assert outcome.ok
    task_id = json.loads(outcome.output)['task_id']
    identity = dispatch_identity(fixture, task_id if known else None)
    fixture.store.session_tasks._dedupe_path(identity['dedupe_key']).write_text('{broken', encoding='utf-8')
    before = fixture.store.session_tasks.require(task_id)
    recovered = reconcile_session_task_dispatch(fixture.store, owner_id='alice', **identity)
    assert recovered == before
    assert fixture.store.session_tasks.require(task_id) == before
    assert len(fixture.store.session_tasks.list_report(limit=0)[0]) == 1
    assert len(fixture.store.wakes.pending(limit=0)) == 1


def test_dispatch_contract_only_complete_empty_coverage_proves_absence(dispatch_contract, monkeypatch):
    from agent_py_agent.agent.conversation.session_task_dispatch import (
        SessionTaskDispatchError,
        reconcile_session_task_dispatch,
    )

    fixture = dispatch_contract
    assert reconcile_session_task_dispatch(fixture.store, owner_id='alice', **dispatch_identity(fixture)) is None
    monkeypatch.setattr(fixture.store.session_tasks, 'list_page', lambda **kwargs: {
        'items': [], 'next_cursor': None, 'coverage': 'partial', 'load_errors': []})
    with pytest.raises(SessionTaskDispatchError) as unresolved:
        reconcile_session_task_dispatch(fixture.store, owner_id='alice', **dispatch_identity(fixture))
    assert unresolved.value.effect_outcome == 'unknown'


@pytest.mark.parametrize('mismatch', ['owner', 'sender', 'target', 'dedupe', 'task', 'business'])
def test_dispatch_contract_reconciliation_rejects_foreign_and_mismatched_identity(dispatch_contract, mismatch):
    import json

    from agent_py_agent.agent.conversation.session_task_dispatch import (
        SessionTaskDispatchError,
        reconcile_session_task_dispatch,
    )

    fixture = dispatch_contract
    task_id = json.loads(original_dispatch(fixture).output)['task_id']
    identity = dispatch_identity(fixture, task_id)
    owner = 'alice'
    if mismatch == 'owner':
        owner = 'bob'
    elif mismatch == 'sender':
        identity['sender_thread_id'] = fixture.target.thread_id
    elif mismatch == 'target':
        identity['target_thread_id'] = fixture.source.thread_id
    elif mismatch == 'dedupe':
        identity['dedupe_key'] = 'not-the-original-key'
    elif mismatch == 'task':
        identity['task_id'] = 'stask-not-the-original'
    else:
        path = fixture.store.session_tasks._path(task_id)
        raw = json.loads(path.read_text(encoding='utf-8'))
        raw['metadata']['business_context']['task_id'] = 'stask-foreign-link'
        path.write_text(json.dumps(raw), encoding='utf-8')
    with pytest.raises((PermissionError, SessionTaskDispatchError)):
        reconcile_session_task_dispatch(fixture.store, owner_id=owner, **identity)
    assert len(fixture.store.session_tasks.list_report(limit=0)[0]) == 1
    assert len(fixture.store.wakes.pending(limit=0)) == 1
