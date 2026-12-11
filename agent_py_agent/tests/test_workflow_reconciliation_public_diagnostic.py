"""未知写恢复通过原生HTTP保留具体拒绝；可信核验只消费原输出，不重做工具。"""
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
    write_boundary_with_runtime_ledger,
)
from agent_py_agent.agent.tooling.models import (
    ApprovalPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.workflows.business_scope import WorkflowRunContextFactory
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.governance import WorkflowGovernance, workflow_candidate_hash
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.tests.test_acceptance_workflow_native_ports import (  # noqa: F401
    CounterTool,
    flow,
    wire,
)


@pytest.mark.parametrize('resolution', ['missing', 'unavailable', 'untrusted', 'trusted', 'foreign_task', 'foreign_version'])
def test_native_http_unknown_write_requires_host_verification_without_reexecution(wire, tmp_path, resolution):  # noqa: F811
    from agent_py_agent.agent.workflows import governance

    agent, client = wire
    output = tmp_path / 'target.txt'
    counter = CounterTool()
    counter.runtime_policy = replace(counter.runtime_policy,
        effect_resolver=EffectResolverPolicy(default_effect='mutating'),
        approval_policy=ApprovalPolicy(mode='never'), idempotency_policy=IdempotencyPolicy(scope='operation'))
    def execute(params):
        counter.calls.append(params)
        with output.open('a') as stream:
            stream.write('applied\n')
        raise TimeoutError('after target commit')
    counter.execute = execute
    agent.tools.register(counter)

    class _SeedToolDispatcher:
        def __init__(self, params, task_id):
            self._params = params
            self._task_id = task_id

        def execute_scoped(self, tool_name, arguments, *, owner_id, space_id, idempotency_key,
                           logical_step_key, run, step):
            snapshot = agent.tools.runtime_snapshot(allowed_tools=[tool_name], run_id=self._params.run_id)
            runtime = snapshot.runtime(tool_name)
            call = ToolCall(logical_step_key, tool_name, arguments, 'native',
                            runtime.model_spec.schema_hash, self._params.run_id,
                            self._params.request_id, self._params.attempt_id,
                            idempotency_key=logical_step_key)
            result = agent.tools.execute_tool(call, runtime_snapshot=snapshot,
                write_boundary=write_boundary_with_runtime_ledger(agent, self._params),
                trusted_run_context={'run_scope': {'run_id': self._params.run_id,
                    'task_id': self._task_id, 'attempt_id': self._params.attempt_id}}).result
            governance.bind_workflow_tool_operation(agent.tools.operation_store, run, step,
                call, result.operation, task_id=self._task_id)
            payload = result.to_dict()
            payload['ok'] = result.ok
            payload['operation_id'] = result.operation.operation_id if result.operation is not None else ''
            payload['operation'] = result.operation.to_dict() if result.operation else None
            return payload

    active_dispatcher = [None]

    def engine_factory(owner_home, **options):
        engine = WorkflowEngine(owner_home, **options)
        engine.tool_registry = agent.tools
        if active_dispatcher[0] is not None:
            engine.tool_dispatcher = active_dispatcher[0]
        return engine

    agent.workflow_engine_factory = engine_factory
    agent.business_context_provider = WorkflowRunContextFactory()
    store = WorkflowRunStore(agent.home_paths.owner_home_dir)
    if resolution in ('trusted', 'untrusted', 'foreign_task', 'foreign_version'):
        def identity(record, step):
            return {'owner_id': record.owner_id, 'workflow_run_id': record.workflow_run_id,
                    'task_id': record.business_context.get('task_id', ''), 'step_id': step.step_id,
                    'attempt_id': step.escalation_result['attempt_id'],
                    'candidate_hash': workflow_candidate_hash(store.load_workflow_snapshot(record.workflow_run_id))}
        def review(reference, record, step_id):
            step = next(item for item in record.steps if item.step_id == step_id)
            return {**identity(record, step), 'receipt_ref': reference, 'author_id': 'author',
                    'reviewer_id': 'independent-reviewer', 'decision': 'approved', 'expires_at': time.time() + 60}
        def verified(reference, record, step):
            if reference != 'verified-target':
                return None
            # 目标自身可核验结果是依据，用户传入的ref不是成功证明。
            assert output.read_text() == 'applied\n'
            proof = {**identity(record, step), 'resolution_ref': reference,
                     'state': 'committed', 'output': {'value': 7}}
            if resolution == 'foreign_task':
                proof['task_id'] = 'other-task'
            if resolution == 'foreign_version':
                proof['candidate_hash'] = 'other-candidate-version'
            return proof
        agent.business_governance = WorkflowGovernance(store,
            policy_provider=lambda _record, _step: {'minimum_reviews': 1, 'review_refs': ['review'], 'author_id': 'author'},
            receipt_reader=review, resolution_reader=verified,
            authorization_check=lambda receipt, _record: (receipt.get('resolution_ref') == 'verified-target'
                if isinstance(receipt, dict) else receipt.receipt_ref == 'review'))
    definition = flow('unknown-write', [{'step_id': 'write', 'name': 'write', 'mode': 'tool_call',
        'on_error': 'fail', 'tool_spec': {'tool_name': 'native_counter', 'arguments': {'value': 7}}}])
    assert client.call('workflows.create', {'definition': definition})['ok']
    params = RunParams(run_id='seed-diagnostic-run', request_id='seed-diagnostic-req',
                       attempt_id='seed-diagnostic-att', allowed_tools=['native_counter'], save=False)
    with host_turn_scope(agent, '', params, reason='unknown_write_seed', tool_rounds=1) as turn:
        with agent.tools.operation_store._repo._runtime_connection() as conn:
            row = conn.execute('SELECT tr.task_id FROM agent_runs ar JOIN task_runs tr ON tr.task_run_id=ar.task_run_id '
                               'WHERE ar.run_id=?', (turn.params.run_id,)).fetchone()
        active_dispatcher[0] = _SeedToolDispatcher(turn.params, row['task_id'])
        try:
            first = client.call('workflows.run', {'workflow_ref': 'unknown-write'})
        finally:
            active_dispatcher[0] = None
        turn.runtime_status = 'ok'
    assert first['ok'], first
    run_id = first['data']['workflow_run_id']
    record = store.load_run(run_id)
    assert record.status == 'failed' and record.steps[0].error_code == 'TOOL_OPERATION_OUTCOME_UNKNOWN'
    args = {'workflow_run_id': run_id}
    if resolution != 'missing':
        args['resolution_ref'] = 'untrusted-ref' if resolution == 'untrusted' else 'verified-target'
    result = client.send(client.prepare('workflow_runs.resume', args, expected_revision=record.revision))
    assert len(counter.calls) == 1 and output.read_text() == 'applied\n'
    if resolution == 'trusted':
        assert result['ok'] and result['data']['run']['status'] == 'succeeded', result
        assert store.load_run(run_id).steps[0].output_snapshot == {'value': 7}
    else:
        expected = 'WORKFLOW_RESOLUTION_UNAVAILABLE' if resolution == 'unavailable' else 'WORKFLOW_RECONCILIATION_REQUIRED'
        assert result['http_status'] == 409 and result['error']['code'] == expected, result
        assert result['effect_outcome'] == 'not_started'
        details = {row['key']: row['value'] for row in result['error']['details']}
        if resolution in ('missing', 'unavailable'):
            assert details['prior_effect_outcome'] == 'unknown'
            assert details['resolution_available'] is False
        assert details['recommended_action']
        assert store.load_run(run_id).status == 'failed'


