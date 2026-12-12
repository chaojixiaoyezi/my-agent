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
