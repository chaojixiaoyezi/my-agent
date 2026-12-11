"""真实原生回执按全部步骤汇总效果，不让末步未执行吞掉前序写入。"""
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.tooling.models import (
    ApprovalPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.workflows.analysis_isolation import resolve_analysis_isolation
from agent_py_agent.agent.workflows.business_scope import WorkflowRunContextFactory
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.tests.test_acceptance_workflow_native_ports import CounterTool, flow
from agent_py_agent.tests.test_acceptance_workflow_native_ports import wire as wire


def _wire_effect_ports(agent):
    class _Dispatcher:
        def execute_scoped(self, tool_name, arguments, *, owner_id, space_id, idempotency_key,
                           logical_step_key, run, step):
            params = RunParams(run_id=run.workflow_run_id, request_id='effect-' + run.workflow_run_id,
                               attempt_id=step.escalation_result['attempt_id'], allowed_tools=[tool_name], save=False)
            with host_turn_scope(agent, '', params, reason='workflow_effect_test', tool_rounds=1) as turn:
                snapshot = agent.tools.runtime_snapshot(allowed_tools=[tool_name], run_id=turn.params.run_id)
                runtime = snapshot.runtime(tool_name)
                call = ToolCall(logical_step_key, tool_name, arguments, 'native',
                                runtime.model_spec.schema_hash, turn.params.run_id,
                                turn.params.request_id, turn.params.attempt_id,
                                operation_id=logical_step_key, idempotency_key=logical_step_key)
                result = agent.tools.execute_tool(call, runtime_snapshot=snapshot,
                    write_boundary=write_boundary_with_runtime_ledger(agent, turn.params),
                    trusted_run_context={'run_scope': {'run_id': turn.params.run_id,
                        'task_id': turn.params.task_id, 'attempt_id': turn.params.attempt_id}}).result
                turn.runtime_status = 'ok' if result.ok else 'failed'
                return {**result.to_dict(), 'ok': result.ok,
                        'operation_id': result.operation.operation_id if result.operation is not None else '',
                        'effect_outcome': result.effect_outcome,
                        'error_message': result.output if not result.ok else ''}

    def analyze(spec, context, resolved):
        raise AssertionError('analysis_handler should not be reached after preflight refusal')

    analyze.preflight = lambda spec: resolve_analysis_isolation(
        getattr(agent, '_current_run_params', None), step_config=spec.get('config'))

    def engine_factory(owner_home, **options):
        engine = WorkflowEngine(owner_home, workspace_root=agent.effective_workspace_root,
                                analysis_handler=analyze, **options)
        engine.tool_dispatcher = _Dispatcher()
        return engine

    agent.workflow_engine_factory = engine_factory
    agent.business_context_provider = WorkflowRunContextFactory()


@pytest.mark.parametrize('prefix,expected', [('absent', 'not_started'), ('read', 'none'),
                                             ('write', 'committed'), ('unknown_write', 'unknown')])
def test_real_http_failed_workflow_preserves_prefix_effect(wire, tmp_path, prefix, expected):
    agent, client = wire
    _wire_effect_ports(agent)
    steps = []
    target = tmp_path / 'effect.txt'
    if prefix != 'absent':
        tool = CounterTool()
        if prefix != 'read':
            tool.runtime_policy = replace(tool.runtime_policy,
                effect_resolver=EffectResolverPolicy('mutating'),
                approval_policy=ApprovalPolicy('never'), idempotency_policy=IdempotencyPolicy('operation'))
            original = tool.execute
            def execute(params):
                target.write_text('committed', encoding='utf-8')
                if prefix == 'unknown_write':
                    raise TimeoutError('write completed but acknowledgement missing')
                return original(params)
            tool.execute = execute
        agent.tools.register(tool)
        steps.append({'step_id': 'prefix', 'name': 'prefix', 'mode': 'tool_call', 'on_error': 'fail',
                      'tool_spec': {'tool_name': 'native_counter', 'arguments': {'value': 7}}})
    steps.append({'step_id': 'analysis', 'name': 'analysis', 'mode': 'llm_skill_analysis', 'on_error': 'fail',
                  'config': {'analysis_isolation': 'lightweight_subagent'}})
    name = 'effect-' + prefix.replace('_', '-')
    assert client.call('workflows.create', {'definition': flow(name, steps)})['ok']
    started = client.call('workflows.run', {'workflow_ref': name})
    run_id = started['data']['workflow_run_id']
    result = client.call('workflow_runs.get', {'workflow_run_id': run_id})
    assert result['ok'], result
    data = result['data']
    assert data['run']['status'] == 'failed' and data['run']['effect_outcome'] == expected, data
    if prefix != 'unknown_write':
        error = data['steps'][-1]['error']
        assert error['code'] == 'WORKFLOW_ISOLATION_UNAVAILABLE'
        details = {item['key']: item['value'] for item in error['details']}
        assert details['effect_outcome'] == 'not_started'
        assert details['next_action'] == 'use_native_tool_call_steps_then_explicit_stateless_skill'
        assert '未执行模型或工具' in error['message']
    else:
        assert data['steps'][0]['error']['code'] == 'TOOL_OPERATION_OUTCOME_UNKNOWN'
    assert target.exists() == (prefix in ('write', 'unknown_write'))
    assert len(json.dumps(data)) > 0
