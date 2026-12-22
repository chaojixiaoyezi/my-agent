"""对话里派出的子代理替主人发消息：父边走到主会话就是尽头，不算来源不明；链中间的记录丢了仍然不许发。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.runtime_context import set_current_subagent_context
from agent_py_agent.agent.scheduler.effect_scope import (
    SchedulerEffectRejected,
    scheduler_effect_scope,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.tests.test_channel_message_tool import _RecordingAdapter


@pytest.fixture
def chat(tmp_path):
    """一个飞书用户正在和 agent 说话。"""
    agent = SimpleAgent(AgentConfig(
        model_backend='echo', prompt_files=[], enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
        my_agent_owner_provider='feishu', my_agent_owner_kind='user', my_agent_owner_id='ou_wang'), tmp_path / 'workspace')
    owner, store = agent.home_paths, agent.conversation_store
    thread = store.threads.get_or_create({
        'owner_id': owner.owner_id, 'owner_home': str(owner.owner_home_dir), 'canonical_user_id': 'ou_wang', 'channel': 'feishu',
        'channel_user_id': 'ou_wang', 'channel_conversation_id': 'oc_direct'})
    actor = HostChannelActor(owner.owner_id, thread.thread_id, 'req-1', 'feishu', 'oc_direct', 'ou_wang')
    store.tasks.bind({'task_id': 'req-1', 'thread_id': thread.thread_id, 'status': 'active'}, host_channel_actor=actor)
    agent._current_run_params = RunParams(request_id='req-1', run_id='req-1', task_id='req-1', host_channel_actor=actor,
                                          task_attributes={'conversation_thread_id': thread.thread_id})
    return agent


def test_a_subagent_made_in_a_chat_can_send_its_owner_a_message(chat, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration import lifecycle

    monkeypatch.setattr(lifecycle, 'auto_start_tasks', lambda *_args: {'status': 'started by the test'})
    adapter = _RecordingAdapter()
    chat.channel_registry.register_adapter('feishu', adapter, capabilities=ChannelCapabilities(text=True, proactive=True))
    assert chat.tools.tools['create_subagents'].execute({'items': [{'goal': '查一下数据，把结果发给用户'}]}).ok
    child = chat.subagents.list_runs()[0]
    assert child.parent_id == child.root_id == 'req-1' and 'send_message' in child.allowed_tools
    set_current_subagent_context(chat, run_id=child.id)
    outcome = chat.tools.tools['send_message'].execute({'message': '查好了', '__run_scope': {'request_id': 'req-1'}})
    assert outcome.ok and adapter.messages == [('ou_wang', '查好了')], outcome.output


def test_only_the_end_of_the_parent_chain_may_have_no_subagent_record(chat):
    def create(goal, parent):
        return chat.subagents.create_run(goal=goal, root_id='req-1', parent_id=parent, owner=chat.home_paths.owner_id)

    child = create('一', 'req-1')
    for run in (child, create('二', child.id)):
        set_current_subagent_context(chat, run_id=run.id)
        with scheduler_effect_scope(chat, 'req-1', 'key', kind='delivery'):
            pass
    set_current_subagent_context(chat, run_id=create('三', 'run_gone').id)
    with pytest.raises(SchedulerEffectRejected, match='SCHEDULER_EFFECT_SOURCE_UNAVAILABLE'):
        with scheduler_effect_scope(chat, 'req-1', 'key', kind='delivery'):
            pytest.fail('父记录丢了，来源没有核验，不能发送')
