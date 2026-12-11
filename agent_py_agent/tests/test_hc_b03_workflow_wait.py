"""工作流只在所属协调器提交结果，资产排队不占等待线程。"""

from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event
from time import monotonic

import pytest

from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.workflows import batching, concurrency_policy
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.tests.test_acceptance_workflow_native_ports import host as host


@pytest.mark.parametrize('mode', ['dag-leaf', 'dag-foreach', 'sequential-foreach'])
@pytest.mark.parametrize('stop', ['token', 'deadline'])
def test_blocked_worker_retains_exact_effect_after_coordinator_exit(tmp_path, monkeypatch, mode, stop):
    foreach = mode.endswith('foreach')
    started, release, worker_exited = Event(), Event(), Event()
    clock = [0.0]
    if stop == 'deadline':
        monkeypatch.setattr(batching, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(batching, '_WORKFLOW_DRAIN_GRACE_SECONDS', 0.0)
    token = CancellationToken()
    calls = []

    def analyze(*_):
        calls.append('attempt')
        started.set()
        try:
            assert release.wait(45)
            return {'late': True}
        finally:
            worker_exited.set()

    engine = WorkflowEngine(tmp_path, analysis_handler=analyze)
    step = {'step_id': 'leaf', 'name': 'leaf', 'mode': 'llm_skill_analysis'}
    if foreach:
        step['foreach'] = {'from': 'inputs.items', 'batch_size': 1}
    flow = {'descriptor': {'id': 'blocked-flow', 'kind': 'workflow', 'name': 'blocked',
                           'metadata': {'execution_mode': mode.split('-')[0]}}, 'steps': [step]}

    def run():
        if stop == 'deadline':
            with batching.bind_workflow_deadline(1.0):
                return engine.run_workflow(flow, {'items': [1]})
        with bind_cancellation_token(token):
            return engine.run_workflow(flow, {'items': [1]})

    with ThreadPoolExecutor(max_workers=1) as caller:
        result = caller.submit(run)
        try:
            if not started.wait(20):
                if result.done():
                    result.result()
                pytest.fail('执行体没有在测试等候时限内进入处理器')
            if stop == 'deadline':
                clock[0] = 2.0
            else:
                token.cancel('test cancellation')
            with pytest.raises(ToolCancelled) as error:
                result.result(timeout=20)
            assert not worker_exited.is_set()
            run_id = error.value.record.workflow_run_id
            paused = engine.store.load_run(run_id)
            facts = paused.steps[0].escalation_result
            obligation = facts['cleanup_pending']
            assert paused.status == 'paused_for_resume'
            assert paused.breakpoint['can_resume'] is False
            assert facts['effect_state'] == facts['effect_outcome'] == 'unknown'
            assert obligation['workflow_run_id'] == run_id
            assert obligation['step_id'] == 'leaf'
            assert obligation['attempt_id'] == facts['attempt_id']
            assert obligation['effect_reservation_id'] == facts['effect_reservation_id']
            if foreach:
                assert obligation['batch_attempt_ids'] == [paused.steps[0].batches[0]['attempt_id']]
            with pytest.raises(ValueError, match='WORKFLOW_EFFECT_CLEANUP_PENDING'):
                engine.resume_workflow_run(run_id)
        finally:
            release.set()
        assert worker_exited.wait(5)
        late = engine.store.load_run(run_id)
        assert late.revision == paused.revision
        assert late.steps[0].to_dict() == paused.steps[0].to_dict()
        assert calls == ['attempt']


def test_asset_waits_only_schedule_heads_and_keep_call_context(tmp_path, monkeypatch):
    if not concurrency_policy._supported():
        pytest.skip('POSIX 资产闸门不可用')
    arbiter = concurrency_policy._AssetQueueArbiter()
    monkeypatch.setattr(concurrency_policy, '_QUEUE_ARBITER', arbiter)
    request = ContextVar('test_request')
    first_started, second_started, other_done = Event(), Event(), Event()
    release_holder, release_first, holder_started = Event(), Event(), Event()
    received = []
    checked = []
    take_head = arbiter._take_head

    def observe(scope):
        checked.append(scope)
        return take_head(scope)

    monkeypatch.setattr(arbiter, '_take_head', observe)

    def hold():
        holder_started.set()
        assert release_holder.wait(8)

    def first():
        received.append(request.get())
        first_started.set()
        assert release_first.wait(8)

    def second():
        received.append(request.get())
        second_started.set()

    def dispatch(asset, run, body):
        return concurrency_policy.dispatch(tmp_path, 'workflow', asset, run, 'queue', body)

    def enqueue(run, body):
        value = request.set(run)
        try:
            return dispatch('ordered', run, body)
        finally:
            request.reset(value)

    with ThreadPoolExecutor(max_workers=1) as caller:
        holder = caller.submit(dispatch, 'ordered', 'holder', hold)
        try:
            assert holder_started.wait(20)
            assert enqueue('first', first)['queue_position'] == 1
            assert enqueue('second', second)['queue_position'] == 2
            assert not checked
            dispatch('independent', 'other', other_done.set)
            assert other_done.is_set()
            release_holder.set()
            assert first_started.wait(20)
            assert len(checked) == 1
            assert not second_started.is_set()
            release_first.set()
            assert second_started.wait(20)
            assert received == ['first', 'second']
            assert len(checked) == 2
        finally:
            release_holder.set()
            release_first.set()
        holder.result(timeout=5)


def test_nested_deadline_can_only_shorten_host_budget():
    current = monotonic()
    with batching.bind_workflow_deadline(current + 20):
        with batching.bind_workflow_deadline(current - 1):
            with batching.bind_workflow_deadline(current + 40):
                with pytest.raises(ToolCancelled, match='WORKFLOW_DEADLINE_EXCEEDED'):
                    batching.check_workflow_deadline()
        batching.check_workflow_deadline()


def test_original_cleanup_without_admission_can_resume_only_after_exit(tmp_path, monkeypatch):
    from agent_py_agent.agent.workflows import dag_scheduler
    from agent_py_agent.agent.workflows.governance import WorkflowEffectPhase

    entered, release, worker_done = Event(), Event(), Event()
    token = CancellationToken()
    calls = []
    original_submit = dag_scheduler.submit_workflow_step

    def submit(*args, **kwargs):
        future = original_submit(*args, **kwargs)
        future.add_done_callback(lambda _: worker_done.set())
        return future

    def authorize(record, phase):
        if isinstance(phase, WorkflowEffectPhase) and not entered.is_set():
            entered.set()
            assert release.wait(45)

    monkeypatch.setattr(dag_scheduler, 'submit_workflow_step', submit)
    monkeypatch.setattr(batching, '_WORKFLOW_DRAIN_GRACE_SECONDS', 0.0)
    engine = WorkflowEngine(tmp_path, run_authorizer=authorize,
                            analysis_handler=lambda *_: calls.append('effect') or {'effect': True})
    flow = {'descriptor': {'id': 'proof-flow', 'kind': 'workflow', 'name': 'proof',
                           'metadata': {'execution_mode': 'dag'}},
            'steps': [{'step_id': 'leaf', 'name': 'leaf', 'mode': 'llm_skill_analysis'}]}

    def run():
        with bind_cancellation_token(token):
            return engine.run_workflow(flow)

    with ThreadPoolExecutor(1) as caller:
        active = caller.submit(run)
        try:
            assert entered.wait(20)
            token.cancel('test cancellation before effect')
            with pytest.raises(ToolCancelled) as stop:
                active.result(20)
            run_id = stop.value.record.workflow_run_id
            with pytest.raises(ValueError, match='WORKFLOW_EFFECT_CLEANUP_PENDING'):
                engine.resume_workflow_run(run_id)
            assert not calls
        finally:
            release.set()
        assert worker_done.wait(20)

    result = engine.resume_workflow_run(run_id)
    assert result.status == 'succeeded'
    assert calls == ['effect']


def test_native_tool_loopback_timeout_hands_original_operation_to_owner_maintenance(host, monkeypatch):
    from dataclasses import replace
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from time import time

    from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
        write_boundary_with_runtime_ledger,
    )
    from agent_py_agent.agent.backends.request_scope import (
        provider_request_budget,
        provider_request_deadline,
    )
    from agent_py_agent.agent.common.cancellation import current_cancellation_token
    from agent_py_agent.agent.gateway_parts.business_host_ports import (
        build_default_workflow_governance,
    )
    from agent_py_agent.agent.tooling.models import (
        ApprovalPolicy,
        EffectResolverPolicy,
        IdempotencyPolicy,
        ToolHandlerOutcome,
    )
    from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_workflow_maintenance
    from agent_py_agent.agent.workflows import dag_scheduler, governance, orphan_maintenance
    from agent_py_agent.agent.workflows.batching import workflow_cancellation
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
    from agent_py_agent.tests.test_acceptance_workflow_native_ports import CounterTool, flow

    arrived, release, worker_done, receipt_staged = Event(), Event(), Event(), Event()
    requests = []
    observed_scopes = []
    stage = orphan_maintenance.stage_effect_cleanup_receipt

    def observe_receipt(*args):
        stage(*args)
        receipt_staged.set()

    monkeypatch.setattr(orphan_maintenance, 'stage_effect_cleanup_receipt', observe_receipt)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            arrived.set()
            assert release.wait(45)
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *args):
            pass

    params = host._current_run_params
    with host.tools.operation_store._repo._runtime_connection() as conn:
        row = conn.execute('SELECT tr.task_id FROM agent_runs ar JOIN task_runs tr ON tr.task_run_id=ar.task_run_id '
                           'WHERE ar.run_id=?', (params.run_id,)).fetchone()
    assert row is not None and row['task_id']
    task_id = row['task_id']

    original_submit = dag_scheduler.submit_workflow_step

    def submit(*args, **kwargs):
        future = original_submit(*args, **kwargs)
        future.add_done_callback(lambda _: worker_done.set())
        return future

    monkeypatch.setattr(dag_scheduler, 'submit_workflow_step', submit)

    class _Dispatcher:
        def execute_scoped(self, tool_name, arguments, *, owner_id, space_id, idempotency_key,
                           logical_step_key, run, step):
            snapshot = host.tools.runtime_snapshot(allowed_tools=[tool_name], run_id=params.run_id)
            runtime = snapshot.runtime(tool_name)
            call = ToolCall(logical_step_key, tool_name, arguments, 'native',
                            runtime.model_spec.schema_hash, params.run_id,
                            params.request_id, params.attempt_id,
                            idempotency_key=logical_step_key)
            with workflow_cancellation(getattr(params, 'cancellation_token', None)) as cancellation:
                result = host.tools.execute_tool(call, runtime_snapshot=snapshot,
                    write_boundary=write_boundary_with_runtime_ledger(host, params),
                    trusted_run_context={'run_scope': {'run_id': params.run_id,
                        'task_id': task_id, 'attempt_id': params.attempt_id}},
                    cancellation_token=cancellation).result
            governance.bind_workflow_tool_operation(host.tools.operation_store, run, step,
                call, result.operation, task_id=task_id)
            payload = result.to_dict()
            payload['ok'] = result.ok
            payload['operation_id'] = result.operation.operation_id if result.operation is not None else ''
            payload['operation'] = result.operation.to_dict() if result.operation else None
            return payload

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        serving = Thread(target=server.serve_forever, daemon=True)
        serving.start()
        counter = CounterTool()
        counter.runtime_policy = replace(counter.runtime_policy,
            effect_resolver=EffectResolverPolicy(default_effect='mutating'),
            approval_policy=ApprovalPolicy(mode='never'), idempotency_policy=IdempotencyPolicy(scope='operation'))

        def execute(tool_params):
            observed_scopes.append((current_cancellation_token(), batching.current_workflow_deadline(),
                                    provider_request_deadline()))
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=40)
            try:
                conn.request('POST', '/effect', str(tool_params['value']))
                response = conn.getresponse()
                assert response.status == 200
                return ToolHandlerOutcome('native_counter', True, response.read().decode())
            finally:
                conn.close()

        counter.execute = execute
        host.tools.register(counter)
        host._current_run_params.allowed_tools.append('native_counter')
        definition = flow('b03-loopback', [{'step_id': 'effect', 'mode': 'tool_call', 'name': 'effect',
            'on_error': 'fail', 'tool_spec': {'tool_name': 'native_counter', 'arguments': {'value': 5}}}], dag=True)
        gov = build_default_workflow_governance(host)
        engine = WorkflowEngine(host.home_paths.owner_home_dir, run_authorizer=gov.require_effect)
        engine.tool_dispatcher = _Dispatcher()
        timeout = monotonic() + 8
        try:
            try:
                with batching.bind_workflow_deadline(timeout), provider_request_budget(8):
                    engine.run_workflow(definition, owner_id=host.home_paths.owner_id)
            except (InterruptedError, ToolCancelled):
                pass
            assert arrived.is_set(), 'the original operation must reach the actual loopback server'
            assert not worker_done.is_set(), 'the run must return while the original HTTP response is held'
            assert monotonic() < timeout + 10
            [(token, workflow_deadline, provider_deadline)] = observed_scopes
            assert token.cancelled
            assert provider_deadline == pytest.approx(workflow_deadline, abs=0.05, rel=0.0)
            store = WorkflowRunStore(host.home_paths.owner_home_dir)
            [record] = store.list_runs(limit=10)
            assert record.status == 'paused_for_resume'
            facts = record.steps[0].escalation_result
            pending = facts['cleanup_pending']
            assert pending['attempt_id'] == facts['attempt_id']
            assert facts['effect_outcome'] == 'unknown'
        finally:
            release.set()
            server.shutdown()
            serving.join(5)
        assert worker_done.wait(20) and receipt_staged.wait(20)
        assert store.load_run(record.workflow_run_id).revision == record.revision

        maintenance = run_owner_workflow_maintenance(host.home_paths, {}, now=time(), safe_to_delete=True)
        supervised = store.load_run(record.workflow_run_id)
        facts = supervised.steps[0].escalation_result
        assert maintenance['executed'] and maintenance['effect_cleanup']['reconciled'] == 1, maintenance
        assert supervised.status == record.status
        assert facts['effect_outcome'] == 'unknown'
        assert facts['cleanup_pending']['attempt_id'] == pending['attempt_id']
        assert facts['cleanup_pending']['effect_reservation_id'] == pending['effect_reservation_id']
        binding = facts['tool_operation_binding']
        assert binding['effect_attempt_id'] == pending['attempt_id']
        original = host.tools.operation_store.get_tool_operation(owner_id=record.owner_id,
            **{key: binding[key] for key in ('run_id', 'task_id', 'attempt_id', 'operation_id', 'tool_name', 'args_hash')})
        assert original.operation_id == binding['operation_id']
        assert original.status == 'succeeded'
        recovered = engine.resume_workflow_run(record.workflow_run_id)
        assert recovered.status == 'succeeded'
        assert requests == ['/effect']
