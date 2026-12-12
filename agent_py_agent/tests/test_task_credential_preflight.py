"""同源两步登录走正式工具与本机 HTTP 假服务。只使用合成卡。"""
import json
import logging
from http.cookies import SimpleCookie
from urllib.parse import parse_qs

import pytest

from agent_py_agent.agent.backends.message_adapter import AnthropicMessageAdapter
from agent_py_agent.agent.tooling.web_fetch_runtime import FetchRawRequest, RawResponseParts
from agent_py_agent.agent.user_space.task_credential_http import credential_authenticated_request
from agent_py_agent.agent.user_space.task_credential_schema import (
    CredentialValidationError,
    credential_auth_config,
)
from agent_py_agent.tests.test_pp1118_r2_http_credential_boundary import (
    _invoke_production_web_fetch,
    _issue_submitted_card,
)
from agent_py_agent.tests.test_space_shared_credential_pool import _space, _tool
from agent_py_agent.tests.test_web_fetch_ssrf import server as _server

server = _server
_FIELDS = {'username': 'SyntheticB2Account', 'secret': 'SyntheticB2Password'}
_TOKEN = 'SyntheticB2Field&value'
_INITIAL = 'SyntheticB2Initial'
_SESSION = 'SyntheticB2Session'
_ROTATED = 'SyntheticB2Rotated'
_CSRF = 'SyntheticB2DoubleSubmit'


def _config(origin):
    return {'url': origin + '/login', 'body_fields': {'user': 'username', 'pass': 'secret'},
            'body_encoding': 'form', 'cookies': True, 'csrf_cookie': 'csrf'}


def _setup(tmp_path, server, kind, source):
    space = _space(tmp_path, kind)
    origin = f'http://127.0.0.1:{server.server_port}'
    ref, path = _issue_submitted_card(space.agent, origin + '/data', authentication='collected',
                                      fields_values=_FIELDS)
    config = _config(origin)
    config['preflight'] = {'url': origin + '/form', 'body_field': '_csrf', **source}
    configured = _tool(space, 'request_credentials', {'operation': 'configure', 'credential_ref': ref,
                                                       'authentication': 'login', 'auth_config': config})
    return space, origin, ref, path, configured


@pytest.mark.parametrize('kind,source', [
    ('main', {'hidden_input': '_field'}), ('user', {'header': 'X-Field'}),
    ('user', {'json_path': ['data', 'field']}),
])
def test_two_step_cookie_rotation_and_one_refresh(tmp_path, server, monkeypatch, caplog, kind, source):
    caplog.set_level(logging.INFO)
    space, origin, ref, path, configured = _setup(tmp_path, server, kind, source)
    assert configured.ok, configured.output
    hits = server.request_paths
    checks = []
    echo = ' '.join((*_FIELDS.values(), _INITIAL, _SESSION, _ROTATED, _CSRF))

    def serve(handler):
        hits.append(handler.path)
        cookies = {k: m.value for k, m in SimpleCookie(handler.headers.get('Cookie', '')).items()}
        if handler.path == '/form':
            checks.append(handler.command == 'GET' and not cookies)
            body = (b'<input name="_field" value="decoy"><INPUT value="SyntheticB2Field&amp;value" '
                    b'NAME="_field" type=hidden>') if 'hidden_input' in source else b'{}'
            if 'json_path' in source:
                body = json.dumps({'data': {'field': _TOKEN}}).encode()
            headers = {'Set-Cookie': f'seed={_INITIAL}; HttpOnly; Path=/'}
            if 'header' in source:
                headers['x-field'] = _TOKEN
            handler._send(200, 'text/html', body, headers)
        elif handler.path == '/login':
            form = parse_qs(handler.rfile.read(int(handler.headers['Content-Length'])).decode())
            checks.append(handler.command == 'POST' and cookies == {'seed': _INITIAL} and form == {
                'user': [_FIELDS['username']], 'pass': [_FIELDS['secret']], '_csrf': [_TOKEN]})
            handler._send(303, 'text/plain', b'', {'Location': '/done', 'Set-Cookie': f'sid={_SESSION}; Path=/'})
        elif handler.path == '/done':
            checks.append(cookies == {'seed': _INITIAL, 'sid': _SESSION})
            handler._send(200, 'text/plain', b'', {'Set-Cookie': f'csrf={_CSRF}; Path=/'})
        else:
            second = hits.count('/data') == 2
            checks.append(cookies == {'seed': _INITIAL, 'sid': _ROTATED if second else _SESSION, 'csrf': _CSRF}
                          and handler.headers.get('X-CSRF-Token') == _CSRF)
            if second:
                handler._send(401, 'text/plain', b'expired')
            else:
                handler._send(200, 'text/plain', ('B2_OK ' + echo + ' ' + _TOKEN).encode(),
                              {'Set-Cookie': f'sid={_ROTATED}; Path=/'})

    monkeypatch.setattr(server.RequestHandlerClass, 'do_GET', serve)
    monkeypatch.setattr(server.RequestHandlerClass, 'do_POST', serve, raising=False)
    for _ in range(2):
        result = _invoke_production_web_fetch(space.agent, {'url': origin + '/data', 'credential_ref': ref, 'mode': 'text'})
        assert result.ok, result.error_code
        transcript = AnthropicMessageAdapter().to_provider_messages([result])
        assert 'B2_OK' in result.output and 'B2_OK' in str(transcript)
        surfaces = str((result, result.metadata, transcript, space.texts, caplog.text, path.read_text()))
        assert all(value not in surfaces for value in (*echo.split(), _TOKEN))
    assert hits == ['/form', '/login', '/done', '/data', '/data', '/form', '/login', '/done', '/data']
    assert all(checks)
    assert json.loads(path.read_text())['session_ciphertext']


@pytest.mark.parametrize('case', ['missing', 'off_origin', 'redirect', 'rejected', 'challenge'])
def test_preflight_refusals(tmp_path, server, monkeypatch, case):
    source = {'hidden_input': '_field'}
    if case == 'off_origin':
        source['url'] = 'https://other.invalid/form'
    space, origin, ref, path, configured = _setup(tmp_path, server, 'user', source)
    if case == 'off_origin':
        assert not configured.ok and 'preflight.url' in configured.output and '同源' in configured.output
        assert json.loads(path.read_text())['authentication'] == 'collected'
        assert not server.request_paths
        return
    assert configured.ok, configured.output

    def serve(handler):
        server.request_paths.append(handler.path)
        if case == 'redirect':
            handler._send(302, 'text/plain', b'', {'Location': 'https://other.invalid/'})
        elif handler.path == '/form':
            hidden = b'<input type=hidden name=_field value=synthetic>' if case != 'missing' else b''
            handler._send(200, 'text/html', hidden + b'<input name=_field value=NotHidden>')
        elif case == 'challenge':
            handler._send(200, 'application/json', b'{"captcha_required":true}', {'Set-Cookie': 'sid=ChallengeCookie'})
        else:
            handler._send(401, 'text/plain', b'SyntheticRefusalBody')

    monkeypatch.setattr(server.RequestHandlerClass, 'do_GET', serve)
    monkeypatch.setattr(server.RequestHandlerClass, 'do_POST', serve, raising=False)
    result = _invoke_production_web_fetch(space.agent, {'url': origin + '/data', 'credential_ref': ref})
    assert not result.ok and 'SyntheticRefusalBody' not in str(result)
    row = json.loads(path.read_text())
    assert 'session_ciphertext' not in row
    assert row['verification_status'] == ('rejected' if case == 'rejected' else 'unverified')
    assert server.request_paths == (['/form', '/login'] if case in {'rejected', 'challenge'} else ['/form'])
    if case == 'rejected':
        assert '401' in result.output and '更新' in result.output
    elif case == 'redirect':
        assert '同源' in result.output
    else:
        assert 'browser-lite' in result.output and 'fill(credential_ref=' in result.output
        assert ('hidden_input' if case == 'missing' else '人工验证') in result.output


def test_preflight_requires_one_source_and_distinct_field():
    config = _config('https://example.org')
    base = {'url': 'https://example.org/form', 'body_field': '_csrf'}
    for change in ({}, {'header': 'X-CSRF', 'hidden_input': 'field'}, {'json_path': []},
                   {'hidden_input': 'hidden', 'body_field': 'pass'}, {'header': 'Set-Cookie'}):
        with pytest.raises(CredentialValidationError, match='preflight'):
            credential_auth_config('login', dict(config, preflight={**base, **change}),
                                   [{'name': name} for name in _FIELDS])


def test_single_post_rotation_is_private_and_does_not_extend_cache(tmp_path):
    agent = _space(tmp_path, 'user').agent
    origin = 'https://example.org'
    config = _config(origin)
    del config['csrf_cookie']
    ref, path = _issue_submitted_card(agent, origin + '/data', authentication='login', fields_values=_FIELDS,
                                     fields_spec=[{'name': name, 'label': name} for name in _FIELDS], auth_config=config)
    seen = []

    def send(request):
        if request.method == 'POST':
            return RawResponseParts(200, {'Set-Cookie': 'sid=' + _SESSION}, b'', request.url)
        seen.append(request.headers['Cookie'])
        return RawResponseParts(200, {'set-cookie': 'sid=' + _ROTATED}, b'ok', request.url)

    deadlines = []
    for _ in range(2):
        result, secrets = credential_authenticated_request(agent, ref,
            FetchRawRequest('web_fetch', origin + '/data', 'GET', {}, None, 5), send=send)
        assert not result.headers and _ROTATED in secrets
        deadlines.append(json.loads(path.read_text())['session_expires_at'])
    assert seen == ['sid=' + _SESSION, 'sid=' + _ROTATED]
    assert deadlines[0] == deadlines[1]


def test_preflight_stops_before_password_if_original_attempt_ends(tmp_path):
    from agent_py_agent.agent.user_space.task_credential_storage import CredentialInputError
    from agent_py_agent.tests.test_space_shared_credential_pool import _release

    space = _space(tmp_path, 'user')
    origin = 'https://example.org'
    config = _config(origin)
    config['preflight'] = {'url': origin + '/form', 'header': 'X-Field', 'body_field': '_csrf'}
    ref, path = _issue_submitted_card(space.agent, origin + '/data', authentication='login', fields_values=_FIELDS,
                                     fields_spec=[{'name': name, 'label': name} for name in _FIELDS], auth_config=config)
    methods = []

    def send(request):
        methods.append(request.method)
        _release(space)
        return RawResponseParts(200, {'X-Field': _TOKEN}, b'', request.url)

    with pytest.raises(CredentialInputError) as failure:
        credential_authenticated_request(space.agent, ref,
            FetchRawRequest('web_fetch', origin + '/data', 'GET', {}, None, 5), send=send)
    assert failure.value.effect_outcome == 'failed'
    assert methods == ['GET']
    assert 'session_ciphertext' not in json.loads(path.read_text())


def test_scoped_cookie_deletion_wins_over_late_response(tmp_path):
    agent = _space(tmp_path, 'user').agent
    origin = 'https://example.org'
    config = _config(origin)
    del config['csrf_cookie']
    url = origin + '/api/data'
    ref, path = _issue_submitted_card(agent, url, authentication='login', fields_values=_FIELDS,
                                     fields_spec=[{'name': name, 'label': name} for name in _FIELDS], auth_config=config)
    raw = FetchRawRequest('web_fetch', url, 'GET', {}, None, 5)
    methods = []

    def response(cookie):
        return RawResponseParts(200, {'Set-Cookie': 'sid=' + cookie + '; Path=/api'}, b'ok', url)

    def delete(request):
        methods.append(request.method)
        assert request.headers['Cookie'] == 'sid=' + _SESSION
        return response('expired; Max-Age=0')

    def send(request):
        methods.append(request.method)
        if request.method == 'POST':
            return response(_SESSION)
        credential_authenticated_request(agent, ref, raw, send=delete)
        return response(_ROTATED)

    credential_authenticated_request(agent, ref, raw, send=send)
    assert methods == ['POST', 'GET', 'GET']
    assert 'session_ciphertext' not in json.loads(path.read_text())


def test_json_preflight_and_error_response_rotate_without_relogin(tmp_path, server, monkeypatch):
    agent = _space(tmp_path, 'user').agent
    origin = f'http://127.0.0.1:{server.server_port}'
    config = _config(origin)
    del config['body_encoding'], config['csrf_cookie']
    config['preflight'] = {'url': origin + '/form', 'json_path': ['token'], 'body_field': '_csrf'}
    ref, path = _issue_submitted_card(agent, origin + '/data', authentication='login', fields_values=_FIELDS,
                                     fields_spec=[{'name': name, 'label': name} for name in _FIELDS], auth_config=config)
    valid = []

    def serve(handler):
        server.request_paths.append(handler.path)
        if handler.path == '/form':
            handler._send(200, 'application/json', json.dumps({'token': _TOKEN}).encode())
        elif handler.path == '/login':
            body = json.loads(handler.rfile.read(int(handler.headers['Content-Length'])))
            valid.append(body == {'user': _FIELDS['username'], 'pass': _FIELDS['secret'], '_csrf': _TOKEN})
            handler._send(200, 'text/plain', b'', {'Set-Cookie': 'sid=' + _SESSION})
        elif server.request_paths.count('/data') == 1:
            valid.append(handler.headers.get('Cookie') == 'sid=' + _SESSION)
            handler._send(403, 'text/plain', _ROTATED.encode(), {'Set-Cookie': 'sid=' + _ROTATED})
        else:
            valid.append(handler.headers.get('Cookie') == 'sid=' + _ROTATED)
            handler._send(200, 'text/plain', b'allowed')

    monkeypatch.setattr(server.RequestHandlerClass, 'do_GET', serve)
    monkeypatch.setattr(server.RequestHandlerClass, 'do_POST', serve, raising=False)
    args = {'url': origin + '/data', 'credential_ref': ref}
    denied = _invoke_production_web_fetch(agent, args)
    assert not denied.ok and denied.error_code == 'PERMISSION_BLOCKED'
    assert _ROTATED not in str((denied, denied.output, denied.metadata, path.read_text()))
    assert _invoke_production_web_fetch(agent, args).ok
    assert valid == [True, True, True]
    assert server.request_paths == ['/form', '/login', '/data', '/data']
