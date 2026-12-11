"""原生操作后到终态只读恢复；普通请求不能制造核验事实。"""
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
    write_boundary_with_runtime_ledger,
)
from agent_py_agent.agent.local_storage import ToolOperationCompletionRequest
from agent_py_agent.agent.tooling.models import (
    ApprovalPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.workflows.business_scope import WorkflowRunContextFactory
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.tests.test_acceptance_workflow_native_ports import (  # noqa: F401
    CounterTool,
    flow,
    wire,
)


def unknown_write(wire, tmp_path):  # noqa: F811
    from agent_py_agent.agent.workflows import governance

    agent, client = wire
    target = tmp_path / 'effect.txt'
    tool = CounterTool()
    tool.runtime_policy = replace(tool.runtime_policy, approval_policy=ApprovalPolicy(mode='never'),
        effect_resolver=EffectResolverPolicy(default_effect='mutating'),
        idempotency_policy=IdempotencyPolicy(scope='operation'))

    def execute(params):
        tool.calls.append(params)
        target.write_text('once')
        raise TimeoutError('target committed before response')

    tool.execute = execute
    agent.tools.register(tool)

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

    def engine_factory(owner_home, **options):
        engine = WorkflowEngine(owner_home, **options)
        engine.tool_registry = agent.tools
        if active_dispatcher[0] is not None:
            engine.tool_dispatcher = active_dispatcher[0]
        return engine

    active_dispatcher = [None]
    agent.workflow_engine_factory = engine_factory
    agent.business_context_provider = WorkflowRunContextFactory()
    definition = flow('native-recovery', [{'step_id': 'write', 'name': 'write', 'mode': 'tool_call',
        'on_error': 'fail', 'tool_spec': {'tool_name': 'native_counter', 'arguments': {'value': 7}}}])
    assert client.call('workflows.create', {'definition': definition})['ok']
    params = RunParams(run_id='seed-recovery-run', request_id='seed-recovery-req',
                       attempt_id='seed-recovery-att', allowed_tools=['native_counter'], save=False)
    with host_turn_scope(agent, '', params, reason='unknown_write_seed', tool_rounds=1) as turn:
        with agent.tools.operation_store._repo._runtime_connection() as conn:
            row = conn.execute('SELECT tr.task_id FROM agent_runs ar JOIN task_runs tr ON tr.task_run_id=ar.task_run_id '
                               'WHERE ar.run_id=?', (turn.params.run_id,)).fetchone()
        active_dispatcher[0] = _SeedToolDispatcher(turn.params, row['task_id'])
        try:
            first = client.call('workflows.run', {'workflow_ref': 'native-recovery'})
        finally:
            active_dispatcher[0] = None
        turn.runtime_status = 'ok'
    assert first['ok'], first
    store = WorkflowRunStore(agent.home_paths.owner_home_dir)
    run = store.load_run(first['data']['workflow_run_id'])
    assert run.steps[0].error_code == 'TOOL_OPERATION_OUTCOME_UNKNOWN', run.to_dict()
    binding = run.steps[0].escalation_result['tool_operation_binding']
    return agent, client, store, run, binding, tool, target


def test_late_native_operation_completion_recovers_without_second_write(wire, tmp_path, monkeypatch):  # noqa: F811
    from agent_py_agent.agent.workflows import governance
    agent, client = wire
    original_bind = governance.bind_workflow_tool_operation

    def finish_after_observed_timeout(ops, run, step, call, operation, **kwargs):
        original_bind(ops, run, step, call, operation, **kwargs)
        binding = step.escalation_result['tool_operation_binding']
        original = ops.get_tool_operation(owner_id=run.owner_id, run_id=binding['run_id'], operation_id=binding['operation_id'])
        # 原执行轮仍活跃时，模拟其超时后迟到的真实完成。仅经原holder/generation完成API落账。
        result = {**original.result, 'ok': True, 'output': json.dumps({'value': 7}),
            'handler_executed': True, 'effect_outcome': 'committed', 'error_code': '', 'failure_stage': ''}
        ops.finish_tool_operation(ToolOperationCompletionRequest(owner_id=original.owner_id,
            run_id=original.run_id, operation_id=original.operation_id, holder_id=original.holder_id,
            generation=original.generation, status='succeeded', result=result))

    monkeypatch.setattr(governance, 'bind_workflow_tool_operation', finish_after_observed_timeout)
    agent, client, store, run, binding, tool, target = unknown_write(wire, tmp_path)
    response = client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id},
        expected_revision=run.revision))
    assert response['ok'] and response['data']['run']['status'] == 'succeeded', response
    assert len(tool.calls) == 1 and target.read_text() == 'once'
    assert store.load_run(run.workflow_run_id).steps[0].output_snapshot['effect_outcome'] == 'committed'


@pytest.mark.parametrize('changed', ['unknown', 'owner_id', 'run_id', 'task_id', 'attempt_id', 'args_hash', 'missing'])
def test_unknown_or_mismatched_binding_cannot_confirm(wire, tmp_path, changed):  # noqa: F811
    agent, client, store, run, binding, tool, target = unknown_write(wire, tmp_path)
    if changed == 'missing':
        run.steps[0].escalation_result.pop('tool_operation_binding')
    elif changed != 'unknown':
        binding[changed] = 'forged'
    if changed != 'unknown':
        store.save_run(run, resuming=True)
        run = store.load_run(run.workflow_run_id)
    response = client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id},
        expected_revision=run.revision))
    assert not response['ok'] and response['error']['code'] == 'WORKFLOW_RECONCILIATION_REQUIRED', response
    assert response['effect_outcome'] == 'not_started'
    assert len(tool.calls) == 1 and target.read_text() == 'once'
    assert store.load_run(run.workflow_run_id).status == 'failed'


@pytest.mark.parametrize('conflict', ['argument', 'descriptor', 'business_context'])
def test_bound_engine_rejects_owner_conflicts_before_run_creation(tmp_path, conflict):
    from agent_py_agent.agent.conversation.business_contracts import BusinessExecutionContext
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    definition = flow('conflicting', [])
    options = {}
    if conflict == 'argument':
        options['owner_id'] = 'local/other'
    elif conflict == 'descriptor':
        definition['descriptor']['owner_id'] = 'local/other'
    else:
        options['business_context'] = BusinessExecutionContext('local/other', None, None,
            'task', None, None, (), (), 'business_execution_context.v1')
    engine = WorkflowEngine(tmp_path, owner_id='local/main')
    with pytest.raises(PermissionError, match='WORKFLOW_OWNER_MISMATCH'):
        engine.run_workflow(definition, **options)
    assert engine.store.list_runs(limit=10) == []


@pytest.mark.parametrize('original_owner', ['', 'local/other'])
def test_bound_host_does_not_resign_legacy_or_foreign_run(tmp_path, original_owner):
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    definition = flow('legacy-owner', [])
    record = WorkflowEngine(tmp_path).run_workflow(definition, owner_id=original_owner)
    engine = WorkflowEngine(tmp_path, owner_id='local/main')
    with pytest.raises(PermissionError, match='WORKFLOW_OWNER_MISMATCH'):
        engine.resume_workflow_run(record.workflow_run_id)
    persisted = engine.store.load_run(record.workflow_run_id)
    assert persisted.owner_id == original_owner and persisted.revision == record.revision


def test_bound_native_parent_and_child_share_persisted_host_owner(tmp_path):
    from agent_py_agent.agent.assets.workflow_store import WorkflowStore
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    store = WorkflowStore(tmp_path)
    store.save_workflow(flow('owned-child', []))
    store.save_workflow(flow('owned-parent', [{'step_id': 'child', 'name': 'child',
        'mode': 'subworkflow', 'subworkflow_ref': 'workflow:owned-child'}]))
    engine = WorkflowEngine(tmp_path, owner_id='local/main')
    parent = engine.run_workflow('owned-parent')
    child = engine.store.load_run(parent.steps[0].subworkflow_run_id)
    assert parent.owner_id == child.owner_id == 'local/main'
    assert child.parent_workflow_run_id == parent.workflow_run_id


@pytest.mark.parametrize('field', ['owner_id', 'task_id', 'scope_key', 'item_key'])
def test_business_item_identity_different_authoritative_partition_is_independent(field):
    from agent_py_agent.agent.contracts.idempotency import BusinessEffectIdentity
    identity = BusinessEffectIdentity('owner-a', 'task-a', 'space-config-version-a', 'item-a')
    assert replace(identity, **{field: 'different'}).operation_id != identity.operation_id
