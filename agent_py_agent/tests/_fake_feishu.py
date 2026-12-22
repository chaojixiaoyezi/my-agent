"""本机飞书替身：真实 HTTP 服务，按官方接口形状答复认证、发消息、加急和找人，并记下每次调用；不访问飞书。"""
from __future__ import annotations

import json
import threading
from collections import namedtuple
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

# app 是发请求的飞书应用，endpoint 是接口短名（auth、send、reply、urgent_phone、batch_get_id、user …）。
Call = namedtuple('Call', 'app endpoint method path query body')


class FakeFeishu:
    """apps 是应用凭据；people 是 {'union_id', 'mobile', 'email', 'open_ids': {app: open_id}} 的列表。

    script[endpoint] 是接下来几次调用的答复，用完后恢复正常答复；每项是 (HTTP 状态, JSON 正文)，
    或一个收到 Call 后返回它的函数；返回 None 表示断开连接、不给答复，返回 'usual' 表示照常答复。
    """

    def __init__(self, apps=None):
        self.apps = apps or {'cli_agent': 'agent-secret'}
        self.people, self.calls, self.script = [], [], {}
        self.messages, self.uuids = {}, {}
        self.base = ''
        self._lock = threading.Lock()

    def of(self, *endpoints):
        with self._lock:
            return [call for call in self.calls if call.endpoint in endpoints]

    # 一次加急调用 = (应用, 消息, 方式, 编号类型, 人)。
    def rings(self):
        return [(call.app, call.path.split('/')[-2], call.endpoint.removeprefix('urgent_'),
                 call.query['user_id_type'], tuple(call.body['user_id_list']))
                for call in self.of('urgent_app', 'urgent_sms', 'urgent_phone')]

    def answer(self, call):
        with self._lock:
            self.calls.append(call)
            scripted = self.script.get(call.endpoint)
            step = scripted.pop(0) if scripted else None
        answer = 'usual' if step is None else step(call) if callable(step) else step
        return self._usual(call) if answer == 'usual' else answer

    def _usual(self, call):
        if call.endpoint == 'auth':
            if self.apps.get(call.body['app_id']) != call.body['app_secret']:
                return 200, {'code': 10014, 'msg': 'app secret invalid'}
            return 200, {'code': 0, 'tenant_access_token': 't-' + call.body['app_id'], 'expire': 7200}
        if call.app not in self.apps:
            return 400, {'code': 99991663, 'msg': 'Invalid access token'}
        if call.endpoint in {'send', 'reply'}:
            return 200, {'code': 0, 'data': self._message(call)}
        if call.endpoint in {'files', 'images'}:
            return 200, {'code': 0, 'data': {call.endpoint.removesuffix('s') + '_key': 'uploaded'}}
        if call.endpoint.startswith('urgent_'):
            if self.messages.get(call.path.split('/')[-2]) != call.app:
                return 400, {'code': 230012, 'msg': 'the message was not sent by this bot'}
            return 200, {'code': 0, 'data': {'invalid_user_id_list': []}}
        if call.endpoint == 'batch_get_id':
            return 200, {'code': 0, 'data': {'user_list': [self._person_row(kind, value) for kind, values in (
                ('email', call.body.get('emails', [])), ('mobile', call.body.get('mobiles', []))) for value in values]}}
        if call.endpoint == 'user':
            person = next((row for row in self.people if row['open_ids'].get(call.app) == unquote(call.path.split('/')[-1])), None)
            if person is None:
                return 400, {'code': 99992361, 'msg': 'open_id cross app'}
            return 200, {'code': 0, 'data': {'user': {'union_id': person['union_id'], 'open_id': person['open_ids'][call.app]}}}
        return 404, {'code': 99991400, 'msg': 'unknown path'}

    # 同一应用同一 uuid 只产生一条消息，与飞书的一小时去重一致。
    def _message(self, call):
        with self._lock:
            key = (call.app, call.body.get('uuid') or f'no-uuid-{len(self.messages)}')
            message_id = self.uuids.setdefault(key, f'om_{len(self.uuids) + 1}')
            self.messages[message_id] = call.app
        return {'message_id': message_id, 'chat_id': 'oc_chat'}

    def _person_row(self, kind, value):
        person = next((row for row in self.people if row.get(kind, '').casefold() == value.casefold()), None)
        return {kind: value, **({'user_id': person['union_id']} if person else {})}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        url = urlsplit(self.path)
        path = url.path.removeprefix('/open-apis')
        raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        body = {} if self.headers.get('Content-Type', '').startswith('multipart/') else json.loads(raw or '{}')
        last = path.split('/')[-1]
        endpoint = ('auth' if path.startswith('/auth/') else 'send' if path == '/im/v1/messages'
                    else 'user' if path.startswith('/contact/v3/users/') and last != 'batch_get_id' else last)
        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        answer = self.server.feishu.answer(Call(token.removeprefix('t-'), endpoint, self.command, path,
                                                {key: values[0] for key, values in parse_qs(url.query).items()}, body))
        if answer is None:
            self.close_connection = True
            return
        status, payload = answer
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve


@contextmanager
def fake_feishu(monkeypatch, **options):
    from agent_py_agent.agent.adapter import feishu

    service = FakeFeishu(**options)
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    server.daemon_threads, server.feishu = True, service
    service.base = f'http://127.0.0.1:{server.server_port}/open-apis'
    monkeypatch.setattr(feishu, '_FEIHSU_API_BASE', service.base)
    feishu._TOKEN_REFRESHES.clear()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        feishu._TOKEN_REFRESHES.clear()
