"""通知别人和加急的共用现场：两个飞书机器人（本机替身）、真实 Agent、真实会话和工具执行；不访问飞书。"""
from __future__ import annotations

import itertools
import json
import logging

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call

APPS = {'cli_agent': 'agent-secret', 'cli_notify': 'notify-secret'}
ADMIN = OwnerIdentity.local_main()
WANG = OwnerIdentity.provider_user('feishu', 'ou_wang')
GROUP = OwnerIdentity.provider_group('feishu', 'oc_duty')
_NUMBERS = itertools.count(1)


def person(name, mobile, *, agent_user=True):
    """公司里的一个人；agent_user 表示他也在 agent 机器人的可用范围里。"""
    return {'union_id': f'on_{name}', 'mobile': mobile, 'email': f'{name}@company.com',
            'open_ids': {'cli_notify': f'ou_n_{name}', **({'cli_agent': f'ou_{name}'} if agent_user else {})}}


def company(service):
    service.people = [person('wang', '13800000001'), person('zhang', '13800001234'), person('li', '13900005678', agent_user=False),
                      person('zhao', '13700001234')]
    return service


# 日志里绝不能出现的内容：手机号、邮箱、两个应用的 open_id 和 union_id。
def private_values(service):
    return [value for row in service.people for value in (row['union_id'], row['mobile'], row['email'], *row['open_ids'].values())]


# 测试正文里写过的日志；收尾时 caplog.text 已经清空，要按阶段取。两条旧日志不算：发送成功只留编号末 6 位，而替身的编号
# 比 6 位还短；建库日志带着用户自己的目录名。
def logged(caplog):
    lines = map(logging.Formatter().format, caplog.get_records('call'))
    return '\n'.join(line for line in lines if not line.startswith(('NATIVE_CHANNEL_SEND_OK ', 'SQLITE_SCHEMA_REINSTALLED ')))


def make_agent(root, who=ADMIN, allowed=('admin',), **config):
    values = {'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'agent-secret', 'feishu_notify_app_id': 'cli_notify',
              'feishu_notify_app_secret': 'notify-secret', 'feishu_notify_allowed_users': list(allowed), **config}
    return SimpleAgent(AgentConfig(
        model_backend='echo', prompt_files=[], enable_plugins=False, my_agent_home=str(root / 'home'),
        my_agent_owner_provider=who.provider, my_agent_owner_kind=who.owner_kind, my_agent_owner_id=who.owner_id, **values,
    ), root / 'workspace')


def start_turn(agent, asker='', *, chat='oc_duty', said='', message_id='om_in_1', request=''):
    """开始一次请求：asker 是在飞书里提出请求的人，留空就是本机终端。"""
    request = request or f'req-{next(_NUMBERS)}'
    channel, user = ('feishu', asker) if asker else ('tui', 'tui')
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir), 'canonical_user_id': user,
        'channel': channel, 'channel_user_id': user, 'channel_conversation_id': chat if asker else 'tui-1'})
    if said:
        store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'content': said, 'channel': channel,
                               'channel_message_id': message_id,
                               'metadata': {'conversation_request_id': request, 'gateway_request_id': request}})
    actor = HostChannelActor(agent.home_paths.owner_id, thread.thread_id, request, 'feishu', chat, asker) if asker else None
    store.tasks.bind({'task_id': request, 'thread_id': thread.thread_id, 'status': 'active'}, host_channel_actor=actor)
    agent._current_run_params = RunParams(request_id=request, run_id=request, task_id=request, host_channel_actor=actor,
                                          task_attributes={'conversation_thread_id': thread.thread_id})
    return request


def call(agent, tool, arguments, *, call_id='', **options):
    """像模型一样调用一次工具，走真实的校验、审批、去重账本和执行。"""
    run = agent._current_run_params
    return execute_registry_test_call(
        agent.tools, tool, arguments, register_with=agent, run_id=run.run_id, call_id=call_id or f'call-{next(_NUMBERS)}',
        trusted_run_context={'run_scope': {'request_id': run.request_id, 'run_id': run.run_id, 'task_id': run.task_id,
                                           'owner_type': 'user', 'owner_id': agent.home_paths.owner_id}}, **options)


def answer(result):
    return json.loads(result.output)


def rows(result):
    return [tuple(row.get(key) for key in ('person', 'status')) for row in answer(result)['people']]


def sent(service):
    """真正发出去的消息：(应用, 收件人)。"""
    return [(item.app, item.body['receive_id']) for item in service.of('send')]


# 一条飞书消息的原文接口答复，带 @ 的对应关系。
def message_with_mentions(message_id, mentions, *, chat='oc_duty'):
    return 200, {'code': 0, 'data': {'items': [{
        'message_id': message_id, 'chat_id': chat, 'sender': {'id': 'ou_wang', 'id_type': 'open_id', 'sender_type': 'user'},
        'mentions': [{'key': key, 'id': open_id, 'id_type': 'open_id', 'name': name} for key, open_id, name in mentions]}]}}
