"""已经完成的一轮丢失通知目标时，只发原因，不换收件人重投结果。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.scheduler.delivery_policy import available_delivery_targets
from agent_py_agent.agent.user_space.admin_channel_identity import remove_admin_channel_identity
from agent_py_agent.tests.test_schedule_attention_targets import _destinations
from agent_py_agent.tests.test_scheduler_execution import delivery_retry_at
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


@pytest.mark.parametrize('owner', OWNERS)
def test_lost_frozen_result_settles_with_plain_owner_notice(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    source, target, spec = _destinations(agent, job)
    store, home = agent.conversation_store, agent.home_paths
    if owner == 'feishu-user':
        target = store.threads.get_or_create({'channel': 'feishu', 'channel_conversation_id': 'oc_notification',
            'channel_user_id': 'ou_st_user', 'canonical_user_id': 'ou_st_user', 'owner_id': home.owner_id,
            'owner_home': str(home.owner_home_dir)})
        spec['binding_id'] = next(row['binding_id'] for row in available_delivery_targets(agent)
                                  if row['thread_id'] == target.thread_id)
    job = repo.update_job(job['job_id'], patch={'delivery': {'mode': 'bound', 'targets': [spec]}},
                          expected_version=job['version'])
    channels = _RetryDelivery()
    agent.config.enable_tools = False
    agent.backend = _Backend()
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': agent.scheduler_service})
    now = job['next_run_at']+1
    scheduler.tick(now=now)
    signal, = [row for row in store.wakes.pending() if row.metadata.get('owner_delivery')]
    assert len(agent.backend.prompts) == len(channels.attempts) == 1
    assert repo.pending_delivery_terminal(signal.root_task_id)
    if owner == 'feishu-user':
        store.storage.thread_path(target.thread_id).unlink()
    else:
        assert remove_admin_channel_identity(home.root, 'feishu', 'ou_admin')
    channels.status = 'sent'
    retry = delivery_retry_at(SimpleNamespace(store=store, scheduler=scheduler), signal)
    scheduler.tick(now=retry)
    assert store.wakes.pending_one(signal.wake_signal_id) is None
    history, errors = repo.history()
    assert not errors and history[0]['status'] == 'done' and history[0]['delivery_status'] == 'failed'
    assert '绑定' in history[0]['delivery_reason']
    receipts = repo.delivery_receipts(signal.root_task_id)
    assert receipts[spec['binding_id']]['state'] == 'superseded'
    assert 'business_result' not in receipts[spec['binding_id']]
    scheduler.tick(now=retry+31)
    assert len(agent.backend.prompts) == 1
    if owner == 'tui-local-main':
        messages = [row.content for row in store.messages.recent(source.thread_id)
                    if row.metadata.get('monitor_attention_notice')]
        assert all(context.channel != 'feishu' for context, _, _ in channels.attempts[1:])
    else:
        messages = [envelope.content for context, envelope, _ in channels.attempts[1:]
                    if context.target == 'ou_st_user']
    reason, = messages
    assert '绑定' in reason and '回复' in reason and '/status' not in reason
    assert '已按计划完成' not in reason
