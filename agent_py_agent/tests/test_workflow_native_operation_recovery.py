"""原生操作后到终态只读恢复；普通请求不能制造核验事实。"""
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.local_storage import ToolOperationCompletionRequest
from agent_py_agent.agent.tooling.models import (
    ApprovalPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
)
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.tests.test_acceptance_workflow_native_ports import (  # noqa: F401
    CounterTool,
    flow,
    host,
    wire,
)


def unknown_write(wire, tmp_path):  # noqa: F811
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
    definition = flow('native-recovery', [{'step_id': 'write', 'name': 'write', 'mode': 'tool_call',
        'on_error': 'fail', 'tool_spec': {'tool_name': 'native_counter', 'arguments': {'value': 7}}}])
    assert client.call('workflows.create', {'definition': definition})['ok']
    first = client.call('workflows.run', {'workflow_ref': 'native-recovery'})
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


def test_plain_native_run_persists_host_owner_and_exact_write_binding(host):  # noqa: F811
    """普通入口没有业务DTO也必须沿真实宿主身份绑定原写操作。"""
    host._current_run_params.allowed_tools.append('write_file')
    tool = host.tools.tools['workflows']
    target = host.effective_workspace_root / 'native-owned.txt'
    definition = flow('plain-owned', [{'step_id': 'write', 'name': 'write', 'mode': 'tool_call',
        'tool_spec': {'tool_name': 'write_file', 'arguments': {'path': str(target), 'content': 'once'}}}])
    assert tool.execute({'action': 'save', 'description': '测试描述', 'workflow_id': 'plain-owned', 'definition': definition}).ok
    outcome = tool.execute({'action': 'run', 'workflow_id': 'plain-owned'})
    assert outcome.ok, outcome.output
    run = WorkflowRunStore(host.home_paths.owner_home_dir).load_run(outcome.result_envelope['workflow_run_id'])
    assert run.owner_id == host.home_paths.owner_id == 'local/main'
    assert run.business_context == {} and target.read_text() == 'once'
    step = run.steps[0]
    binding = step.escalation_result['tool_operation_binding']
    assert binding['owner_id'] == run.owner_id
    assert binding['tool_name'] == 'write_file' and binding['args_hash']
    assert binding['effect_attempt_id'] == step.escalation_result['attempt_id']
    assert 'tool_operation_binding_error' not in step.escalation_result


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




def test_unknown_native_write_still_holds_claim_when_later_tool_is_forbidden(host):  # noqa: F811
    host._current_run_params.allowed_tools.append('native_counter')
    target = host.effective_workspace_root / 'unknown-claim.txt'
    calls = []
    counter = CounterTool()
    counter.runtime_policy = replace(counter.runtime_policy,
        approval_policy=ApprovalPolicy(mode='never'),
        effect_resolver=EffectResolverPolicy(default_effect='mutating'),
        idempotency_policy=IdempotencyPolicy(scope='operation'))
    def execute(params):
        calls.append(params)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('once')
        raise TimeoutError('actual write completed, response unavailable')
    counter.execute = execute
    host.tools.register(counter)
    tool = host.tools.tools['workflows']
    definition = flow('unknown-claim', [{'step_id': 'write', 'name': 'unknown write', 'mode': 'tool_call',
        'on_error': 'fail', 'tool_spec': {'tool_name': 'native_counter', 'arguments': {'value': 7}}}])
    assert tool.execute({'action': 'save', 'description': '测试描述', 'workflow_id': 'unknown-claim', 'definition': definition}).ok
    first = tool.execute({'action': 'run', 'workflow_id': 'unknown-claim', 'concurrency_policy': 'skip_if_running'})
    assert not first.ok
    stored = WorkflowRunStore(host.home_paths.owner_home_dir).load_run(first.result_envelope['workflow_run_id'])
    assert stored.steps[0].escalation_result['tool_receipt']['effect_outcome'] == 'unknown'
    assert stored.steps[0].escalation_result['effect_started'] is True
    host._current_run_params.allowed_tools.remove('native_counter')
    following = tool.execute({'action': 'run', 'workflow_id': 'unknown-claim', 'concurrency_policy': 'skip_if_running'})
    # PA 11c7403b3（设计 §2.1，手动运行同样适用）：下一次运行关闭留有未确认效果的旧运行（closed_unknown、不重做）后照常准入；
    #   本例新运行自己的步骤因工具已被禁用而失败，原写入不会再执行。
    assert following.result_envelope['status'] == 'failed'
    assert [(step['step_id'], step['status'], step['error_code']) for step in following.result_envelope['steps']] \
        == [('write', 'failed', 'TOOL_NOT_ALLOWED')]
    closed = WorkflowRunStore(host.home_paths.owner_home_dir).load_run(first.result_envelope['workflow_run_id'])
    facts = closed.steps[0].escalation_result
    assert closed.status == 'failed'
    assert facts['closure']['superseding_run_id'] == following.result_envelope['workflow_run_id']
    assert facts['effect_settlement']['decision'] == 'closed_unknown'
    assert facts['effect_settlement']['original_effect_outcome'] == 'unknown'
    assert len(calls) == 1 and target.read_text() == 'once'






def test_business_item_requires_host_business_scope_before_handler(host):  # noqa: F811
    params = host._current_run_params
    params.allowed_tools.append('write_file')
    target = host.effective_workspace_root / 'must-not-write.txt'
    definition = flow('scope-required-item', [{'step_id': 'write', 'name': 'write', 'mode': 'tool_call',
        'on_error': 'fail', 'config': {'business_effect': {'item_key': 'item-7', 'configuration_key': 'v1'}},
        'tool_spec': {'tool_name': 'write_file', 'arguments': {'path': str(target), 'content': 'forbidden'}}}])
    tool = host.tools.tools['workflows']
    assert tool.execute({'action': 'save', 'description': '测试描述', 'workflow_id': 'scope-required-item', 'definition': definition}).ok
    tool.execute({'action': 'run', 'workflow_id': 'scope-required-item'})
    [run] = WorkflowRunStore(host.home_paths.owner_home_dir).list_runs(limit=10)
    step = run.steps[0]
    assert step.error_code == 'WORKFLOW_BUSINESS_EFFECT_SCOPE_REQUIRED'
    assert step.escalation_result['tool_receipt']['effect_outcome'] == 'not_started'
    assert step.escalation_result['effect_started'] is False and not target.exists()
    assert 'prior_watermark' not in step.escalation_result


@pytest.mark.parametrize('field', ['owner_id', 'task_id', 'scope_key', 'item_key'])
def test_business_item_identity_different_authoritative_partition_is_independent(field):
    from agent_py_agent.agent.contracts.idempotency import BusinessEffectIdentity
    identity = BusinessEffectIdentity('owner-a', 'task-a', 'space-config-version-a', 'item-a')
    assert replace(identity, **{field: 'different'}).operation_id != identity.operation_id
