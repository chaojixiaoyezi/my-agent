"""WF-11 身份切片：纯值合同以及真实引擎/注册表回执身份。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.models import StepExecutionRecord, WorkflowRunRecord
from agent_py_agent.agent.workflows.query_health import (
    build_workflow_health_view,
    summarize_run_step_health,
)
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore


def make_run(step):
    return WorkflowRunRecord(workflow_run_id='identity-unit-run', workflow_id='identity-unit',
        owner_id='unit-owner', trigger_kind='manual', status='succeeded', started_at=0.0,
        ended_at=0.0, duration_ms=0.0, steps=(step,))


@pytest.mark.parametrize('mode,effect,escalation,child,expected', [
    ('llm_skill_analysis', 'effect-only', {}, '', ''),
    ('subworkflow', 'child-run', {'subworkflow_receipt': {'child_run_id': 'child-run'}}, 'child-run', ''),
    ('tool_call', 'effect', {'tool_receipt': {'operation_id': 'canonical-operation'}}, '', 'canonical-operation'),
    ('tool_call', 'same-text', {'tool_receipt': {'operation_id': 'same-text'}}, '', 'same-text'),
    # 未证来源的顶层operation可能是非工具领域操作，不能自动当作tool-operation。
    ('subworkflow', 'child-run', {'operation_id': 'child-run'}, 'child-run', ''),
])
def test_health_reference_sources(mode, effect, escalation, child, expected):
    step = StepExecutionRecord(step_id='step', name='step', mode=mode, status='succeeded',
        started_at=0.0, ended_at=0.0, duration_ms=0.0, llm_involved=False, effect_id=effect,
        escalation_result=escalation, subworkflow_run_id=child)
    [summary] = summarize_run_step_health(make_run(step))['steps']
    assert summary['effect_id'] == effect
    assert summary['operation_id'] == expected
    assert summary['subworkflow_run_id'] == child
    assert summary['duration_ms'] == 0.0


class ReceiptTool(BaseTool):
    """仅替换叶端业务体；注册表、引擎、原存储及策略不替换。"""

    model_spec = ToolModelSpec('identity_receipt', '离线回执协议探针',
        {'type': 'object', 'properties': {}, 'additionalProperties': False})
    runtime_policy = ToolRuntimePolicy(EffectResolverPolicy(default_effect='read_only'))

    def __init__(self, protocol, supplied):
        self.protocol, self.supplied = protocol, supplied
        self.calls = 0

    def execute_scoped(self, params, **kwargs):
        return self.execute(params)

    def execute(self, params):
        self.calls += 1
        if self.protocol == 'sequence':
            return {'ok': self.calls != 2, 'value': self.calls, 'error_code': 'TOOL_ERROR' if self.calls == 2 else ''}
        if self.protocol == 'exception':
            raise ConnectionError('offline identity failure')
        if self.protocol == 'scalar':
            return 'offline scalar result'
        ok = not self.protocol.endswith('failure')
        if self.protocol.startswith('typed'):
            outcome = ToolHandlerOutcome('identity_receipt', ok, json.dumps({'value': 7}),
                operation_id=self.supplied, error_code='' if ok else 'TOOL_ERROR')
            # 测试扩展形状：人为附加可序列化result，不代表标准裸Outcome已适配。
            outcome.result = {'value': 7}
            return outcome
        result = {'ok': ok, 'value': 7}
        if self.supplied:
            result['operation_id'] = self.supplied
        if not ok:
            result['error_code'] = 'TOOL_ERROR'
        return result


@pytest.mark.parametrize('protocol', ['typed-success', 'typed-failure', 'dict-success', 'dict-failure', 'scalar', 'exception'])
@pytest.mark.parametrize('supplied', ['', 'receipt-operation'])
def test_real_engine_registry_receipt_identity(tmp_path, protocol, supplied):
    """真实Registry工具对象端口(C分支)，不是默认_WorkflowToolDispatcher端口。"""
    registry = ToolRegistry(ToolRegistryParams(workspace_root=tmp_path, max_chars=1000,
        max_entries=10, max_matches=10, web_max_chars=1000, http_timeout=1,
        catalog_limit=10, retrieval_limit=1, vector_search_enabled=False))
    tool = ReceiptTool(protocol, supplied)
    registry.register(tool)
    engine = WorkflowEngine(tmp_path)
    engine.tool_registry = registry
    definition = WorkflowDefinition(AssetDescriptor(id='identity-flow', kind='workflow',
        name='身份合同', owner_id='unit-owner'), (WorkflowStepSpec(step_id='call', name='call',
        mode='tool_call', on_error='fail', tool_spec={'tool_name': 'identity_receipt'}),))
    WorkflowStore(tmp_path).save_workflow(definition)
    try:
        run = engine.run_workflow(definition)
        step = run.steps[0]
        failed = protocol.endswith('failure') or protocol == 'exception'
        assert run.status == ('failed' if failed else 'succeeded'), run.to_dict()
        assert step.status == run.status
        assert tool.calls == 1
        receipt = step.escalation_result['tool_receipt']
        assert receipt['status'] == step.status
        assert receipt['effect_id'] == step.effect_id
        assert step.effect_id.startswith('workflow:' + run.workflow_run_id + ':call:')
        expected = supplied if protocol not in ('scalar', 'exception') else ''
        assert receipt['operation_id'] == expected
        saved = WorkflowRunStore(tmp_path).load_run(run.workflow_run_id)
        assert saved.steps[0].escalation_result['tool_receipt'] == receipt
        assert summarize_run_step_health(saved)['steps'][0]['operation_id'] == expected
        view = build_workflow_health_view(engine.store, workflow_id='identity-flow', limit=10)
        assert view['canonical_references']['operation_ids'] == ([expected] if expected else [])
        assert view['canonical_references']['effect_ids'] == [step.effect_id]
    finally:
        registry.close_mcp_clients()


def test_missing_operation_does_not_break_resume_or_reexecute_confirmed_step(tmp_path):
    registry = ToolRegistry(ToolRegistryParams(workspace_root=tmp_path, max_chars=1000,
        max_entries=10, max_matches=10, web_max_chars=1000, http_timeout=1,
        catalog_limit=10, retrieval_limit=1, vector_search_enabled=False))
    tool = ReceiptTool('sequence', '')
    registry.register(tool)
    engine = WorkflowEngine(tmp_path)
    engine.tool_registry = registry
    definition = WorkflowDefinition(AssetDescriptor(id='identity-resume', kind='workflow',
        name='身份恢复', owner_id='unit-owner'), tuple(WorkflowStepSpec(step_id=sid, name=sid,
        mode='tool_call', on_error='fail', tool_spec={'tool_name': 'identity_receipt'})
        for sid in ('first', 'second')))
    WorkflowStore(tmp_path).save_workflow(definition)
    try:
        failed = engine.run_workflow(definition)
        assert failed.status == 'failed' and tool.calls == 2
        first = failed.steps[0].to_dict()
        assert first['status'] == 'succeeded'
        assert first['escalation_result']['tool_receipt']['operation_id'] == ''
        resumed = engine.resume_workflow_run(failed.workflow_run_id, from_step_id='second')
        assert resumed.status == 'succeeded' and tool.calls == 3, resumed.to_dict()
        assert resumed.steps[0].to_dict() == first
        assert all(s.escalation_result['tool_receipt']['operation_id'] == '' for s in resumed.steps)
        assert build_workflow_health_view(engine.store, workflow_id='identity-resume', limit=10)[
            'canonical_references']['operation_ids'] == []
    finally:
        registry.close_mcp_clients()
