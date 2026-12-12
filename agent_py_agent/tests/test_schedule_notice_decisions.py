"""监控决定只经宿主身份和结构化工具参数落账。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_scheduler_host_actor import create


@pytest.fixture(params=['tui', 'feishu'])
def personal(tmp_path, request):
    identity = (OwnerIdentity.local_main() if request.param == 'tui'
                else OwnerIdentity.provider_user('feishu', 'ou_owner'))
    agent = SimpleAgent(AgentConfig(
        model_backend='echo', enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
        my_agent_owner_provider=identity.provider, my_agent_owner_kind=identity.owner_kind,
        my_agent_owner_id=identity.owner_id), tmp_path)
    if identity.owner_kind == 'main':
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', 'ou_owner')
    return agent, identity, request.param


def _entry(agent, identity, channel):
    local = channel != 'feishu'
    user, chat = ('local-agent', 'local-session') if local else ('ou_owner', 'oc_private')
    thread = agent.conversation_store.threads.get_or_create({
        'channel': channel, 'channel_conversation_id': chat, 'channel_user_id': user,
        'canonical_user_id': user, 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir)})
    actor = actor_from_scope(agent, SimpleNamespace(channel=channel, channel_user_id=user,
        channel_conversation_id=chat), thread.thread_id, 'request-' + channel)
    agent._current_run_params = RunParams(
        request_id='request-' + channel, source='gateway', host_channel_actor=actor,
        host_foreground_interactive=identity.owner_kind == 'main',
        task_attributes={'conversation_thread_id': thread.thread_id})
    return GatewayControlScope(user, channel, chat, resolved_owner=identity,
                               metadata={} if local else {'channel_chat_type': 'p2p'})


def _unknown(repo, job_id):
    run = repo.reserve_manual_run(job_id)
    at = run['dispatch_after'] + 1
    key = run['run_id']
    claim = repo.claim_run(key, lease_seconds=60, now=at)
    repo.mark_run_running(key, claim['claim_id'], now=at)
    repo.finish_run(key, claim['claim_id'], SchedulerRunFinish(
        status='unknown', error_code='SCHEDULER_RUN_OUTCOME_UNKNOWN', reexecutable=False, now=at + 1))
    return key


def test_owner_controls_across_chat_and_private_entry(personal):
    agent, identity, channel = personal
    tool, repo = ScheduleTool(agent), agent.scheduler_repository
    _entry(agent, identity, 'feishu' if channel == 'tui' else 'chat')
    job = create(tool)
    key = job['job_id']
    assert job['creator'] == ({'channel': 'feishu', 'actor_id': 'ou_owner'} if channel == 'tui' else {'local': True})
    _unknown(repo, key)
    scope = _entry(agent, identity, 'chat' if channel == 'tui' else channel)
    for command in (f'pause {key}', f'resume {key}', f'settle {key} done'):
        result = execute_schedule_control(agent, parse_conversation_control('/schedule ' + command), scope)
        assert result.ok, (command, result.error_code)
    for action in ('pause', 'resume'):
        result = tool.execute({'action': action, 'job_id': key})
        assert result.ok, result.error_code
    current = repo.get_job(key)
    assert current['creator'] == job['creator'] and current['status'] == 'active'
    assert current['attention']['uncertain'][0]['decision'] == 'confirm_done'


def test_cross_actor_pause_notifies_creator_once(personal):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler.dispatch import _AttentionWake
    from agent_py_agent.agent.scheduler.monitor_attention import pending_attention_notices
    from agent_py_agent.agent.scheduler.watchdog import due_entries

    agent, identity, channel = personal
    tool, repo = ScheduleTool(agent), agent.scheduler_repository
    _entry(agent, identity, 'feishu' if channel == 'tui' else 'chat')
    key = create(tool)['job_id']
    source = repo.get_job(key)['source_thread_id']
    scope = _entry(agent, identity, channel)
    if channel == 'tui':
        result = execute_schedule_control(agent, parse_conversation_control('/schedule pause ' + key), scope)
    else:
        result = tool.execute({'action': 'pause', 'job_id': key})
    assert result.ok, result.error_code
    assert tool.execute({'action': 'pause', 'job_id': key}).ok
    job = repo.get_job(key)
    assert job.get('paused_by') == ({'local': True} if channel == 'tui'
                                    else {'channel': 'feishu', 'actor_id': 'ou_owner'})
    notice, = pending_attention_notices(job)
    assert '恢复监控' in notice['text'] and '保持暂停' in notice['text'] and '/schedule' not in notice['text']
    assert (job['paused_at'], 'change_notice', key) in due_entries(repo._store_snapshot(), None)
    sent = []

    def deliver(context, envelope):
        sent.append((context.channel, context.target, envelope.content))
        return SimpleNamespace(delivery_status='sent' if context.channel == 'feishu' else 'not_applicable')

    agent.delivery_service = SimpleNamespace(deliver=deliver)
    _AttentionWake(key).publish(agent.scheduler_service)
    wake, = [w for w in agent.conversation_store.wakes.pending() if w.root_task_id == key]
    assert wake.thread_id == source
    assert flush_attention(agent, key, expected_thread_id="other") and not sent
    assert flush_attention(agent, key, expected_thread_id=wake.thread_id) and flush_attention(agent, key)
    assert not pending_attention_notices(repo.get_job(key))
    if channel == 'tui':
        assert sent == [('feishu', 'ou_owner', notice['text'])]
    else:
        messages = agent.conversation_store.messages.recent(source, limit=10)
        assert [m.content for m in messages] == [notice['text']]
        assert len(sent) == 1 and sent[0][0] != 'feishu'
    assert tool.execute({'action': 'resume', 'job_id': key}).ok
    assert not repo.get_job(key).get('paused_by')


def test_departed_creator_gets_one_private_pause_notice(tmp_path, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler import creator_access
    from agent_py_agent.tests.test_schedule_control import _agent, _job

    monkeypatch.setattr('agent_py_agent.agent.agent_core.audit_dispatch._logger_for', lambda _: None)
    agent = _agent(tmp_path, group='oc_group')
    key = _job(agent, 'ou_a', '群内巡检')['job_id']
    tool = ScheduleTool(agent)
    agent._current_run_params.host_channel_actor = replace(agent._current_run_params.host_channel_actor, actor_id='ou_b')
    monkeypatch.setattr(creator_access, 'current_group_members', lambda *_: {'ou_a', 'ou_b'})
    args = {'action': 'pause', 'job_id': key}
    assert tool.execute(args).error_code == 'SCHEDULER_CREATOR_STILL_MEMBER'
    monkeypatch.setattr(creator_access, 'current_group_members', lambda *_: {'ou_b'})
    assert tool.execute(args).ok
    job = agent.scheduler_repository.get_job(key)
    assert job['creator']['actor_id'] == 'ou_a'
    sent = []

    def deliver(context, envelope):
        sent.append((context.target, envelope.content))
        return SimpleNamespace(delivery_status='sent')

    agent.delivery_service = SimpleNamespace(deliver=deliver)
    assert flush_attention(agent, key) and flush_attention(agent, key)
    assert len(sent) == 1 and sent[0][0] == 'ou_a'
    assert '原群' in sent[0][1] and job['name'] not in sent[0][1] and 'ou_b' not in sent[0][1]
    assert job['paused_by']['actor_id'] == 'ou_b'
