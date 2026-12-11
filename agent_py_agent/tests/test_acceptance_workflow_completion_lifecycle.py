"""完成帧生命周期、父主回执及只补计时恢复的真实反例。"""
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from test_acceptance_workflow_completion_clock import definition, mutate, service

from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.workflows.business_scope import workflow_state
from agent_py_agent.agent.workflows.engine import WorkflowEngine


def parent_id(actor, key='parent-run'):
    return hashlib.sha256((actor.owner_id + '\0workflows.run\0' + key).encode()).hexdigest()








@pytest.mark.parametrize('error_type', [ToolCancelled, InterruptedError, RuntimeError])
def test_clock_failure_does_not_replace_primary_exit(tmp_path, monkeypatch, error_type):
    api, actor = service(tmp_path, [time.time() - 60])
    primary = error_type('original parent failure')

    def unavailable(store, record, snapshot):
        raise OSError('secondary child clock failure')

    monkeypatch.setattr(WorkflowStore, '_record_completed_run', unavailable)
    with pytest.raises(error_type) as raised:
        with api._run_store().execution_lock('parent-exception'):
            result = api.execute('workflows.run', {'workflow_ref': 'completion-clock'},
                                 actor=actor, idempotency_key='completed-child')
            assert result['state'] == 'completed'
            raise primary
    assert raised.value is primary
    assert 'secondary child clock failure' in '\n'.join(getattr(primary, '__notes__', ()))


@pytest.mark.parametrize('finish_order', ['after_root', 'during_root'])
def test_native_queue_child_publishes_after_root_handoff_closes(tmp_path, monkeypatch, finish_order):
    from agent_py_agent.agent.workflows import concurrency_policy
    from agent_py_agent.agent.workflows import engine as engine_module

    holder_entered, release_holder = Event(), Event()
    queued, parent_continue, worker_finished = Event(), Event(), Event()
    calls = []
    api, actor = service(tmp_path, [time.time() - 60],
        lambda spec, context, skills: calls.append(spec['step_id']) or {'done': True})
    api.execute('workflows.create', {'definition': definition('late-clock', [
        {'step_id': 'late-leaf', 'name': 'late', 'mode': 'llm_skill_analysis'}])},
        actor=actor, idempotency_key='create-late')
    mutate(api, actor, 'workflows.update', {'definition': definition(steps=[
        {'step_id': 'queued-child', 'name': 'queued', 'mode': 'subworkflow',
         'subworkflow_ref': 'workflow:late-clock'}])}, 'parent')

    def factory(root, **options):
        value = WorkflowEngine(root, analysis_handler=lambda spec, context, skills:
            calls.append(spec['step_id']) or {'done': True}, **options)
        value.default_concurrency_policy = 'queue'
        return value

    api.engine_factory = factory
    native_dispatch, native_worker = concurrency_policy.dispatch, concurrency_policy._queue_worker

    def observed_dispatch(home, kind, asset_id, run_id, policy, callback, **options):
        result = native_dispatch(home, kind, asset_id, run_id, policy, callback, **options)
        if asset_id == 'late-clock' and isinstance(result, dict) and result.get('status') == 'queued':
            queued.set()
            assert parent_continue.wait(10), 'parent queue observation was not released'
        return result

    def observed_worker(*args):
        try:
            return native_worker(*args)
        finally:
            worker_finished.set()

    def holder():
        holder_entered.set()
        assert release_holder.wait(10), 'holder was not released'

    monkeypatch.setattr(engine_module, 'dispatch', observed_dispatch)
    monkeypatch.setattr(concurrency_policy, '_queue_worker', observed_worker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(native_dispatch, tmp_path, 'workflow', 'late-clock', 'holder', 'queue', holder)
        assert holder_entered.wait(5)
        parent = pool.submit(api.execute, 'workflows.run', {'workflow_ref': 'completion-clock'},
                             actor=actor, idempotency_key='parent-run')
        try:
            assert queued.wait(5), 'actual child was not accepted by native queue'
            if finish_order == 'after_root':
                parent_continue.set()
                parent.result(timeout=5)
                release_holder.set()
                assert worker_finished.wait(5), 'native queued worker did not exit'
            else:
                release_holder.set()
                assert worker_finished.wait(5), 'native queued worker did not exit'
                parent_continue.set()
                parent.result(timeout=5)
        finally:
            parent_continue.set()
            release_holder.set()
        holding.result(timeout=5)
    assert worker_finished.wait(5)
    saved = api._run_store().load_run(parent_id(actor))
    child = api._run_store().load_run(saved.steps[0].subworkflow_run_id)
    assert child.status == 'succeeded' and calls == ['late-leaf']
    assert workflow_state(api._get('late-clock'))['last_run_at'] == child.ended_at


def _tamper_published_run(store, run_id, raw):
    """只破坏指定测试运行已发表的代次，索引与其他运行的事实保持原样。"""
    steps = raw.pop('steps')
    raw.pop('confirmed_step_refs', None)
    with store._lock(run_id), store._publication_writer(run_id) as conn:
        store._replace_published_steps(conn, steps)
        store._put_published_header(conn, raw)














def test_keyerror_clock_preserves_concrete_cause_without_primary(tmp_path, monkeypatch):
    from agent_py_agent.agent.workflows.run_store import WorkflowExecutionError

    api, actor = service(tmp_path, [time.time() - 60])
    cause = KeyError('scope')

    def unavailable(*args):
        raise cause

    monkeypatch.setattr(WorkflowStore, '_record_completed_run', unavailable)
    with pytest.raises(WorkflowExecutionError) as raised:
        api.execute('workflows.run', {'workflow_ref': 'completion-clock'},
                    actor=actor, idempotency_key='keyerror')
    assert raised.value.cause is cause
    assert raised.value.receipt['error_type'] == 'KeyError'
    assert raised.value.receipt['terminal_committed'] is True
    assert raised.value.receipt['completion_clock_failures'][0]['error_type'] == 'KeyError'








def test_completion_writer_baseexception_is_not_swallowed(tmp_path, monkeypatch):
    class ControlExit(BaseException):
        pass

    api, actor = service(tmp_path, [time.time() - 60])
    signal = ControlExit('control exit')

    def interrupted(*args):
        raise signal

    monkeypatch.setattr(WorkflowStore, '_record_completed_run', interrupted)
    with pytest.raises(ControlExit) as raised:
        api.execute('workflows.run', {'workflow_ref': 'completion-clock'},
                    actor=actor, idempotency_key='control-exit')
    assert raised.value is signal




