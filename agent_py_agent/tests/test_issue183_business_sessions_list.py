"""#183 业务会话列表：真实认证 HTTP、W1 等价性和冻结注册表回归。"""
from __future__ import annotations

import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.owner_conversation_store import owner_conversation_store
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests import test_mega_business_api_actions as harness

background_http = harness.background_http
background_call = harness.background_call
native_request = harness.native_request


# LLM: 只用原 owner 路径裁决和 Store writer 准备测试数据，不替换任何读取或认证逻辑。
# 函数用途: 给指定身份写入一条真实会话绑定和消息。
def seed_session(case, user, conversation_id, *, channel='feishu'):
    _, base = case
    owner = (OwnerIdentity.local_main() if channel == 'chat'
        else OwnerIdentity.provider_user(channel, user))
    scoped = home_paths_with_owner(base.home_paths, resolve_owner_home(base.home_paths.root, owner))
    store = owner_conversation_store(base, scoped, initialize=True)
    thread = store.threads.get_or_create({'canonical_user_id': user, 'channel': channel,
        'channel_conversation_id': conversation_id, 'channel_user_id': user,
        'owner_id': scoped.owner_id, 'owner_home': str(scoped.owner_home_dir)})
    store.messages.append({'thread_id': thread.thread_id, 'role': 'user',
        'content': '会话内容 ' + conversation_id, 'metadata': {'gateway_request_id': conversation_id}})
    return store, thread, scoped.owner_id


# LLM: 管理员请求只带真实 Gateway 凭据；不伪造身份头，也不从 JSON 选择 owner。
# 函数用途: 使用无身份头的原认证入口发送请求。
def admin_request(case, path, data):
    server, _ = case
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=10)
    try:
        connection.request('POST', path, json.dumps(data), headers={
            'Content-Type': 'application/json', 'X-Gateway-Token': server._local_client_credential})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


# LLM: 同一身份、limit、cursor 和在途选项经过两个真实 HTTP 路由，逐页比较完整业务数据。
# 函数用途: 核对业务入口与 W1 列表相同，并通过 v13 专用发现入口展示能力。
@pytest.mark.parametrize('include_inflight', [None, True, False])
def test_sessions_list_matches_http_list(background_http, include_inflight):
    expected = set()
    for index in range(3):
        _, thread, owner_id = seed_session(background_http, 'business-alice', f'alice-page-{index}')
        expected.add(thread.thread_id)
    params = {'limit': 1}
    if include_inflight is not None:
        params['include_inflight'] = include_inflight
    seen = set()
    for _ in range(3):
        status, _, raw = native_request(background_http, 'POST', '/client/history',
            {'operation': 'list', **params})
        history = json.loads(raw)
        assert status == 200 and history['ok'] is True, history
        status, result = background_call(background_http, 'sessions.list', params)
        assert status == 200 and result['error'] is None, result
        data = result['data']
        assert data == {key: history[key] for key in (
            'owner_id', 'items', 'next_cursor', 'coverage', 'inflight_coverage', 'load_errors')}
        assert data['owner_id'] == owner_id
        assert len(data['items']) == 1
        thread_id = data['items'][0]['thread_id']
        assert thread_id not in seen
        seen.add(thread_id)
        if data['next_cursor'] is not None:
            params['cursor'] = data['next_cursor']
    assert seen == expected and data['next_cursor'] is None
    status, capabilities = background_call(background_http, 'system.capabilities.extensions')
    assert status == 200 and 'sessions.list' in capabilities['data']['supported_actions'], capabilities
    # 冻结 system.capabilities 只列原生冻结动作；扩展不能污染它。
    status, frozen = background_call(background_http, 'system.capabilities')
    assert status == 200 and 'sessions.list' not in frozen['data']['supported_actions']






# LLM: 关闭既有开关仍拒绝业务动作；W1 历史列表不随业务开关失效。
# 函数用途: 保住默认关闭的业务门与始终可用的 HTTP 列表。
def test_sessions_list_disabled_spaces_is_503(background_http):
    seed_session(background_http, 'business-alice', 'alice-visible')
    assert background_call(background_http, 'sessions.list')[0] == 200
    background_http[1].config.business_spaces_enabled = False
    status, result = background_call(background_http, 'sessions.list')
    assert status == 503 and result['error']['code'] == 'HOST_NOT_READY', result
    status, _, raw = native_request(background_http, 'POST', '/client/history', {'operation': 'list'})
    assert status == 200 and json.loads(raw)['ok'] is True
    background_http[1].config.business_spaces_enabled = True
    assert background_call(background_http, 'sessions.list')[0] == 200


# LLM: 无效参数从原 schema 门拒绝，合法长度的坏/外域 cursor 才进入 W1 并归一旧错误码。
# 函数用途: 覆盖边界、额外字段、默认值及当前 CURSOR_EXPIRED 状态。
def test_sessions_list_schema_and_cursor_errors(background_http):
    seed_session(background_http, 'business-alice', 'alice-one')
    seed_session(background_http, 'business-alice', 'alice-two')
    invalid = [{'limit': 0}, {'limit': 101}, {'limit': True}, {'limit': '1'},
        {'unknown': True}, {'owner_id': 'local/main'}, {'cursor': ''}, {'cursor': 'x' * 2049},
        {'cursor': None}, {'include_inflight': 'yes'}]
    for params in invalid:
        status, result = background_call(background_http, 'sessions.list', params)
        assert status == 400 and result['error']['code'] == 'INVALID_SCHEMA', (params, result)
    status, first = background_call(background_http, 'sessions.list', {'limit': 1})
    assert status == 200 and first['data']['next_cursor'], first
    cursor = first['data']['next_cursor']
    for params, user in (({'cursor': '!'}, 'business-alice'), ({'cursor': cursor}, 'business-bob')):
        status, result = background_call(background_http, 'sessions.list', params, user=user)
        assert status == 410 and result['error']['code'] == 'CURSOR_EXPIRED', result
        assert result['data'] == {}
    status, result = background_call(background_http, 'sessions.list', {'limit': 100})
    assert status == 200 and len(result['data']['items']) == 2, result


# LLM: 用当前其它显式分片重载作为 base，比较动作全集、别名及 W11 handler 身份。
# 函数用途: 确认 sessions 分片仍只增加一个无别名动作，没有重定义 conversations.list。
