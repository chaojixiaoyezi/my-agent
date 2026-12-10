"""本人身份读取经真实 Gateway 新回合：channel_messages(selector="user") 的 search、list_chats、list。

新回合在首个模型采样前没有持久任务，本人 token 需要任务审批范围；工具在本人身份调用处把本轮晋升为任务。
晋升只留下一条随回合结束的任务记录和宿主运行归档，/status、im_task_status、任务列表与飞书回复都与普通回合一致。
owner 矩阵：飞书普通用户私聊、local/main 的 TUI 与管理员飞书私聊；假飞书沿用消息搜索的 5 倍规模租户。
"""
from __future__ import annotations

import http.client
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    _process_gateway_requests,
    gateway_paths,
    submit_gateway_ask,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests import test_feishu_user_message_search as search_world
from agent_py_agent.tests.support.ci_authenticated_gateway import (
    authenticated_headers,
    authenticated_middleware,
)
from agent_py_agent.tests.test_background_main_agent_runtime import _native_probe

feishu = search_world.feishu
RARE, BASE_SECONDS = search_world.RARE, search_world.BASE_SECONDS
# kind -> (渠道用户, 会话)；local/main 的 TUI 走本机渠道默认身份。
CONVERSATIONS = {'user_a': ('ou_user_a', 'oc_private_user_a'), 'p2p_main': ('ou_admin', 'oc_private_admin'),
                 'tui_main': ('', 'tui-personal-search')}


def _gateway(world):
    base = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(world.tmp_path / 'home'), prompt_files=[],
        enable_plugins=False, feishu_app_id='synthetic-app', feishu_app_secret='Synthetic-App-Secret'),
        world.tmp_path / 'gateway-host')
    base.config.feishu_session_lock_enabled = False
    return base


def _ask(kind, prompt):
    user, conversation = CONVERSATIONS[kind]
    if kind == 'tui_main':
        return GatewayAskParams(prompt=prompt, save=True, chat_session_id=conversation)
    return GatewayAskParams(prompt=prompt, save=True, chat_session_id=conversation, channel='feishu',
                            channel_user_id=user, canonical_user_id=user, channel_chat_type='p2p',
                            channel_chat_id=conversation)


# 函数用途: 跑一个真实 Gateway 回合（队列、owner 路由、工具发现与执行循环），返回模型看到的各工具结果。
def _turn(base, kind, calls, tool='channel_messages'):
    paths = gateway_paths(base)
    _request_id, request_path, response_path = submit_gateway_ask(paths, params=_ask(kind, f'{RARE} 是谁说的？'))
    owner = _resolve_request_agent(base, json.loads(request_path.read_text()))
    owner.config.feishu_session_lock_enabled = False
    owner.channel_registry.register_adapter('feishu', SimpleNamespace(
        app_id='synthetic-app', app_secret='Synthetic-App-Secret', send_control_card=lambda *args, **kwargs: {},
        _get_tenant_access_token=lambda: 'Synthetic-Tenant-Token'),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    script = [('find', 'tool_search', {'query': tool})]
    script += [(f'call-{index}', tool, arguments) for index, arguments in enumerate(calls)]
    seen = {}

    class Backend:
        name = 'personal-identity-turn-test'
        probe_tool_capability = _native_probe

        def generate(self, prompt, on_chunk=None, **kwargs):
            if script:
                call_id, name, arguments = script.pop(0)
                return ModelResponse(text='', backend=self.name,
                                     tool_use_blocks=[{'id': call_id, 'name': name, 'input': arguments}])
            seen['messages'] = json.dumps(kwargs.get('messages') or [], ensure_ascii=False, default=str)
            return ModelResponse(text='已查到。', backend=self.name)

    owner.backend = Backend()
    assert _process_gateway_requests(base, paths) == 1
    response = json.loads(response_path.read_text())
    assert response['ok'], (response.get('error_code'), response.get('error'))
    assert 'messages' in seen, ('回合在最终模型调用前结束', response.get('runtime_status'), response.get('turn_end_reason'))
    observed = json.loads(seen['messages'])
    results = {block['tool_use_id']: block['content'] for message in observed for block in message['content']
               if isinstance(block, dict) and str(block.get('tool_use_id', '')).startswith('call-')}
    return owner, response, [results[f'call-{index}'] for index in range(len(calls))]


def _succeeded(text):
    head = text.partition('\n')[0]
    assert 'tool=channel_messages' in head and 'status=succeeded' in head, text[:600]
    return text


# 函数用途: 经真实 /control 取 /status，返回原文与结构化任务状态。
def _status(base, kind):
    root = Path(base.home_paths.root)
    server = GatewayHTTPServer(0, gateway_paths(base), params=GatewayHTTPServerParams(
        agent=base, auth_middleware=authenticated_middleware(root)))
    server.start()
    try:
        user, conversation = CONVERSATIONS[kind]
        headers = {'Content-Type': 'application/json', 'X-User-Id': user or 'local-agent',
                   'X-Channel': 'chat' if kind == 'tui_main' else 'feishu', 'X-Conversation-Id': conversation,
                   **authenticated_headers(root)}
        connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=30)
        try:
            connection.request('POST', '/control', json.dumps({'command': '/status', 'conversation_id': conversation}),
                               headers)
            response = connection.getresponse()
            body = json.loads(response.read())
        finally:
            connection.close()
        assert response.status == 200 and body['ok'], body
        return body
    finally:
        server.stop()


def _visible(status):
    """用户能看到的部分：/status 原文（数字归一，用量随回合变化）与任务/后台/待输入状态。"""
    task = status['task_status']
    keys = ('state', 'task', 'queued_count', 'durable_work', 'im_task_status', 'subagent_total', 'background_roots')
    return re.sub(r'\d[\d,.]*', '#', status['message']), {key: task.get(key) for key in keys}


def _thread_links(owner, conversation):
    store = owner.conversation_store
    threads = [thread for thread in store.threads.list()
               if any(binding.channel_conversation_id == conversation for binding in thread.channel_bindings)]
    assert len(threads) == 1, [thread.thread_id for thread in threads]
    return store.tasks.list(threads[0].thread_id)


@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
@pytest.mark.parametrize('action', ['search', 'list_chats', 'list'])
def test_fresh_gateway_turn_reads_with_the_users_own_identity(feishu, kind, action):
    owner = search_world._owner(feishu, kind)
    tag = search_world.TAGS[owner.actor]
    arguments = {'search': {'action': 'search', 'selector': 'user', 'query': RARE},
                 'list_chats': {'action': 'list_chats', 'selector': 'user'},
                 'list': {'action': 'list', 'selector': 'user', 'chat_id': f'oc_{tag}_g02',
                          'start_time': BASE_SECONDS, 'end_time': BASE_SECONDS + 86400}}[action]
    feishu.requests.clear()
    _agent, _response, (text,) = _turn(_gateway(feishu), kind, [arguments])
    _succeeded(text)
    # 结果可能外置，模型只见预览；预览开头即含命中或会话，供应商请求全部以本人身份发出。
    expected = {'search': (RARE, '/search/v2/message'), 'list_chats': (f'oc_{tag}_', '/im/v1/chats'),
                'list': (f'oc_{tag}_g02', '/im/v1/messages')}[action]
    assert expected[0] in text
    assert feishu.business(expected[1]) and {row.actor for row in feishu.business()} == {owner.actor}
    assert owner.token not in text and 'Synthetic-App-Secret' not in text


# LLM: 用户会做几百次搜索；晋升的任务必须对用户不可见，只留下随回合结束的记录，不能在列表或状态里堆积。
# 函数用途: 同一会话连续多轮本人身份搜索后，用户可见的 /status 与后台状态和普通回合完全一致。
@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
def test_promoted_reads_leave_nothing_visible_and_close_with_each_turn(feishu, kind):
    search_world._owner(feishu, kind)
    base = _gateway(feishu)
    owner, plain, _ = _turn(base, kind, [])
    baseline = _visible(_status(base, kind))
    conversation = CONVERSATIONS[kind][1]
    assert _thread_links(owner, conversation) == []
    turns = 4
    for _ in range(turns):
        owner, response, (text, again) = _turn(base, kind, [
            {'action': 'status', 'selector': 'user'}, {'action': 'search', 'selector': 'user', 'query': RARE}])
        _succeeded(text), _succeeded(again)
        assert response['channel_delivery']['content'] == plain['channel_delivery']['content'] == '已查到。'
    assert _visible(_status(base, kind)) == baseline
    links = _thread_links(owner, conversation)
    # 每轮一条（一轮内多次调用只晋升一次），回合结束即完成，不留下活动任务。
    assert len(links) == turns and {link.status for link in links} == {'completed'}
    assert owner.local_store.task_registry.query_tasks(limit=100) == []



# LLM: status 不晋升任务；新回合尚无持久任务时 local/main（TUI、管理员飞书私聊）也要按本人身份读到原授权行，与飞书用户一致。
# 函数用途: 新 Gateway 回合里查询本人授权，三种本人 owner 都看到 ready，且查询不留下任务。
@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
def test_fresh_gateway_turn_auth_status_sees_the_ready_row(feishu, kind):
    search_world._owner(feishu, kind)
    owner, _response, (status,) = _turn(_gateway(feishu), kind, [{'action': 'status'}], tool='feishu_auth')
    head = status.partition('\n')[0]
    assert 'tool=feishu_auth' in head and 'status=succeeded' in head, status[:1200]
    # 完整状态较长会外置；模型可见预览以授权状态开头（_STATUS_FIRST）。
    assert '{"oauth_status": "ready"' in status, status[:1200]
    assert _thread_links(owner, CONVERSATIONS[kind][1]) == []


# LLM: revoke 与 status 同一身份路径，也不晋升任务；新回合撤销必须作用于本人原授权行，之后的查询看到 revoked。
# 函数用途: 新 Gateway 回合里撤销再查询，三种本人 owner 结果一致，回合正常结束且不留下任务。
@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
def test_fresh_gateway_turn_auth_revoke_clears_the_ready_row(feishu, kind):
    search_world._owner(feishu, kind)
    owner, response, (revoke, after) = _turn(
        _gateway(feishu), kind, [{'action': 'revoke'}, {'action': 'status'}], tool='feishu_auth')
    for text in (revoke, after):
        head = text.partition('\n')[0]
        assert 'tool=feishu_auth' in head and 'status=succeeded' in head, text[:1200]
    assert '"status": "revoked"' in revoke and '"identity": "current_user"' in revoke, revoke[:1200]
    assert '{"oauth_status": "revoked"' in after, after[:1200]
    assert response['channel_delivery']['content'] == '已查到。'
    assert _thread_links(owner, CONVERSATIONS[kind][1]) == []


_DAMAGE = {'invalid_json': lambda text: text[:len(text) // 2],
           'invalid_deadline': lambda text: json.dumps({**json.loads(text), 'ready_expires_at': 'soon'})}
# 模型可见内容不得让用户去服务器改文件或查配额；这些宿主排查线索只进日志。
_HOST_DETAILS = ('data/private_interactions', '磁盘配额')


def _damage_row(owner, damage):
    path = search_world.oauth.oauth_path_for_home(owner.agent.home_paths.owner_home_dir, owner.actor)
    path.write_text(_DAMAGE[damage](path.read_text()))
    return path


# LLM: 授权行读不出或期限损坏时既不是“未授权”也不是身份缺失：新回合三种本人 owner 都如实报 status_unavailable 与
#   OAUTH_RECORD_UNREADABLE，模型可见内容不含服务器路径或运维步骤。
# 函数用途: 经真实 Gateway 回合锁定状态查询不掩盖损坏记录。
@pytest.mark.parametrize('damage', ['invalid_json', 'invalid_deadline'])
@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
def test_fresh_gateway_turn_auth_status_reports_a_damaged_row_truthfully(feishu, kind, damage):
    _damage_row(search_world._owner(feishu, kind), damage)
    _agent, _response, (status,) = _turn(_gateway(feishu), kind, [{'action': 'status'}], tool='feishu_auth')
    head = status.partition('\n')[0]
    assert 'tool=feishu_auth' in head and 'status=succeeded' in head, status[:1200]
    assert '{"oauth_status": "status_unavailable"' in status, status[:1200]
    assert '"status_error": {"reason_code": "OAUTH_RECORD_UNREADABLE"' in status, status[:1200]
    assert 'current_personal_identity_required' not in status and '"not_authorized"' not in status, status[:1200]
    assert not any(detail in status for detail in _HOST_DETAILS), status[:1200]


# LLM: 授权行读不出时撤销不能谎称 revoked：如实报未执行、记录未改动（not_started），下一步是用户决定重新授权，回合正常结束。
# 函数用途: 经真实 Gateway 回合锁定撤销结果如实且不改写损坏记录。
@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
def test_fresh_gateway_turn_revoke_of_an_unreadable_row_is_truthful_and_changes_nothing(feishu, kind):
    path = _damage_row(search_world._owner(feishu, kind), 'invalid_json')
    before = path.read_bytes()
    _agent, _response, (revoke,) = _turn(_gateway(feishu), kind, [{'action': 'revoke'}], tool='feishu_auth')
    head = revoke.partition('\n')[0]
    assert 'status=failed' in head and 'effect_outcome=not_started' in head, revoke[:1500]
    assert 'OAUTH_RECORD_UNREADABLE' in revoke and '未执行撤销' in revoke, revoke[:1500]
    # next_action 在 live prompt 里是 JSON 编码，比较前还原引号。
    assert 'feishu_auth(action="authorize")' in revoke.replace('\\"', '"'), revoke[:1500]
    assert '"status": "revoked"' not in revoke and not any(detail in revoke for detail in _HOST_DETAILS), revoke[:1500]
    assert path.read_bytes() == before


# LLM: 本机 TUI 没有唯一飞书管理员时，撤销在读写记录之前就认不出本人：如实报身份问题且未执行（not_started），
#   不是 OAUTH_RUNTIME_ERROR/结果未知，回合也不被阻断。
# 函数用途: 经真实 Gateway 回合锁定身份失败的撤销结果。
def test_fresh_gateway_turn_revoke_without_identity_says_so(feishu):
    search_world._owner(feishu, 'tui_main', admins=(), authorize=False)
    _agent, _response, (revoke,) = _turn(_gateway(feishu), 'tui_main', [{'action': 'revoke'}], tool='feishu_auth')
    head = revoke.partition('\n')[0]
    assert 'status=failed' in head and 'effect_outcome=not_started' in head, revoke[:1500]
    assert 'PERSONAL_IDENTITY_UNAVAILABLE' in revoke and '未执行撤销' in revoke, revoke[:1500]
    assert 'OAUTH_RUNTIME_ERROR' not in revoke and 'OUTCOME_UNKNOWN' not in revoke, revoke[:1500]


# LLM: 申请清单新增 scope 后已存授权变 configuration_changed（实机 14,499 字被外置成切片，模型误称没有查询结果）。
#   status 须紧凑不外置、决策字段在前，并点名已配置但未授予的 scope 与授予/配置数量；TUI 与飞书调用方一致。
# 函数用途: 经真实 Gateway 回合锁定状态结果的大小上限与配置/授予差。
@pytest.mark.parametrize('kind', ['user_a', 'p2p_main', 'tui_main'])
def test_fresh_gateway_turn_status_is_compact_and_names_scopes_to_grant(feishu, kind):
    search_world._owner(feishu, kind)
    added = 'drive:drive.metadata:readonly'
    feishu.config.feishu_oauth_scopes = [*search_world.SCOPES, added]
    _agent, _response, (status,) = _turn(_gateway(feishu), kind, [{'action': 'status'}], tool='feishu_auth')
    assert '完整工具输出已外置' not in status and len(status) < 2000, (len(status), status[:800])
    facts, _end = json.JSONDecoder().raw_decode(status[status.index('{'):])
    assert list(facts)[:3] == ['oauth_status', 'required_action', 'configured_scopes_not_granted'], list(facts)
    assert facts['oauth_status'] == 'configuration_changed' and facts['configured_scopes_not_granted'] == [added]
    assert facts['granted_scopes_not_configured'] == [] and facts['full_details'] == 'feishu_auth(action="permissions")'
    assert (facts['granted_scope_count'], facts['configured_scope_count']) == (
        len(search_world.SCOPES), len(search_world.SCOPES) + 1)
    assert not {'capabilities', 'optional_capabilities', 'granted_scopes', 'permission_settings_url', 'notes'} & set(facts)

