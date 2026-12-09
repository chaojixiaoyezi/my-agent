"""S2：工作流宽松草稿、发布（完整校验 + R2）、complete_draft 确定性补全与草稿预览。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.description_scope import read_description_block
from agent_py_agent.agent.assets.revision_history import get_draft, list_versions
from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.execution_policy import resolve_execution_target
from agent_py_agent.agent.scheduler.schedule import ScheduleValidationError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool


# LLM: TUI 主 owner 与飞书群 owner 两种真实目录布局。
# 函数用途: 返回参数化的 owner 根目录。
@pytest.fixture(params=['owners/local/main', 'owners/providers/feishu/groups/oc_s2'], ids=['tui', 'feishu'])
def owner_home(request, tmp_path):
    home = tmp_path / request.param
    home.mkdir(parents=True)
    return home


# LLM: 工具输出是 JSON 文本。
# 函数用途: 执行工具并返回 (结果, 解析后的输出)。
def _call(tool, params):
    result = tool.execute(params)
    return result, json.loads(result.output)


# LLM: 草稿步骤只给 step_id/name/mode 与画布字段；第一步缺 script_id。
# 函数用途: 生成一个画布草稿定义。
def _canvas(script_id=None):
    first = {'step_id': 'pull', 'name': '拉取告警', 'mode': 'deterministic_script', 'next_step_ids': ['triage'],
             'ui_position': {'x': 10, 'y': 20}}
    if script_id:
        first['script_id'] = script_id
    # 工具 Schema 仍要求描述符三个数组键；宽松只针对步骤。
    return {'descriptor': {'name': '告警日报', 'io_contract': {'inputs': ['day'], 'outputs': []},
                           'access_targets': [], 'data_sources': [], 'credential_refs': []},
            'steps': [first,
                      {'step_id': 'triage', 'name': '告警分诊', 'mode': 'llm_skill_analysis',
                       'next_step_ids': ['notify'], 'condition': {'op': 'gt', 'ref': {'step_id': '$inputs', 'key': 'day'},
                                                                  'value': 0}},
                      {'step_id': 'notify', 'name': '通知值班群', 'mode': 'deterministic_script'}]}


# LLM: 用真实工具登记两个带描述的脚本，再放一个自建 skill。
# 函数用途: 准备 complete_draft 的候选资产。
def _candidates(home):
    tool = ScriptsTool(home)
    for script_id, name, text, outputs in (('fetch_alerts', '拉取告警', '从告警平台拉取最新告警列表', ['alerts']),
                                           ('send_report', '发送日报', '把日报发到邮件', [])):
        result = tool.execute({'action': 'register', 'effects': 'external', 'script_id': script_id, 'code': 'print(1)\n',
                               'description': text,
                               'descriptor': {'name': name, 'access_targets': [], 'data_sources': [],
                                              'credential_refs': [], 'io_contract': {'inputs': [], 'outputs': outputs}}})
        assert result.ok, result.output
    skill = home / 'skills' / 'triage'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('---\nname: triage\ndescription: 告警分诊与归类\n---\n正文\n')


# LLM: 草稿只进草稿叶：正式 Store 读不到、run 拒绝、调度执行目标解析失败；画布字段原样保留。
# 函数用途: 验证宽松草稿不发布、不能被运行或引用。
def test_lenient_draft_is_saved_but_not_published_or_runnable(owner_home):
    tool = WorkflowsTool(owner_home)
    result, data = _call(tool, {'action': 'save', 'workflow_id': 'daily', 'definition': _canvas(), 'draft': True})
    assert result.ok, result.output
    assert data['published'] is False and data['draft']['asset_id'] == 'daily'
    assert WorkflowStore(owner_home).get_workflow('daily') is None
    assert list_versions(owner_home, 'workflow', 'daily') == []
    _, payload = tool._read_draft('daily')
    assert [step.get('next_step_ids') for step in payload['steps']] == [['triage'], ['notify'], None]
    assert payload['steps'][0]['ui_position'] == {'x': 10, 'y': 20} and 'condition' in payload['steps'][1]
    run, run_data = _call(tool, {'action': 'run', 'workflow_id': 'daily'})
    assert not run.ok
    guarded, guarded_data = _call(tool, {'action': 'run', 'workflow_id': 'daily', 'draft': True})
    assert not guarded.ok and guarded_data['error'].startswith('ASSET_DRAFT_ACTION_UNSUPPORTED:')
    bad = _canvas()
    del bad['steps'][1]['mode']
    invalid, invalid_data = _call(tool, {'action': 'save', 'workflow_id': 'daily', 'definition': bad, 'draft': True})
    assert not invalid.ok and invalid.error_code == 'TOOL_INVALID_ARGUMENTS'
    assert 'steps' in json.dumps(invalid_data['issues'])
    # 绕过工具 JSON schema 直接走宽松校验时同样拒绝，错误以机器码和字段路径开头。
    blank = _canvas()
    blank['steps'][0]['name'] = '  '
    with pytest.raises(ValueError, match=r'^ASSET_DEFINITION_INVALID: definition\.steps\[0\]\.name'):
        tool._lenient_draft_payload(blank, 'daily')


# LLM: 调度只经工具 Store 解析执行目标；草稿不在正式目录，固定版本目标必须失败。
# 函数用途: 验证草稿不能成为监控执行目标（TUI 主 owner 与飞书群 owner 各一次）。
@pytest.mark.parametrize('group', ['', 'oc_s2'], ids=['tui', 'feishu'])
def test_draft_is_not_a_scheduler_execution_target(tmp_path, group):
    agent = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'),
                                    my_agent_owner_provider='feishu' if group else 'local',
                                    my_agent_owner_kind='group' if group else 'main',
                                    my_agent_owner_id=group or 'main', enable_plugins=False), tmp_path)
    tool = WorkflowsTool(agent.home_paths.owner_home_dir)
    assert tool.execute({'action': 'save', 'workflow_id': 'daily', 'definition': _canvas(), 'draft': True}).ok
    with pytest.raises(ScheduleValidationError):
        resolve_execution_target(agent, {'kind': 'workflow', 'asset_id': 'daily', 'pinned_version': 1})


# LLM: 发布=完整保存 + R2：缺描述拒绝且草稿保留；成功发布后草稿删除、版本 1，描述块写入旁路文件。
# 函数用途: 验证发布要求描述与完整校验。
def test_publish_requires_description_and_full_validation(owner_home):
    _candidates(owner_home)
    tool = WorkflowsTool(owner_home)
    complete = _canvas('fetch_alerts')
    complete['steps'][1]['skill_ids'] = ['triage']
    complete['steps'][2]['script_id'] = 'send_report'
    assert tool.execute({'action': 'save', 'workflow_id': 'daily', 'definition': complete, 'draft': True}).ok
    stale = tool.execute({'action': 'publish', 'workflow_id': 'daily'})
    assert not stale.ok and stale.reported_error_code == 'ASSET_DESCRIPTION_STALE'
    assert get_draft(owner_home, 'workflow', 'daily') is not None
    published, data = _call(tool, {'action': 'publish', 'workflow_id': 'daily', 'description': '每天拉告警、分诊、发值班群'})
    assert published.ok, published.output
    assert data['version_recording']['version'] == 1 and data['publish_complete'] is True
    assert get_draft(owner_home, 'workflow', 'daily') is None
    stored = WorkflowStore(owner_home).get_workflow('daily')
    assert 'asset_description' not in stored.descriptor.metadata
    assert read_description_block(owner_home, 'workflow', 'daily')['text'] == '每天拉告警、分诊、发值班群'
    assert [step.script_id for step in stored.steps] == ['fetch_alerts', '', 'send_report']


# LLM: 建议按词覆盖率确定性排序；找不到时给新建建议；默认值、步骤描述与输入骨架进 after，逐步给出变动字段。
# 函数用途: 验证 complete_draft 的建议、新建提示、差异与只读性。
def test_complete_draft_proposals_defaults_and_diff(owner_home):
    _candidates(owner_home)
    tool = WorkflowsTool(owner_home)
    assert tool.execute({'action': 'save', 'workflow_id': 'daily', 'definition': _canvas(), 'draft': True}).ok
    before = get_draft(owner_home, 'workflow', 'daily')
    result, data = _call(tool, {'action': 'complete_draft', 'workflow_id': 'daily'})
    assert result.ok, result.output
    again = json.loads(tool.execute({'action': 'complete_draft', 'workflow_id': 'daily'}).output)
    assert again == data
    assert data['published'] is False and get_draft(owner_home, 'workflow', 'daily') == before
    assert WorkflowStore(owner_home).get_workflow('daily') is None
    pull, triage, notify = data['steps']
    assert pull['proposals'][0]['id'] == 'fetch_alerts' and pull['needs_new_asset'] == []
    assert triage['proposals'][0]['reference'] == 'owner:triage'
    assert notify['proposals'] == []
    assert notify['needs_new_asset'][0]['kind'] == 'script'
    assert notify['needs_new_asset'][0]['suggested_id'] == 'notify'
    assert '告警日报（daily）' in notify['needs_new_asset'][0]['description_draft']
    assert pull['after']['timeout_seconds'] == 120 and pull['after']['on_error'] == 'escalate_to_agent'
    assert pull['after']['description'] == '拉取告警。上一步：无；下一步：triage。'
    assert set(pull['changed_fields']) == {'description', 'on_error', 'timeout_seconds', 'inputs_map'}
    assert pull['after']['inputs_map'] == {'day': {'step_id': '$inputs', 'key': 'day'}}
    assert 'script_id' not in pull['after']
    # 采纳第一步建议后再补全：下游拿到上游脚本输出的输入骨架。
    adopted = _canvas('fetch_alerts')
    assert tool.execute({'action': 'save', 'workflow_id': 'daily', 'definition': adopted, 'draft': True}).ok
    data = json.loads(tool.execute({'action': 'complete_draft', 'workflow_id': 'daily'}).output)
    assert data['steps'][1]['after']['inputs_map'] == {'alerts': {'step_id': 'pull', 'key': 'alerts'}}
    saved = tool.execute({'action': 'save', 'workflow_id': 'daily', 'definition': data['definition'], 'draft': True})
    assert saved.ok and json.loads(saved.output)['stripped_metadata_keys'] == []
    missing = tool.execute({'action': 'complete_draft', 'workflow_id': 'absent'})
    assert not missing.ok and json.loads(missing.output)['error_code'] == 'ASSET_DRAFT_NOT_FOUND'


# LLM: 草稿预览只做无副作用的步骤解析，不运行脚本；没有草稿时如实报缺失。
# 函数用途: 验证 preview(draft=true)。
def test_preview_draft(owner_home):
    _candidates(owner_home)
    tool = WorkflowsTool(owner_home)
    draft = _canvas('fetch_alerts')
    draft['steps'][1]['skill_ids'] = ['triage']
    assert tool.execute({'action': 'save', 'workflow_id': 'daily', 'definition': draft, 'draft': True}).ok
    result, data = _call(tool, {'action': 'preview', 'workflow_id': 'daily', 'draft': True, 'inputs': {'day': 1}})
    assert result.ok, result.output
    assert data['draft'] is True and data['status'] == 'previewed' and data['llm_involved'] is False
    assert [step['step_id'] for step in data['steps']] == ['triage']
    missing = tool.execute({'action': 'preview', 'workflow_id': 'absent', 'draft': True})
    assert not missing.ok and json.loads(missing.output)['error_code'] == 'ASSET_DRAFT_NOT_FOUND'
