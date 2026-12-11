"""从真实资产、运行记录和工具入口验证拒绝后的指引。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine
from agent_py_agent.tests.test_pa_run_robustness import _WORKFLOW, _engine, _result


@pytest.fixture(params=['local/main', 'providers/feishu/users/ou_guidance_test'], ids=['tui', 'feishu'])
def home(tmp_path, request):
    owner = tmp_path / 'owners' / request.param
    owner.mkdir(parents=True)
    return owner


@pytest.mark.parametrize('closure', ['unknown_not_redone', 'failed_not_resumed', 'settled_by_decision'])
def test_closed_run_guidance_uses_actual_steps(home, closure):
    unknown = closure != 'failed_not_resumed'
    engine = _engine(home, [_result(ok=False, outcome='unknown' if unknown else 'failed',
                                    basis='undetermined' if unknown else 'declared_read_only'), _result(ok=True)])
    first = engine.run_workflow(_WORKFLOW, {}, concurrency_policy='skip_if_running')
    run_id = first.workflow_run_id
    tool = WorkflowsTool(home)
    if closure == 'settled_by_decision':
        tool._settle_run({'workflow_run_id': run_id, 'decision': 'confirm_done'}, foreground_user=True)
    else:
        assert engine.run_workflow(_WORKFLOW, {}, concurrency_policy='skip_if_running').status == 'succeeded'
    args = {'workflow_run_id': run_id}
    inspection = tool.execute({'action': 'inspect_run', **args})
    facts = json.loads(inspection.output)['steps'][0]['escalation_result']
    assert facts['closure']['outcome'] == ('confirm_done' if closure == 'settled_by_decision' else closure)
    refusal = tool.execute({'action': 'resume', **args})
    assert refusal.error_code == 'WORKFLOW_RUN_CLOSED_BY_NEWER_RUN'
    assert refusal.effect_outcome == 'not_started' and 'inspect_run' in refusal.next_action
    if closure == 'unknown_not_redone':
        assert all(word in refusal.next_action for word in ('已发生', '放弃', '重做一次', '本人'))
        assert refusal.result_envelope['awaiting_step_ids'] == ['collect']
    else:
        assert '无需裁决' in refusal.next_action and '本人' in refusal.next_action
        assert 'settle_run' not in refusal.next_action and '重做一次' not in refusal.next_action
        assert refusal.result_envelope['awaiting_step_ids'] == []
        settled = tool.execute({'action': 'settle_run', **args, 'decision': 'confirm_not_done'})
        assert settled.error_code == 'WORKFLOW_RUN_NOT_UNSETTLED'
        assert settled.result_envelope['details']['allowed_decisions'] == {} and 'inspect_run' in settled.next_action
    assert tool.execute({'action': 'inspect_run', **args}).output == inspection.output


def test_recycled_workflow_refuses_even_if_enabled(home):
    from agent_py_agent.agent.workflows.reference_sources import WorkflowManagementService
    from agent_py_agent.tests.test_wf_g6_reference_sources_recycle import _create_unassigned_flow

    owner_id = home.relative_to(next(p for p in home.parents if p.name == 'owners')).as_posix()
    actor = SimpleNamespace(owner_id=owner_id)
    service = WorkflowManagementService(home, owner_id=owner_id, authorize=lambda actor, action, ref: True)
    _create_unassigned_flow(service, actor, 'sample')
    store = WorkflowStore(home)
    view = service.execute('workflows.recycle', {'workflow_ref': 'sample'}, actor=actor,
                           expected_revision=store.get_workflow('sample').descriptor.revision,
                           idempotency_key='guidance-recycle')
    assert view['lifecycle'] == 'recycled'
    store.set_enabled('sample', True)
    assert store.get_workflow('sample').enabled
    tool = WorkflowsTool(home, business_binding_provider=lambda: (service, actor))
    reply = tool.execute({'action': 'run', 'workflow_id': 'sample'})
    assert not reply.ok and reply.error_code == 'WORKFLOW_RECYCLED' and reply.effect_outcome == 'not_started'
    assert 'workflows.restore' in reply.next_action and 'asset_delivery(' not in reply.next_action


def test_disabled_project_script_points_to_its_own_project(home, tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    store = ScriptStore(home, workspace_root=project)
    store.save_script(AssetDescriptor('probe', 'script', '项目脚本', enabled=False),
                      'print("{}")', target_scope='workspace')
    result = ScriptRunner(home, workspace_root=project, use_sandbox=False).run_script('probe')
    assert result.error_code == 'ASSET_DISABLED_BY_OWNER' and result.effect_outcome == 'not_started'
    assert '项目' in result.stderr_preview and 'asset_delivery(' not in result.stderr_preview
    reply = ScriptsTool(home, workspace_root=project).execute({'action': 'run', 'script_id': 'probe'})
    assert reply.error_code == 'ASSET_DISABLED_BY_OWNER' and reply.effect_outcome == 'not_started'
    assert '项目' in reply.next_action and 'asset_delivery(' not in reply.next_action
    engine = WorkflowEngine(home, workspace_root=project)
    with pytest.raises(ValueError) as error:
        engine._require_step_enabled({'script_id': 'probe'})
    assert '项目' in str(error.value) and 'asset_delivery(' not in str(error.value)


def test_register_example_runs_and_failed_external_items_reach_script_receipt(home):
    spec = ScriptsTool.model_spec
    example = next(json.loads(value) for value in spec.hints.examples if '"action":"register"' in value)
    tool = ScriptsTool(home)
    saved = tool.execute(example)
    assert saved.ok, saved.output
    assert ScriptRunner(home, use_sandbox=False).run_script(example['script_id']).ok
    store = ScriptStore(home)
    line = 'import sys\nprint(\'{"ok":false,"failed_items":["item-1"]}\', file=sys.stderr)\nsys.exit(1)\n'
    store.save_script(AssetDescriptor('failure', 'script', '故障回执'), line)
    result = ScriptRunner(home, use_sandbox=False).run_script('failure')
    assert not result.ok and result.error_code == 'SCRIPT_EXIT_NONZERO' and 'item-1' in result.stderr_preview
    store.save_script(AssetDescriptor('business', 'script', '业务字段'), 'print(\'{"ok":false}\')\n')
    assert ScriptRunner(home, use_sandbox=False).run_script('business').ok
    assert '非零' in spec.description and '失败项' in spec.description
    assert '非零' in spec.input_schema['properties']['code']['description']


def test_tool_discovery_summaries_and_rollback_calls_are_complete():
    for spec in (ScriptsTool.model_spec, WorkflowsTool.model_spec):
        assert len(spec.hints.deferred_summary) <= 60
        assert '回滚' in spec.hints.deferred_summary and '运行' in spec.hints.deferred_summary
        assert '改回去' in spec.description
        assert '无需本人提供编号' in spec.description
        for field in ('versions', 'rollback', 'to_version', 'expected_revision', 'change_basis'):
            assert field in spec.description


def test_invalid_concurrency_and_paused_run_return_a_next_call(home):
    tool = WorkflowsTool(home)
    invalid = tool.execute({'action': 'run', 'workflow_id': 'sample', 'concurrency_policy': 'guess'})
    assert invalid.effect_outcome == 'not_started'
    assert all(policy in invalid.next_action for policy in ('allow', 'skip_if_running', 'queue'))
    paused = tool._outcome_from_action_data({'action': 'run'}, {
        'status': 'paused_for_resume', 'needs_repair': True, 'workflow_run_id': 'run_sample'})
    assert 'workflows(' in paused.next_action and 'run_sample' in paused.next_action
    paused.result_envelope['effect_outcome'] = 'unknown'
    unknown = tool._finalize_scoped_outcome({'action': 'run'}, paused)
    assert unknown.error_code == 'WORKFLOW_RECONCILIATION_REQUIRED'
    assert not unknown.result_envelope['recovery_query']['resume_permitted']
    assert '本人' in unknown.next_action and '按恢复选项' not in unknown.next_action
