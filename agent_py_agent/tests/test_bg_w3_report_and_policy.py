# LLM: BG-3 回归只用隔离 home 与真实 SessionTask/Wake/Guidance 原语；不调用模型，不新建队列或配置键。
# 模块用途: 验证旧业务派活终态唤醒发起会话且只唤醒一次；普通派活与已归档发起会话保持原合同。
from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest

from agent_py_agent.agent.conversation.session_task_report import (
    report_task_result,
    result_report_key,
)
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture
def agent(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    host = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(home), memory_path='memory.jsonl',
        execution_mode='local_unmanaged'), tmp_path / 'workspace')
    monkeypatch.setattr(host, 'run', lambda *a, **k: pytest.fail('回报与目录计算不能调用模型'))
    return host


def _assigned_task(agent):
    """按升级前旧派活记录的形状构造：业务上下文 + 旧命名后台代理目标线程。"""
    chat = agent.conversation_store.threads.get_or_create({
        'canonical_user_id': 'local-agent', 'channel': 'tui', 'channel_conversation_id': 'sess-bg-w3',
        'channel_user_id': 'local-agent', 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir)})
    task_id = 'stask-legacy-' + uuid4().hex[:12]
    task = SessionTask(task_id, chat.thread_id, 'thread-bg-' + 'd' * 32, '整理日报', status='accepted',
                       metadata={'business_context': {'task_id': task_id, 'space_id': 'old-space'}})
    return chat, task


def _sender_wakes(agent, sender):
    return [wake for wake in agent.conversation_store.wakes.pending(limit=0) if wake.thread_id == sender]


# LLM: 业务派活终态必须主动唤醒原发起会话，让 TUI/IM 立刻看到结果；同键重复收口只留一个唤醒。
# 函数用途: 覆盖业务任务唤醒形状、去重和 guidance 同时写入。
def test_business_task_result_wakes_sender_once(agent):
    chat, task = _assigned_task(agent)
    done = replace(task, status='done', summary='日报已整理')
    assert report_task_result(agent, done) is True
    assert report_task_result(agent, done) is True
    wakes = _sender_wakes(agent, chat.thread_id)
    assert [(wake.reason, wake.dedupe_key) for wake in wakes] == [('session_message', result_report_key(done))]
    assert wakes[0].metadata['origin_thread_id'] == task.target_thread_id
    pending, errors = agent.conversation_store.guidance.pending_report('thread', chat.thread_id, limit=0)
    assert not errors and [row.delivery for row in pending] == ['next_turn']


# LLM: 普通会话派活（无业务上下文）保持原 next_turn 合同；发起会话已归档时业务回报照写但不唤醒。
# 函数用途: 覆盖非业务任务不唤醒、归档发送方不唤醒且返回成功。
def test_plain_session_task_and_archived_sender_keep_original_contract(agent):
    chat, task = _assigned_task(agent)
    plain = replace(task, task_id='stask-plain-' + uuid4().hex[:12], status='done', metadata={})
    assert report_task_result(agent, plain) is True
    assert _sender_wakes(agent, chat.thread_id) == []
    agent.conversation_store.threads.write(replace(agent.conversation_store.threads.require(chat.thread_id),
                                                   status='archived'))
    assert report_task_result(agent, replace(task, status='failed', summary='')) is True
    assert _sender_wakes(agent, chat.thread_id) == []
