"""内网本人授权：回调地址规则、仅回调监听、私聊粘贴回调地址；真实 OAuth 状态机 + 回环 Gateway + 飞书受理入口，零真实租户数据。"""
from __future__ import annotations

import http.client
import json
import logging
import socket
import time
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from agent_py_agent.agent.adapter import feishu as feishu_adapter
from agent_py_agent.agent.adapter import feishu_agent_panel
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.attempt.sandbox import gateway_bound_ports
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.common.json_io import read_json_object_report
from agent_py_agent.agent.conversation.input_dependencies import arm_input_dependency
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings.capability_config import DEFAULT_FEISHU_OAUTH_SCOPES
from agent_py_agent.agent.user_space import feishu_oauth as oauth
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.tests._credential_test_helpers import _active
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call
from agent_py_agent.tests.test_feishu_user_docs import ADMIN, USER_A, USER_B, _agent, _tui

SAVED = '本人授权已安全保存，原任务将恢复。'


def _free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize('uri', [
    'https://callback.example.com/feishu/oauth/callback',
    'https://callback.example.com:8443/feishu/oauth/callback',
    'https://10.1.2.3/feishu/oauth/callback',
    'http://127.0.0.1:18990/feishu/oauth/callback',
    'http://localhost:18990/feishu/oauth/callback',
    'http://[::1]:18990/feishu/oauth/callback',
    'http://10.0.0.5:18990/feishu/oauth/callback',
    'http://172.16.3.4/feishu/oauth/callback',
    'http://172.31.255.255:8080/feishu/oauth/callback',
    'http://192.168.1.20:18990/feishu/oauth/callback',
    'http://[fd12:3456::1]:18990/feishu/oauth/callback',
])
def test_redirect_uri_rule_accepts_https_and_intranet_http_literals(uri):
    assert oauth.redirect_uri_problem(uri) == ''


@pytest.mark.parametrize(('uri', 'reason'), [
    ('', '未配置'),
    (None, '未配置'),
    ('http://8.8.8.8/feishu/oauth/callback', '回环或内网 IP'),
    ('http://callback.example.com/feishu/oauth/callback', '回环或内网 IP'),
    ('http://localhost.example.com/feishu/oauth/callback', '回环或内网 IP'),
    ('http://172.32.0.1/feishu/oauth/callback', '回环或内网 IP'),
    ('http://169.254.1.1/feishu/oauth/callback', '回环或内网 IP'),
    ('http://100.64.0.1/feishu/oauth/callback', '回环或内网 IP'),
    ('http://[2001:db8::1]/feishu/oauth/callback', '回环或内网 IP'),
    ('https://callback.example.com/feishu/oauth/callback/', '路径必须正好是'),
    ('https://callback.example.com/other', '路径必须正好是'),
    ('https://callback.example.com/feishu/oauth/callback?x=1', '不带查询参数'),
    ('https://callback.example.com/feishu/oauth/callback#f', '不带查询参数'),
    ('https://user:pw@callback.example.com/feishu/oauth/callback', '不含账号密码'),
    ('ftp://callback.example.com/feishu/oauth/callback', 'https 或内网 http'),
    ('https://callback.example.com:0/feishu/oauth/callback', '端口无效'),
    ('https://callback.example.com:99999/feishu/oauth/callback', '不是有效 URL'),
])
def test_redirect_uri_rule_rejects_with_named_reason(uri, reason):
    assert reason in oauth.redirect_uri_problem(uri)


@pytest.fixture
def owners(tmp_path, monkeypatch):
    config = CapabilityConfig(feishu_oauth_redirect_uri='https://callback.example.invalid/feishu/oauth/callback')
    monkeypatch.setattr(oauth, 'deployment_capability_config', lambda home: config)
    env = SimpleNamespace(root=tmp_path, monkeypatch=monkeypatch, config=config)
    return env


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_invalid_redirect_rejection_names_problem_and_accepted_forms_without_card(owners, case):
    owners.config.feishu_oauth_redirect_uri = 'http://callback.example.com:18990/feishu/oauth/callback'
    if case == 'main_tui':
        agent, cards = _agent(owners, 'main', 'main')
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', ADMIN)
        _tui(agent)
    else:
        agent, cards = _agent(owners, 'user', USER_A)
        _active(agent, actor_id=USER_A)
    result = execute_registry_test_call(agent.tools, 'feishu_auth', {'action': 'authorize'}, allowed_tools=['feishu_auth'],
        run_id=str(agent._current_run_params.run_id), register_with=agent)
    assert not result.ok and cards == []
    assert 'callback.example.com' not in result.output and 'my-agent ' not in result.output
    guidance = json.loads(execute_registry_test_call(agent.tools, 'feishu_auth', {'action': 'permissions'},
        allowed_tools=['feishu_auth'], run_id=str(agent._current_run_params.run_id), register_with=agent).output)
    assert guidance['required_action'] == 'configure_application_oauth'
    assert 'my-agent ' not in guidance['setup_instructions']
    if case == 'main_tui':
        for text in ('http 回调只允许回环或内网 IP 字面量', 'https://<域名或IP>[:端口]/feishu/oauth/callback',
                     'http://<回环或内网IP>[:端口]/feishu/oauth/callback', '192.168.0.0/16'):
            assert text in result.output
        assert 'feishu_oauth_callback_listen' in guidance['setup_instructions']
    else:
        assert '飞书授权尚未开通，请联系管理员' in result.output
        assert guidance['setup_instructions'] == '飞书授权尚未开通，请联系管理员。'
        assert 'feishu_oauth_callback_listen' not in guidance['setup_instructions']


def _listen(listen, redirect):
    return SimpleNamespace(feishu_oauth_callback_listen=listen, feishu_oauth_redirect_uri=redirect)


@pytest.mark.parametrize(('listen', 'redirect', 'expected'), [
    ('', 'https://callback.example.com/feishu/oauth/callback', None),
    ('0.0.0.0:18990', 'http://192.168.1.20:18990/feishu/oauth/callback', ('0.0.0.0', 18990)),
    ('127.0.0.1:18990', 'http://127.0.0.1:18990/feishu/oauth/callback', ('127.0.0.1', 18990)),
    ('[::]:18990', 'http://[fd00::5]:18990/feishu/oauth/callback', ('::', 18990)),
    ('10.0.0.8:8443', 'https://callback.example.com:8443/feishu/oauth/callback', ('10.0.0.8', 8443)),
    ('0.0.0.0:80', 'http://10.0.0.8/feishu/oauth/callback', ('0.0.0.0', 80)),
])
def test_callback_listener_parses_matching_configuration(listen, redirect, expected):
    assert oauth.oauth_callback_listener(_listen(listen, redirect)) == expected


@pytest.mark.parametrize(('listen', 'redirect', 'needle'), [
    ('18990', 'http://10.0.0.8:18990/feishu/oauth/callback', '格式无效'),
    ('localhost:18990', 'http://10.0.0.8:18990/feishu/oauth/callback', '格式无效'),
    ('0.0.0.0', 'http://10.0.0.8:18990/feishu/oauth/callback', '格式无效'),
    ('0.0.0.0:0', 'http://10.0.0.8:18990/feishu/oauth/callback', '格式无效'),
    ('0.0.0.0:70000', 'http://10.0.0.8:18990/feishu/oauth/callback', '格式无效'),
    ('0.0.0.0:+1899', 'http://10.0.0.8:18990/feishu/oauth/callback', '格式无效'),
    ('::1:18990', 'http://[::1]:18990/feishu/oauth/callback', '格式无效'),
    ('[127.0.0.1]:18990', 'http://127.0.0.1:18990/feishu/oauth/callback', '格式无效'),
    (18990, 'http://10.0.0.8:18990/feishu/oauth/callback', '需为字符串'),
    ('0.0.0.0:18990', '', '未配置'),
    ('0.0.0.0:18990', 'http://callback.example.com:18990/feishu/oauth/callback', '回环或内网 IP'),
    ('0.0.0.0:18990', 'http://10.0.0.8:18990/feishu/oauth/other', '路径必须正好是'),
    ('0.0.0.0:18990', 'http://10.0.0.8:18991/feishu/oauth/callback', 'http://10.0.0.8:18990/feishu/oauth/callback'),
    ('0.0.0.0:18990', 'https://callback.example.com/feishu/oauth/callback', '端口 443'),
    ('[::]:18990', 'http://[fd00::5]/feishu/oauth/callback', 'http://[fd00::5]:18990/feishu/oauth/callback'),
])
def test_callback_listener_rejects_with_fix(listen, redirect, needle):
    with pytest.raises(oauth.FeishuOAuthError) as caught:
        oauth.oauth_callback_listener(_listen(listen, redirect))
    assert caught.value.reason_code == 'OAUTH_CALLBACK_LISTENER_INVALID'
    assert needle in str(caught.value) and 'feishu_oauth_' in str(caught.value)


# LLM: 交换接口按一次性 code 找到发起人；user_info 只认本次签发的 token，假接口不会联网。
# 函数用途: 安装本地 token 交换替身并记录兑换过的 code 数量（不落盘）。
def _install_exchange(env):
    def api(method, path, body=None, token=''):
        if path.endswith('/user_info'):
            return {'code': 0, 'data': {'open_id': env.tokens[token]}}
        env.exchanges += 1
        actor = env.codes[body['code']]
        access = f'Access-{actor}-{env.exchanges}'
        env.tokens[access] = actor
        return {'code': 0, 'access_token': access, 'expires_in': 3600, 'refresh_token': 'Refresh-' + access,
                'refresh_token_expires_in': 86400, 'scope': ' '.join(DEFAULT_FEISHU_OAUTH_SCOPES)}

    env.monkeypatch.setattr(oauth, '_oauth_api', api)


def _gateway(env, *, port=0):
    server = GatewayHTTPServer(port, gateway_paths_from_root(env.root / f'gateway-{uuid.uuid4().hex[:6]}'),
                               params=GatewayHTTPServerParams(agent=env.base))
    env.servers.append(server)
    return server


@pytest.fixture
def intranet(tmp_path, monkeypatch):
    port = _free_port()
    config = CapabilityConfig(feishu_oauth_redirect_uri=f'http://127.0.0.1:{port}/feishu/oauth/callback',
                              feishu_oauth_callback_listen=f'127.0.0.1:{port}')
    monkeypatch.setattr(oauth, 'deployment_capability_config', lambda home: config)
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))
    env = SimpleNamespace(root=tmp_path, monkeypatch=monkeypatch, config=config, codes={}, tokens={}, exchanges=0,
                          listener_port=port, servers=[], replies=[], seen=[])
    env.base, env.base_cards = _agent(env, 'main', 'main')
    bind_admin_channel_identity(env.base.home_paths.root, 'feishu', ADMIN)
    _install_exchange(env)
    monkeypatch.setattr(feishu_adapter, '_send_feishu_rendered',
                        lambda user_id, text, token, *args, **kwargs: env.replies.append((user_id, text)) or {'ok': True})
    # 群聊提示是对原消息的回复：记录被回复的消息编号。
    monkeypatch.setattr(feishu_adapter, '_reply_feishu_rendered',
                        lambda reply_to, text, token, *args, **kwargs: env.replies.append((reply_to, text)) or {'ok': True})
    try:
        yield env
    finally:
        while env.servers:
            env.servers.pop().stop()


def _stop(env, server):
    env.servers.remove(server)
    server.stop()


def _started(env):
    server = _gateway(env)
    server.start()
    env.server = server
    env.gateway_port = server.server.server_address[1]
    return server


# 三种本人身份：本机管理员（TUI 任务 / 管理员飞书私聊）与普通飞书用户；各自发起一张真实授权卡。
def _pending(env, case):
    if case in {'main_tui', 'main_p2p'}:
        agent, cards, actor = env.base, env.base_cards, ADMIN
        if case == 'main_tui':
            _tui(agent)
        else:
            _active(agent, actor_id=ADMIN)
    else:
        actor = {'user_a': USER_A, 'user_b': USER_B}[case]
        agent, cards = _agent(env, 'user', actor)
        _active(agent, actor_id=actor)
    dependency = oauth.request_oauth(agent)
    arm_input_dependency(agent, dependency['input_id'])
    card = cards[-1]
    state = parse_qs(urlsplit(card['elements'][1]['actions'][0]['url']).query)['state'][0]
    code = 'Synthetic-Code-' + uuid.uuid4().hex
    env.codes[code] = actor
    callback = f"{env.config.feishu_oauth_redirect_uri}?{urlencode({'code': code, 'state': state})}"
    return SimpleNamespace(agent=agent, actor=actor, card=card, code=code, state=state, url=callback,
                           input_id=dependency['input_id'])


def _status(pending):
    return oauth.oauth_status(pending.agent)['status']


def _wakes(pending):
    return len(pending.agent.conversation_store.wakes.pending(limit=0))


def _request(port, method, target, *, body=None, headers=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        connection.request(method, target, body=None if body is None else json.dumps(body), headers=headers or {})
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    try:
        return response.status, json.loads(raw) if raw else {}
    except ValueError:
        return response.status, {'raw': raw.decode('utf-8', 'replace')}


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_callback_only_listener_completes_browser_callback(intranet, case):
    server = _started(intranet)
    assert server.oauth_callback_server is not None
    pending = _pending(intranet, case)
    assert _status(pending) == 'pending' and _wakes(pending) == 0
    status, body = _request(intranet.listener_port, 'GET', urlsplit(pending.url)._replace(scheme='', netloc='').geturl())
    assert (status, body.get('ok'), body.get('message')) == (200, True, SAVED)
    assert _status(pending) == 'ready' and _wakes(pending) == 1 and intranet.exchanges == 1
    # 同一回调重放只补原唤醒，不再兑换一次性 code。
    status, body = _request(intranet.listener_port, 'GET', urlsplit(pending.url)._replace(scheme='', netloc='').geturl())
    assert status == 200 and intranet.exchanges == 1 and _wakes(pending) == 1


def test_callback_only_listener_exposes_no_gateway_api(intranet):
    server = _started(intranet)
    credential = {'X-Gateway-Token': server._local_client_credential, 'X-Channel': 'feishu', 'X-User-Id': ADMIN,
                  'X-Channel-Chat-Type': 'p2p', 'Content-Type': 'application/json'}
    port = intranet.listener_port
    assert _request(intranet.gateway_port, 'GET', '/status')[0] == 200
    for method, target, headers, body in (
            ('GET', '/status', {}, None), ('GET', '/metrics', {}, None), ('GET', '/', {}, None),
            ('GET', '/feishu/oauth/callbackx?state=a&code=b', {}, None),
            ('GET', '/feishu/oauth/callback/../../status', {}, None),
            ('POST', '/feishu/oauth/callback?state=a&code=b', {}, {}),
            ('POST', '/client/feishu-oauth-paste', credential, {'callback_url': 'x'}),
            ('POST', '/control', credential, {}),
            ('PUT', '/feishu/oauth/callback?state=a&code=b', {}, {}),
            ('DELETE', '/status', {}, None), ('PATCH', '/status', {}, {}), ('OPTIONS', '/status', {}, None)):
        status, payload = _request(port, method, target, body=body, headers=headers)
        assert status == 404 and payload == {'error': 'not found'}, (method, target, status, payload)
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        connection.request('HEAD', '/feishu/oauth/callback?state=a&code=b')
        response = connection.getresponse()
        assert response.status == 404 and response.read() == b''
    finally:
        connection.close()
    assert _request(port, 'TRACE', '/status')[0] == 501
    # 签名不对的回调仍走原处理器，只给固定拒绝回执（标准库把开头的 // 归一成 /，同样只到回调处理器）。
    for target in ('/feishu/oauth/callback?state=ir1.e30.bad&code=Synthetic',
                   '//feishu/oauth/callback?state=ir1.e30.bad&code=Synthetic'):
        status, payload = _request(port, 'GET', target)
        assert status == 403 and payload['error_code'] == 'FEISHU_USER_AUTH_REQUIRED'


def test_listener_starts_and_stops_with_gateway_and_registers_sandbox_port(intranet):
    server = _started(intranet)
    port = intranet.listener_port
    assert port in gateway_bound_ports() and intranet.gateway_port in gateway_bound_ports()
    assert server.oauth_callback_server.server_address[1] == port
    _stop(intranet, server)
    assert server.oauth_callback_server is None and port not in gateway_bound_ports()
    with pytest.raises(OSError):
        socket.create_connection(('127.0.0.1', port), timeout=2).close()
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', port))


def test_listener_off_by_default_and_unreadable_deployment_config_opens_nothing(intranet, caplog):
    intranet.config.feishu_oauth_callback_listen = ''
    server = _started(intranet)
    assert server.oauth_callback_server is None and intranet.listener_port not in gateway_bound_ports()
    _stop(intranet, server)

    def unreadable(home):
        raise ValueError('部署能力配置解析失败（synthetic）。')

    intranet.monkeypatch.setattr(oauth, 'deployment_capability_config', unreadable)
    caplog.set_level(logging.WARNING)
    server = _started(intranet)
    assert server.oauth_callback_server is None
    assert '未启动本人授权回调监听' in caplog.text


@pytest.mark.parametrize('fault', ['port_mismatch', 'path_mismatch', 'public_http', 'bad_listen', 'same_port'])
def test_gateway_refuses_to_start_on_listener_mismatch_before_binding(intranet, fault):
    port = intranet.listener_port
    gateway_port = 0
    if fault == 'port_mismatch':
        intranet.config.feishu_oauth_redirect_uri = f'http://127.0.0.1:{port + 1}/feishu/oauth/callback'
    elif fault == 'path_mismatch':
        intranet.config.feishu_oauth_redirect_uri = f'http://127.0.0.1:{port}/oauth/callback'
    elif fault == 'public_http':
        intranet.config.feishu_oauth_redirect_uri = f'http://callback.example.com:{port}/feishu/oauth/callback'
    elif fault == 'bad_listen':
        intranet.config.feishu_oauth_callback_listen = f'callback.example.com:{port}'
    else:
        gateway_port = port
    before = set(gateway_bound_ports())
    server = _gateway(intranet, port=gateway_port)
    with pytest.raises(oauth.FeishuOAuthError) as caught:
        server.start()
    assert caught.value.reason_code == 'OAUTH_CALLBACK_LISTENER_INVALID'
    assert 'feishu_oauth_' in str(caught.value)
    assert server.server is None and server.oauth_callback_server is None
    assert set(gateway_bound_ports()) == before
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', port))


def test_authorization_card_tells_user_to_send_address_bar_in_private_chat(intranet):
    pending = _pending(intranet, 'user_a')
    elements = pending.card['elements']
    assert elements[1]['tag'] == 'action' and elements[1]['actions'][0]['text']['content'] == '授权我的飞书账号'
    assert elements[2]['text']['content'] == '如点授权后页面打不开，请复制浏览器地址栏的完整地址，私聊发给本机器人即可完成授权。'


def _adapter(env, *, port=None):
    adapter = FeishuAdapter({'feishu_session_lock_enabled': False, 'my_agent_home': str(env.base.home_paths.root),
                             'gateway_port': port or env.gateway_port})
    adapter._resolve_bot_open_id = lambda: 'ou_bot'
    adapter._get_tenant_access_token = lambda: 'Synthetic-Tenant-Token'
    adapter.on_message(lambda message: env.seen.append(message) or True)
    return adapter


def _event(actor, text, *, chat_type='p2p', mention=True):
    mentioned = chat_type == 'group' and mention
    message = {'message_id': 'om_' + uuid.uuid4().hex, 'message_type': 'text', 'chat_type': chat_type,
               'chat_id': 'oc_p2p_' + actor if chat_type == 'p2p' else 'oc_group_synthetic',
               'content': json.dumps({'text': '@_user_1 ' + text if mentioned else text})}
    if mentioned:
        message['mentions'] = [{'key': '@_user_1', 'id': {'open_id': 'ou_bot'}, 'name': 'bot'}]
    return {'header': {'event_type': 'im.message.receive_v1', 'tenant_key': 'synthetic-tenant', 'app_id': ''},
            'event': {'message': message, 'sender': {'sender_id': {'open_id': actor}, 'sender_type': 'user'}}}


# LLM: 授权码只允许出现在交换请求里：回复、派发、日志和临时目录下任何文件都不能含它。
# 函数用途: 断言粘贴的授权码没有进入模型、会话、日志或磁盘。
def _assert_code_contained(env, code, caplog):
    assert all(code not in text for _user, text in env.replies)
    assert all(code not in str(message.content) for message in env.seen)
    assert code not in caplog.text
    for path in env.root.rglob('*'):
        if path.is_file() and not path.is_symlink():
            assert code.encode() not in path.read_bytes(), path.name


def _no_session_lock(*_args, **_kwargs):
    pytest.fail('授权地址必须在会话锁暂存之前截下')


@pytest.mark.parametrize('case', ['main_tui', 'main_p2p', 'user_a'])
def test_pasted_callback_completes_authorization_without_reaching_model_or_logs(intranet, caplog, case):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger='agent_py_agent')
    _started(intranet)
    pending = _pending(intranet, case)
    intranet.monkeypatch.setattr(feishu_adapter, '_session_message_lock_disposition', _no_session_lock)
    adapter = _adapter(intranet)
    result = adapter._handle_feishu_event(_event(pending.actor, f'授权后打不开，地址是 {pending.url} 谢谢'))
    assert (result.status, result.reason_code) == ('accepted', 'FEISHU_OAUTH_PASTE_HANDLED')
    assert intranet.replies == [(pending.actor, SAVED)] and intranet.seen == []
    assert _status(pending) == 'ready' and _wakes(pending) == 1 and intranet.exchanges == 1
    assert 'feishu_oauth_paste {"gateway_status":200,"error_code":"","reply_sent":true}' in caplog.text
    # 再发一次同一地址：幂等回执，不重复兑换、不重复唤醒。
    result = adapter._handle_feishu_event(_event(pending.actor, pending.url))
    assert result.status == 'accepted' and intranet.replies[-1] == (pending.actor, SAVED)
    assert intranet.exchanges == 1 and _wakes(pending) == 1 and intranet.seen == []
    _assert_code_contained(intranet, pending.code, caplog)


@pytest.mark.parametrize(('owner', 'sender'), [('user_a', USER_B), ('user_a', ADMIN), ('main_p2p', USER_A)])
def test_pasted_callback_from_another_user_is_refused_and_original_still_works(intranet, caplog, owner, sender):
    _started(intranet)
    pending = _pending(intranet, owner)
    adapter = _adapter(intranet)
    result = adapter._handle_feishu_event(_event(sender, pending.url))
    assert result.status == 'accepted' and intranet.seen == []
    assert intranet.replies == [(sender, '这条授权地址属于另一位用户发起的授权，未处理。请在你自己的私聊里点你自己的授权卡。')]
    assert _status(pending) == 'pending' and intranet.exchanges == 0 and _wakes(pending) == 0
    adapter._handle_feishu_event(_event(pending.actor, pending.url))
    assert intranet.replies[-1] == (pending.actor, SAVED) and _status(pending) == 'ready'
    _assert_code_contained(intranet, pending.code, caplog)


@pytest.mark.parametrize('fault', ['replaced', 'expired', 'tampered'])
def test_stale_or_foreign_state_gets_reclick_reply_without_exchange(intranet, caplog, fault):
    _started(intranet)
    pending = _pending(intranet, 'user_a')
    url = pending.url
    if fault == 'replaced':
        oauth.oauth_status(pending.agent, revoke=True)
        current = _pending_again(intranet, pending)
    elif fault == 'expired':
        path = oauth.oauth_path(pending.agent, pending.actor)
        row = read_json_object_report(path, context='test.oauth').payload
        path.write_text(json.dumps({**row, 'expires_at': time.time() - 1}))
    else:
        url = url.replace('state=ir1.', 'state=ir1.A')
    adapter = _adapter(intranet)
    result = adapter._handle_feishu_event(_event(pending.actor, url))
    assert result.status == 'accepted' and intranet.seen == [] and intranet.exchanges == 0
    assert len(intranet.replies) == 1 and '已过期、已被新的授权卡替换' in intranet.replies[0][1]
    assert '授权我的飞书账号' in intranet.replies[0][1]
    if fault == 'replaced':
        assert _status(current) == 'pending'
        adapter._handle_feishu_event(_event(current.actor, current.url))
        assert intranet.replies[-1] == (current.actor, SAVED) and _status(current) == 'ready'
    _assert_code_contained(intranet, pending.code, caplog)


def _pending_again(env, pending):
    again = oauth.request_oauth(pending.agent)
    arm_input_dependency(pending.agent, again['input_id'])
    return _latest_pending(env, pending.agent, pending.actor, again['input_id'])


def _latest_pending(env, agent, actor, input_id):
    path = oauth.oauth_path(agent, actor)
    row = read_json_object_report(path, context='test.oauth').payload
    assert row['input_id'] == input_id and row['status'] == 'pending'
    code = 'Synthetic-Code-' + uuid.uuid4().hex
    env.codes[code] = actor
    url = f"{env.config.feishu_oauth_redirect_uri}?{urlencode({'code': code, 'state': row['state']})}"
    return SimpleNamespace(agent=agent, actor=actor, code=code, state=row['state'], url=url, input_id=input_id)


@pytest.mark.parametrize(('text', 'needle'), [
    ('http://127.0.0.1:1/feishu/oauth/callback?state=only', '授权地址不完整'),
    ('http://127.0.0.1:1/feishu/oauth/callback?code=a&state=b&code=c', '授权地址不完整'),
    ('http://10.0.0.1/feishu/oauth/callback?code=a&state=b http://10.0.0.2/feishu/oauth/callback?code=c&state=d',
     '一条消息里只能有一条授权地址'),
    ('10.0.0.1:18990/feishu/oauth/callback?code=a&state=b', '以 http:// 或 https:// 开头'),
])
def test_malformed_paste_gets_clear_reply_and_never_dispatches(intranet, caplog, text, needle):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger='agent_py_agent')
    _started(intranet)
    adapter = _adapter(intranet)
    result = adapter._handle_feishu_event(_event(USER_A, text))
    assert result.status == 'accepted' and intranet.seen == [] and intranet.exchanges == 0
    assert len(intranet.replies) == 1 and needle in intranet.replies[0][1]
    assert 'code=a' not in caplog.text


def test_pasted_callback_recognizes_ipv6_hosts_and_stops_at_surrounding_punctuation():
    from agent_py_agent.agent.adapter.feishu_oauth_paste import callback_urls

    url = 'http://[fd12:3456::1]:18990/feishu/oauth/callback?code=Synthetic&state=ir1.e30.sig'
    assert callback_urls(f'授权后打不开：{url}，帮我处理') == [url]
    assert callback_urls(f'地址（{url}）') == [url]
    assert callback_urls(f'see {url}, thanks.') == [url]
    assert callback_urls(f'{url}.') == [url]
    assert callback_urls('/feishu/oauth/callback 是什么') == []


GROUP_REFUSED = ('授权地址只能在与机器人的私聊里发送，这条群消息没有处理，授权码也没有使用。'
                 '请撤回这条群消息，再把同一地址私聊发给机器人（或在私聊里重新点授权卡）。')


# LLM: 群里贴出的地址带一次性授权码：不进模型、会话或群观察记录，也不兑换；同一地址随后在私聊发送仍然有效。
# 函数用途: 覆盖 @机器人 与未 @（本会进群观察）两条群消息入口，以及飞书普通用户与管理员（local/main）。
@pytest.mark.parametrize('case', ['user_a', 'main_p2p'])
@pytest.mark.parametrize('mention', [True, False])
def test_group_chat_paste_is_intercepted_without_using_the_code(intranet, caplog, case, mention):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger='agent_py_agent')
    _started(intranet)
    pending = _pending(intranet, case)
    native = feishu_agent_panel._call_gateway_api
    intranet.monkeypatch.setattr(feishu_agent_panel, '_call_gateway_api',
                                 lambda *args, **kwargs: pytest.fail('群聊不能兑换本人授权'))
    adapter = _adapter(intranet)
    adapter.group_require_bot_mention = True
    observed = []
    adapter._observation_callback = lambda observation: observed.append(observation) or True
    event = _event(pending.actor, f'授权后打不开，地址是 {pending.url}', chat_type='group', mention=mention)
    result = adapter._handle_feishu_event(event)
    assert (result.status, result.reason_code) == ('accepted', 'FEISHU_OAUTH_PASTE_GROUP_REFUSED')
    assert intranet.seen == [] and observed == []
    assert intranet.replies == [(event['event']['message']['message_id'], GROUP_REFUSED)]
    assert _status(pending) == 'pending' and intranet.exchanges == 0
    _assert_code_contained(intranet, pending.code, caplog)
    # 普通群消息照旧：@机器人 的派发，未 @ 的进群观察。
    adapter._handle_feishu_event(_event(pending.actor, '普通群消息', chat_type='group', mention=mention))
    assert (len(intranet.seen), len(observed)) == ((1, 0) if mention else (0, 1))
    # 授权码没被使用：同一地址改在私聊发送即可完成授权。
    intranet.monkeypatch.setattr(feishu_agent_panel, '_call_gateway_api', native)
    result = adapter._handle_feishu_event(_event(pending.actor, pending.url))
    assert result.status == 'accepted' and intranet.replies[-1] == (pending.actor, SAVED)
    assert _status(pending) == 'ready' and intranet.exchanges == 1


def test_gateway_unreachable_replies_and_retries_only_when_reply_failed(intranet, caplog):
    pending = _pending(intranet, 'user_a')
    adapter = _adapter(intranet, port=_free_port())
    result = adapter._handle_feishu_event(_event(pending.actor, pending.url))
    assert result.status == 'accepted' and intranet.seen == []
    assert len(intranet.replies) == 1 and '本机暂时无法处理授权地址' in intranet.replies[0][1]
    intranet.monkeypatch.setattr(feishu_adapter, '_send_feishu_rendered', lambda *args, **kwargs: None)
    result = adapter._handle_feishu_event(_event(pending.actor, pending.url))
    assert (result.status, result.reason_code, result.effect_outcome) == (
        'retryable', 'FEISHU_OAUTH_PASTE_UNAVAILABLE', 'not_started')
    assert intranet.seen == [] and _status(pending) == 'pending'
    _assert_code_contained(intranet, pending.code, caplog)


def test_paste_route_requires_adapter_credential_private_chat_and_exact_body(intranet):
    server = _started(intranet)
    pending = _pending(intranet, 'user_a')
    base = {'X-Channel': 'feishu', 'X-User-Id': USER_A, 'X-Channel-Chat-Type': 'p2p', 'Content-Type': 'application/json'}
    trusted = {**base, 'X-Gateway-Token': server._local_client_credential}
    port = intranet.gateway_port
    status, payload = _request(port, 'POST', '/client/feishu-oauth-paste', body={'callback_url': pending.url}, headers=base)
    assert status in {401, 403} and payload.get('ok') is not True
    status, payload = _request(port, 'POST', '/client/feishu-oauth-paste', body={'callback_url': pending.url},
                               headers={**trusted, 'X-Channel-Chat-Type': 'group'})
    assert (status, payload['error_code']) == (403, 'FEISHU_OAUTH_PASTE_INVALID')
    for body in ({'callback_url': pending.url, 'actor_id': USER_A}, {}, {'callback_url': 1},
                 {'callback_url': pending.url.replace('/feishu/oauth/callback', '/feishu/oauth/other')}):
        status, payload = _request(port, 'POST', '/client/feishu-oauth-paste', body=body, headers=trusted)
        assert (status, payload['error_code']) == (400, 'FEISHU_OAUTH_PASTE_INVALID'), body
    assert intranet.exchanges == 0 and _status(pending) == 'pending'
    status, payload = _request(port, 'POST', '/client/feishu-oauth-paste', body={'callback_url': pending.url}, headers=trusted)
    assert (status, payload['ok'], payload['message']) == (200, True, SAVED)


# LLM: P2-2 回归（实机 l2）：本人模式读取失败时的权限指引原来放在 authorization 键下，命中凭据字段名脱敏，模型只看到
#   占位符。这里走真实注册调用与实时提示投影，TUI 本机主（未绑定/已绑定管理员）与飞书用户同口径；真实 Authorization 头仍要遮住。
# 函数用途: 锁定模型可见的权限指引，且请求头脱敏没有放松。
@pytest.mark.parametrize('case', ['main_tui_unbound', 'main_tui', 'user_a'])
def test_user_history_failure_shows_permission_guidance_to_model(owners, case):
    from agent_py_agent.agent.agent_core.tool_context.reducer import (
        render_tool_result_for_live_prompt,
    )
    from agent_py_agent.agent.tooling.output_projection import redact_tool_output_text

    if case == 'user_a':
        agent, _cards = _agent(owners, 'user', USER_A)
        _active(agent, actor_id=USER_A)
    else:
        agent, _cards = _agent(owners, 'main', 'main')
        if case == 'main_tui':
            bind_admin_channel_identity(agent.home_paths.root, 'feishu', ADMIN)
        _tui(agent)
    result = execute_registry_test_call(agent.tools, 'channel_messages', {'action': 'list_chats', 'selector': 'user'},
        allowed_tools=['channel_messages'], run_id=str(agent._current_run_params.run_id), register_with=agent)
    expected = 'PERSONAL_IDENTITY_UNAVAILABLE' if case == 'main_tui_unbound' else 'FEISHU_USER_AUTH_REQUIRED'
    assert not result.ok and result.error_code == expected, (result.error_code, result.output[:800])
    seen = render_tool_result_for_live_prompt(result, {})
    assert '<redacted>' not in seen and '[REDACTED]' not in seen, seen[:1500]
    assert '"permission_guidance": {' in seen and '"required_scopes": ["im:chat:read"]' in seen, seen[:1500]
    assert 'https://open.feishu.cn/app/synthetic-app/auth?' in seen
    bearer = 'Synthetic-Header-Bearer-7Kq2Lm9'
    for text in (f'curl -H "Authorization: Bearer {bearer}" https://open.feishu.cn/open-apis/im/v1/chats',
                 json.dumps({'headers': {'Authorization': f'Bearer {bearer}'}}),
                 json.dumps({'authorization': f'Bearer {bearer}'})):
        assert bearer not in redact_tool_output_text(text, redaction='default'), text


# 函数用途: 建一个 P2-3 场景的 owner：TUI 本机主（未绑定/已绑定飞书管理员）、已绑定管理员飞书私聊或飞书普通用户。
def _setup_case_agent(owners, case):
    if case == 'user_a':
        agent, cards = _agent(owners, 'user', USER_A)
        _active(agent, actor_id=USER_A)
        agent._current_run_params.host_foreground_interactive = True
        return agent, cards
    agent, cards = _agent(owners, 'main', 'main')
    if case in {'main_tui', 'main_p2p'}:
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', ADMIN)
    if case == 'main_p2p':
        _active(agent, actor_id=ADMIN)
        agent._current_run_params.host_foreground_interactive = True
    else:
        _tui(agent)
    return agent, cards


def _auth_call(agent, action):
    return execute_registry_test_call(agent.tools, 'feishu_auth', {'action': action}, allowed_tools=['feishu_auth'],
        run_id=str(agent._current_run_params.run_id), register_with=agent)


# LLM: 未配回调时，仅已核验前台管理员（TUI 或已绑定管理员飞书私聊）看到启用决策与部署配置项，且不含任何 my-agent CLI 命令；
#   普通飞书用户不暴露宿主路径、配置键或管理员绑定状态，只给联系管理员提示。断言走模型实际看到的实时提示投影。
# 函数用途: 锁定前台管理员决策指引与普通用户隔离文案。
@pytest.mark.parametrize('case', ['main_tui_unbound', 'main_tui', 'main_p2p', 'user_a'])
def test_oauth_setup_guidance_names_keys_file_binding_and_dm_only_paste(owners, case):
    from pathlib import Path

    from agent_py_agent.agent.agent_core.tool_context.reducer import (
        render_tool_result_for_live_prompt,
    )

    owners.config.feishu_oauth_redirect_uri = ''
    agent, cards = _setup_case_agent(owners, case)
    status = _auth_call(agent, 'status')
    guidance = json.loads(status.output)
    path = str(Path(agent.home_paths.root) / 'config' / 'capability_config.yaml')
    assert guidance['required_action'] == 'configure_application_oauth' and guidance['application_setup_required'] is True
    refusal = _auth_call(agent, 'authorize')
    assert not refusal.ok and refusal.error_code == 'TOOL_UNAVAILABLE' and cards == []
    seen_views = (guidance['setup_instructions'], render_tool_result_for_live_prompt(status, {}),
                  render_tool_result_for_live_prompt(refusal, {}))
    for seen in seen_views:
        assert 'my-agent ' not in seen and '只能编辑该文件' not in seen, (case, seen[:600])
    if case == 'user_a':
        assert 'missing_configuration' not in guidance and 'deployment_config_path' not in guidance
        assert 'admin_binding' not in guidance
        assert guidance['setup_instructions'] == '飞书授权尚未开通，请联系管理员。'
        for seen in seen_views:
            assert '飞书授权尚未开通，请联系管理员。' in seen, (case, seen[:600])
            for hidden in (path, 'feishu_oauth_redirect_uri', 'feishu_oauth_callback_listen', '重启 Gateway'):
                assert hidden not in seen, (case, hidden, seen[:600])
        return
    assert guidance['missing_configuration'] == ['feishu_oauth_redirect_uri', 'feishu_oauth_callback_listen']
    assert guidance['deployment_config_path'] == path
    assert guidance.get('admin_binding') == {'main_tui_unbound': 'missing', 'main_tui': 'bound', 'main_p2p': 'bound'}[case]
    for seen in seen_views:
        for text in ('请管理员决定是否启用飞书用户授权', 'feishu_oauth_redirect_uri', 'feishu_oauth_callback_listen', path,
                     '/feishu/oauth/callback', '重定向 URL', '/restart', 'restart_gateway',
                     '只能把地址栏里完整的回调地址粘贴到与机器人的飞书私聊', '一次性授权码', '切勿粘贴到 TUI 或群聊'):
            assert text in seen, (case, text, seen[:600])
        assert 'feishu_app_id' not in seen and 'feishu_app_secret' not in seen, seen[:600]
        assert ('/admin <管理员密码>' in seen and '恰好绑定一个飞书账号' in seen) is (case == 'main_tui_unbound'), seen[:600]


# LLM: 应用凭据缺哪项就只点名哪项，陈述宿主配置要求而不给 my-agent config set 命令。
# 函数用途: 锁定只缺 App Secret 时不会误报 App ID，也不含 CLI 命令。
def test_oauth_setup_guidance_names_only_the_missing_app_credential(owners):
    owners.config.feishu_oauth_redirect_uri = ''
    agent, _cards = _setup_case_agent(owners, 'main_tui')
    agent.config.feishu_app_secret = ''
    guidance = json.loads(_auth_call(agent, 'status').output)
    assert guidance['missing_configuration'] == ['feishu_oauth_redirect_uri', 'feishu_oauth_callback_listen', 'feishu_app_secret']
    assert 'feishu_app_secret' in guidance['setup_instructions']
    assert '请管理员决定是否启用飞书用户授权' in guidance['setup_instructions']
    assert 'my-agent ' not in guidance['setup_instructions']
    assert 'feishu_app_id' not in guidance['setup_instructions']


# LLM: 回调已配好但本机 local/main 没有唯一飞书管理员：登录卡无处可发、TUI 认不出本人，status 先给 /admin 绑定这一步，
#   required_action 也不能是 authorize_current_user。
# 函数用途: 锁定已配置状态下的管理员绑定指引。
def test_configured_main_without_admin_binding_is_told_to_bind_first(owners):
    from agent_py_agent.agent.agent_core.tool_context.reducer import (
        render_tool_result_for_live_prompt,
    )

    agent, _cards = _setup_case_agent(owners, 'main_tui_unbound')
    status = _auth_call(agent, 'status')
    guidance = json.loads(status.output)
    assert guidance['configuration_status'] == 'configured' and guidance['application_setup_required'] is False
    assert (guidance['required_action'], guidance['admin_binding']) == ('bind_admin_identity', 'missing')
    assert guidance['status_error'] == {'reason_code': 'PERSONAL_IDENTITY_UNAVAILABLE'}
    for seen in (guidance['setup_instructions'], render_tool_result_for_live_prompt(status, {})):
        assert '/admin <管理员密码>' in seen and '恰好绑定一个飞书账号' in seen and '切勿粘贴到 TUI 或群聊' in seen, seen[:800]


# LLM: 回调已配好、本机 local/main 在 TUI 里却没有唯一飞书管理员时，authorize 原来把 HostActorError 当存储/运行时异常，
#   报 TOOL_OPERATION_OUTCOME_UNKNOWN（"副作用是否完成仍不确定"）。身份在建记录与发卡前解析，应是未发起的拒绝并给出绑定步骤。
# 函数用途: 锁定 authorize 拒绝为 not_started，且模型看到 /admin 绑定与私聊粘贴规则。
def test_authorize_without_admin_binding_is_a_not_started_refusal(owners):
    from agent_py_agent.agent.agent_core.tool_context.reducer import (
        render_tool_result_for_live_prompt,
    )

    agent, cards = _setup_case_agent(owners, 'main_tui_unbound')
    refusal = _auth_call(agent, 'authorize')
    seen = render_tool_result_for_live_prompt(refusal, {})
    assert not refusal.ok and refusal.error_code == 'FEISHU_USER_AUTH_REQUIRED' and cards == [], seen[:800]
    assert refusal.effect_outcome == 'not_started' and 'OUTCOME_UNKNOWN' not in seen, seen[:800]
    assert '/admin <管理员密码>' in seen and '恰好绑定一个飞书账号' in seen and '切勿粘贴到 TUI 或群聊' in seen, seen[:800]
    records = oauth.oauth_path_for_home(agent.home_paths.owner_home_dir, ADMIN).parent
    assert not records.exists() or not any(records.iterdir())
