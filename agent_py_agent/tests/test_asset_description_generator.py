"""资产描述生成：兜底模板、脱敏、长度上限，以及辅助模型调用的成功、失败和取消路径。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import description_generator as gen
from agent_py_agent.agent.assets.asset_description import DESCRIPTION_MAX_SIZE
from agent_py_agent.agent.conversation import auxiliary_model_call

_SECRET = 'sk-live-' + 'a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6'


def _monitor_snapshot():
    return {
        'name': '邮箱广告清理', 'alias': 'job11',
        'prompt': f'每 30 分钟检查邮箱，删除广告邮件。api_key={_SECRET}',
        'rules': [
            {'id': 'rule1', 'name': '巡检', 'schedule_text': '每 30 分钟', 'use_llm': True,
             'uses': [{'kind': 'script', 'id': 'mail_scan'}]},
            {'id': 'rule2', 'name': '日报', 'schedule_text': '每天 09:00', 'use_llm': False},
        ],
        'uses': [{'kind': 'skill', 'id': 'ad_rules'}],
        'delivery': '回复到原会话',
    }


def test_fallback_monitor_lists_rules_assets_and_hides_secret():
    text = gen.deterministic_description('monitor', _monitor_snapshot())
    assert '邮箱广告清理（job11）' in text
    assert '巡检：每 30 分钟，调用模型执行，用到 固定脚本 mail_scan' in text
    assert '日报：每天 09:00，不调用模型' in text
    assert 'skill ad_rules' in text
    assert '回复到原会话' in text
    assert _SECRET not in text
    assert len(text) <= DESCRIPTION_MAX_SIZE


def test_fallback_workflow_lists_steps_in_order_with_branches():
    snapshot = {'name': '巡检流程', 'steps': [
        {'step_id': 'run', 'name': '跑一轮', 'mode': 'deterministic_script', 'script_id': 'run_round',
         'next_step_ids': ['exit']},
        {'step_id': 'exit', 'name': '按退出码分支', 'mode': 'condition_branch',
         'condition': {'op': 'eq', 'left': 'exit_code', 'right': 10}, 'next_step_ids': ['judge']},
        {'step_id': 'judge', 'name': '逐条判定', 'mode': 'llm_skill_analysis', 'skill_ids': ['judge_rules']},
    ]}
    text = gen.deterministic_description('workflow', snapshot)
    assert text.index('1. 跑一轮') < text.index('2. 按退出码分支') < text.index('3. 逐条判定')
    assert '固定脚本 run_round' in text and '下一步：按退出码分支' in text
    assert 'skill judge_rules' in text and '条件：' in text


def test_fallback_script_uses_first_comment_and_skill_uses_frontmatter():
    script = gen.deterministic_description('script', {
        'name': 'judge', 'path': 'monitor/judge.py', 'interpreter': 'python3',
        'content': '#!/usr/bin/env python3\n# 把判定结果写回意见表\nimport sys\n'})
    assert '把判定结果写回意见表' in script and 'monitor/judge.py（python3）' in script
    skill = gen.deterministic_description('skill', {'name': 'x', 'frontmatter_description': '判定口径与易错点'})
    assert '判定口径与易错点' in skill


@pytest.mark.parametrize('snapshot', [None, [], 'text', {'rules': 'bad', 'steps': 3, 'checks': 'x'}])
def test_fallback_never_raises_on_garbage(snapshot):
    for kind in ('monitor', 'workflow', 'script', 'skill', 'unknown'):
        assert gen.deterministic_description(kind, snapshot)


def test_fallback_respects_length_limit():
    snapshot = {'name': 'x', 'steps': [{'step_id': f's{index}', 'name': '步' * 60, 'mode': 'script',
                                        'description': '说明' * 80} for index in range(200)]}
    assert len(gen.deterministic_description('workflow', snapshot)) <= DESCRIPTION_MAX_SIZE


def test_prompt_redacts_and_bounds_snapshot():
    prompt = gen.build_description_prompt('monitor', {**_monitor_snapshot(), 'prompt': _SECRET + ' ' + '巡检步骤 ' * 3000})
    assert _SECRET not in prompt
    assert '（已截断）' in prompt
    assert '不要写出任何密钥' in prompt


def test_no_agent_uses_fallback():
    text, method = gen.generate_description(None, 'monitor', _monitor_snapshot())
    assert method == 'fallback' and '邮箱广告清理' in text


def test_model_text_is_used_redacted_and_bounded(monkeypatch):
    seen = {}

    def fake(request):
        seen['purpose'] = request.purpose
        seen['prompt'] = request.prompt
        return SimpleNamespace(text='```\n' + '用途：清理广告。' + _SECRET + '\n' + '步' * 5000 + '\n```',
                               truncated=False, tool_use_blocks=None, runtime_status='ok')

    monkeypatch.setattr(auxiliary_model_call, 'generate_auxiliary_model_response', fake)
    text, method = gen.generate_description(object(), 'monitor', _monitor_snapshot(), purpose='backfill')
    assert method == 'model'
    assert seen['purpose'] == 'asset_description'
    assert _SECRET not in seen['prompt'] and _SECRET not in text
    assert text.startswith('用途：清理广告。') and len(text) <= DESCRIPTION_MAX_SIZE
    assert '```' not in text


@pytest.mark.parametrize('response', [
    SimpleNamespace(text='好的', truncated=True, tool_use_blocks=None, runtime_status='ok'),
    SimpleNamespace(text='好的', truncated=False, tool_use_blocks=[{'name': 'x'}], runtime_status='ok'),
    SimpleNamespace(text='好的', truncated=False, tool_use_blocks=None, runtime_status='error'),
    SimpleNamespace(text='   ', truncated=False, tool_use_blocks=None, runtime_status='ok'),
    SimpleNamespace(text=None),
])
def test_unusable_model_reply_falls_back(monkeypatch, response):
    monkeypatch.setattr(auxiliary_model_call, 'generate_auxiliary_model_response', lambda request: response)
    text, method = gen.generate_description(object(), 'script', {'name': 'judge', 'summary': '写回判定'})
    assert method == 'fallback' and '写回判定' in text


def test_model_failure_falls_back_but_cancellation_propagates(monkeypatch):
    def boom(request):
        raise RuntimeError('provider down')

    monkeypatch.setattr(auxiliary_model_call, 'generate_auxiliary_model_response', boom)
    assert gen.generate_description(object(), 'skill', {'name': 's'})[1] == 'fallback'

    def interrupted(request):
        raise InterruptedError('stop')

    monkeypatch.setattr(auxiliary_model_call, 'generate_auxiliary_model_response', interrupted)
    with pytest.raises(InterruptedError):
        gen.generate_description(object(), 'skill', {'name': 's'})
