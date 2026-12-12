"""监控决定只经宿主身份和结构化工具参数落账。"""
import json
from dataclasses import replace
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
from agent_py_agent.tests.test_scheduler_host_actor import create, group_case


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


def test_model_settles_only_the_selected_round_on_user_decision(personal):
    from agent_py_agent.agent.tooling.input_schema import validate_tool_input
    from agent_py_agent.agent.tooling.models import tool_effect_for_runtime_policy

    agent, identity, channel = personal
    _entry(agent, identity, channel)
    tool, repo = ScheduleTool(agent), agent.scheduler_repository
    key = create(tool)['job_id']
    first, second, third = (_unknown(repo, key) for _ in range(3))
    args = {'action': 'settle', 'job_id': key, 'decision': 'done'}
    result = tool.execute(args)
    assert result.error_code == 'SCHEDULER_ARGUMENTS_INVALID', result.output
    assert first in result.output and third in result.output
    assert validate_tool_input(args, tool.model_spec.input_schema).ok
    notice, = repo.get_job(key)['attention']['notices']
    assert key in notice['text'] and '重做一次' in notice['text'] and '/schedule' not in notice['text']
    assert 'settle' in tool.model_spec.description and 'settle' in notice['text']
    detail = json.loads(tool.execute({'action': 'get', 'job_id': key}).output)['job']
    assert [(r['occurrence_number'], r['run_id']) for r in detail['unsettled']] == list(enumerate((first, second, third), 1))
    subagent = SimpleNamespace(runtime_snapshot=SimpleNamespace(owner_type='subagent'))
    assert tool.execute_scoped({**args, 'run_id': first}, subagent).error_code == 'SCHEDULER_NOT_AUTHORIZED'
    for invalid in ({'decision': '已发生'}, {'occurrence_number': True}, {'occurrence_number': 0}):
        assert tool.execute({**args, **invalid}).error_code == 'TOOL_INVALID_ARGUMENTS'
    agent._current_run_params.source = 'scheduler'
    assert tool.execute({**args, 'decision': 'redo', 'occurrence_number': 1}).error_code == 'SCHEDULER_NOT_AUTHORIZED'
    agent._current_run_params.source = 'gateway'
    assert tool.execute({**args, 'occurrence_number': 2}).ok
    assert tool.execute({**args, 'decision': 'not_done', 'occurrence_number': 1}).ok
    assert not repo.active_runs_by_job()[0]
    assert tool.execute({**args, 'decision': 'redo', 'run_id': first}).error_code == 'SCHEDULE_NO_UNSETTLED_OCCURRENCE'
    redo = {**args, 'decision': 'redo', 'run_id': third}
    assert validate_tool_input(redo, tool.model_spec.input_schema).ok
    assert tool_effect_for_runtime_policy(tool.runtime_policy, args) == 'mutating'
    assert tool_effect_for_runtime_policy(tool.runtime_policy, redo) == 'dangerous'
    result = tool.execute(redo)
    assert result.ok, result.output
    new_id = json.loads(result.output)['redo']['scheduler_run_id']
    assert repo.get_active_run(new_id)['trigger'] == 'manual'
    assert tool.execute(redo).error_code == 'SCHEDULE_NO_UNSETTLED_OCCURRENCE'
    rounds = repo.get_job(key)['attention']['uncertain']
    assert [(row['scheduler_run_id'], row['decision']) for row in rounds] == [
        (first, 'confirm_not_done'), (second, 'confirm_done'), (third, 'redo')]
    assert rounds[-1]['redo_run_id'] == new_id


def test_settle_refuses_other_owner_and_group_peer(tmp_path):
    agent, _, actor, tool = group_case(tmp_path)
    key = create(tool)['job_id']
    repo = agent.scheduler_repository
    _unknown(repo, key)
    before = repo.get_job(key)
    for other in (replace(actor, owner_id='providers/feishu/groups/oc_elsewhere'), replace(actor, actor_id='ou_b')):
        agent._current_run_params.host_channel_actor = other
        result = tool.execute({'action': 'settle', 'job_id': key, 'decision': 'redo'})
        assert result.error_code == 'CHANNEL_ACTOR_SCOPE_MISMATCH'
        assert result.effect_outcome == 'not_started'
    assert repo.get_job(key) == before and not repo.active_runs_by_job()[0]
    agent._current_run_params.host_channel_actor = actor
    adapter = agent.delivery_service.registry.adapter_for('feishu')
    snapshot = adapter.group_authority_snapshot(actor.conversation_id)
    adapter.group_authority_snapshot = lambda _: {**snapshot, 'member_ids': ['ou_fixture_owner', 'ou_b']}
    result = tool.execute({'action': 'settle', 'job_id': key, 'decision': 'redo'})
    assert result.error_code == 'GROUP_AUTHORIZATION_MEMBER_REQUIRED'
    assert repo.get_job(key) == before and not repo.active_runs_by_job()[0]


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
