"""从真实资产、运行记录和工具入口验证拒绝后的指引。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine
from agent_py_agent.tests.test_pa_run_robustness import _WORKFLOW, _engine, _result


@pytest.fixture(params=['local/main', 'providers/feishu/users/ou_guidance_test'], ids=['tui', 'feishu'])
def home(tmp_path, request):
    owner = tmp_path / 'owners' / request.param
    owner.mkdir(parents=True)
    return owner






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




