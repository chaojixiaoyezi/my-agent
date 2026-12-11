"""模型能从工具说明选择设置，并从两个入口的回执向本人复述生效值。"""
import json

import pytest

from agent_py_agent.agent.scheduler.tool import ScheduleTool, build_schedule_tool_model_spec
from agent_py_agent.tests.test_schedule_attention_targets import _destinations
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


def test_schedule_guidance_maps_owner_phrases_and_requires_readback():
    spec = build_schedule_tool_model_spec()
    for phrase, setting in (
        ('失败了飞书通知', 'delivery.targets'), ('失败了自己重跑', 'policy.on_failure.retry_once=true'),
        ('不用通知', 'notice_policy.notify_on_failure=false'), ('连续失败 N 次就停', 'policy.failure_pause_after=N'),
    ):
        assert phrase in spec.description and setting in spec.description
    assert 'delivery_targets' in spec.description and 'settings_summary' in spec.description
    assert len(spec.hints.deferred_summary) <= 60


@pytest.mark.parametrize('owner', OWNERS)
def test_create_update_read_back_persisted_settings_and_authenticated_destination(tmp_path, owner):
    agent, _, job = _case(tmp_path, owner)
    source, _, spec = _destinations(agent, job)
    tool = ScheduleTool(agent)
    if agent.home_paths.owner_kind == 'user':
        rows = json.loads(tool.execute({'action': 'delivery_targets'}).output)['delivery_targets']
        spec = {'target_kind': 'channel_binding',
                'binding_id': next(row['binding_id'] for row in rows if row['thread_id'] == source.thread_id)}
    def change(params):
        result = tool.execute(params)
        assert result.ok, result.output
        receipt = json.loads(result.output)
        line = receipt['settings_summary']
        assert line == result.result_envelope['settings_summary'] and len(line.splitlines()) == 1
        return receipt['job'], line
    created, line = change({'action': 'create', 'name': '回执测试', 'description': '检查合成数据',
        'new_monitor_basis': '另建一个监控', '__tool_call_id': 'readback', 'prompt': '检查',
        'schedule_kind': 'every', 'every_seconds': 600,
        'policy': {'on_failure': {'retry_once': True}, 'failure_pause_after': 3},
        'delivery': {'mode': 'bound', 'targets': [spec]}, 'notice_policy': {'notify_on_failure': False}})
    for clause in ('自动重跑 1 次', '连续失败 3 次后暂停', '不发失败提醒', '恢复时提醒', '结果未知时仍会问你', '飞书私聊'):
        assert clause in line
    updated, changed = change({'action': 'update', 'job_id': created['job_id'], 'expected_version': created['version'],
                              'notice_policy': {'notify_on_recovery': False}, 'delivery': {'mode': 'local'}})
    for clause in ('自动重跑 1 次', '连续失败 3 次后暂停', '不发失败提醒', '不发恢复提醒', '普通结果仅留档', '结果未知时仍会问你'):
        assert clause in changed
    _, described = change({'action': 'update', 'job_id': updated['job_id'], 'expected_version': updated['version'],
                           'description': '同一检查的新描述'})
    assert described == changed


@pytest.mark.parametrize('owner', OWNERS)
def test_compound_readback_distinguishes_rule_settings(tmp_path, owner):
    agent, _, original = _case(tmp_path, owner)
    rule = {'use_llm': True, 'prompt': '检查', 'schedule': original['schedule']}
    outcome = ScheduleTool(agent).execute({'action': 'create', 'name': '复合巡检', 'description': '检查两组数据',
        'new_monitor_basis': '另建一个监控', '__tool_call_id': 'compound-readback',
        'rules': [{**rule, 'id': 'fast', 'name': '快', 'policy': {'on_failure': {'retry_once': True}}},
                  {**rule, 'id': 'slow', 'name': '慢', 'policy': {'failure_pause_after': 4}}]})
    assert outcome.ok, outcome.output
    line = json.loads(outcome.output)['settings_summary']
    assert 'fast' in line and '自动重跑 1 次' in line and 'slow' in line and '连续失败 4 次后暂停' in line
    assert len(line.splitlines()) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_readback_respects_stored_host_notice_policy(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    with repo._mutation_scope() as (store, admission):
        stored = store['jobs'][job['job_id']]
        stored['notice_policy'] = {'notify_on_uncertain': False, 'same_cause_pause_after': 4}
        repo._write_store_unlocked(store, admission)
    outcome = ScheduleTool(agent).execute({'action': 'update', 'job_id': job['job_id'],
        'expected_version': job['version'], 'description': '保留原有监控策略'})
    assert outcome.ok, outcome.output
    line = json.loads(outcome.output)['settings_summary']
    assert '同一原因连续失败 4 次后暂停' in line
    assert '结果未知时记入监控状态' in line and '结果未知时仍会问你' not in line
