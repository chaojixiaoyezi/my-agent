"""通知开关在两个 owner 的普通和复合监控里均可持久更新，裁决与状态独立保留。"""
import json

import pytest

from agent_py_agent.agent.conversation.control_commands import _monitor_status_text
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.monitor_attention import (
    apply_attention,
    monitor_attention_facts,
    queue_shared_decision,
    queue_wake_read_decision,
)
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.scheduler.watchdog import ESCALATION_COUNT, STALL_CODE
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('compound', [False, True])
def test_create_and_partial_update_notice_settings(tmp_path, owner, compound):
    agent, repo, original = _case(tmp_path, owner)
    tool = ScheduleTool(agent)
    params = {'action': 'create', 'name': '独立监控', 'description': '检查合成数据',
              'new_monitor_basis': '另建一个监控', '__tool_call_id': 'second',
              'notice_policy': {'notify_on_failure': False, 'notify_on_recovery': False}}
    if compound:
        params['rules'] = [{'id': 'watch', 'name': '巡检', 'use_llm': True, 'prompt': '检查', 'schedule': original['schedule']}]
    else:
        params.update(prompt='检查', schedule_kind='every', every_seconds=600)
    created = tool.execute(params)
    assert created.ok, created.output
    job = json.loads(created.output)['job']
    assert job['notice_policy'] == params['notice_policy']
    write = {'action': 'update', 'job_id': job['job_id'], 'expected_version': job['version']}
    for invalid in (None, {'notify_on_failure': 0}, {'notify_on_uncertain': False}):
        denied = tool.execute({**write, 'notice_policy': invalid})
        assert not denied.ok and denied.effect_outcome == 'not_started'
        assert repo.get_job(job['job_id'])['version'] == job['version']
    updated = tool.execute({**write, 'notice_policy': {'notify_on_recovery': True}})
    assert updated.ok, updated.output
    restarted = SimpleAgent(agent.config, agent.root)
    saved = restarted.scheduler_repository.get_job(job['job_id'])
    assert saved['notice_policy']['notify_on_failure'] is False
    assert saved['notice_policy']['notify_on_recovery'] is True


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('event', ['stall_escalation', 'shared', 'wake_read_unavailable', 'uncertain', 'stall_uncertain'])
def test_quiet_monitor_keeps_owner_decision_and_status(tmp_path, owner, event):
    _, _, job = _case(tmp_path, owner)
    job['notice_policy'] = {'notify_on_failure': False, 'notify_on_recovery': False}
    failed = {'run_id': 'srun_failed', 'status': 'failed', 'error_code': STALL_CODE}
    quiet = apply_attention(job, failed, now=100)
    assert quiet['attention']['notices'] == []
    assert not apply_attention(quiet, {'run_id': 'srun_done', 'status': 'done'}, now=110)['attention']['notices']
    if event == 'shared':
        quiet = queue_shared_decision(quiet, 120)
    elif event == 'wake_read_unavailable':
        quiet = queue_wake_read_decision(quiet, failed, 120)
    elif event == 'stall_escalation':
        for n in range(ESCALATION_COUNT):
            quiet = apply_attention(quiet, {**failed, 'run_id': f'srun_{n}', 'cancel_initiated_by': 'system',
                                           'cancel_reason': STALL_CODE}, now=120+n)
    else:
        run = {'run_id': 'srun_unknown', 'status': 'unknown', 'error_code': 'SCHEDULER_RUN_OUTCOME_UNKNOWN'}
        if event == 'stall_uncertain':
            run.update(cancel_initiated_by='system', cancel_reason=STALL_CODE)
        quiet = apply_attention(quiet, run, now=120)
    assert [n['event'] for n in quiet['attention']['notices']] == ['stall_escalation' if event == 'shared' else event]
    assert '监控需处理' in _monitor_status_text({'total': 1, 'active': 1, 'paused': 0, 'running_rules': 0,
            'queued_rules': 0, 'waiting_rules': 0, 'attention': monitor_attention_facts([quiet])})


@pytest.mark.parametrize('owner', OWNERS)
def test_stored_job_without_notice_settings_retains_defaults(tmp_path, owner):
    agent, repo, original = _case(tmp_path, owner)
    raw = json.loads(repo.store_path.read_text())['jobs'][original['job_id']]
    assert 'notice_policy' not in raw
    repo = SimpleAgent(agent.config, agent.root).scheduler_repository
    job = repo.get_job(original['job_id'])
    failed = apply_attention(job, {'status': 'failed', 'run_id': 'srun_failed'}, now=100)
    done = apply_attention(failed, {'status': 'done', 'run_id': 'srun_done'}, now=120)
    assert [n['event'] for n in done['attention']['notices']] == ['first_failure', 'recovered']
