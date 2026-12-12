"""#89 原生文件/Vault 单元测试，以及不替换分派器的真实 HTTP 集成测试。"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import http.client
import json
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_py_agent.agent.gateway_parts.remote_push_service import (
    RemotePushError,
    authenticate_push,
    read_push_json,
    validate_push_payload,
)
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.tests.test_v13_w9_hunting import _select_echo_model


# LLM: 这是 F10 的单元输入 DTO，不替代生产分派器；HTTP 测试不使用它。
# 类用途: 固定调用字段以核查产品函数不修改调用身份。
@dataclass(frozen=True)
class UnitCall:
    action: str
    params: dict
    request_id: str
    owner_id: str
    subject_id: str
    context: object
    services: object
    owner_home: Path
    idempotency_key: str
    expected_revision: int | None
    clock: object


# LLM: 仅用于隔离未合入 W0 的事务端口；真实 native tokens 与 Vault 不替换。
# 类用途: 提供单元测试的回调原子性和脱敏回执验证。
class UnitStore:
    # LLM: 每次测试独立，不从真实家目录读取。
    # 函数用途: 初始化单元端口记录。
    def __init__(self):
        self.records, self.receipts, self.locks = {}, {}, {}

    # LLM: 返回副本，防止锁外修改绕过 mutate。
    # 函数用途: 读取单元记录。
    def get(self, collection, key):
        return copy.deepcopy(self.records.get(collection, {}).get(key))

    # LLM: 列表同样只读。
    # 函数用途: 列出单元记录。
    def list(self, collection):
        return copy.deepcopy(list(self.records.get(collection, {}).values()))

    # LLM: 与冻结端口相同，失败不写记录；receipt_view 只影响重放。
    # 函数用途: 执行单元事务。
    def transaction(self, collection, mutate, *, idempotency_key, params_digest, receipt_view=None):
        lock = self.locks.setdefault(collection, threading.RLock())
        with lock:
            key = (collection, idempotency_key)
            if key in self.receipts:
                digest, response = self.receipts[key]
                if digest != params_digest:
                    raise HostAPIError('IDEMPOTENCY_CONFLICT', 409)
                return copy.deepcopy(response)
            records = copy.deepcopy(self.records.get(collection, {}))
            result = mutate(records)
            self.records[collection] = records
            self.receipts[key] = (params_digest, copy.deepcopy(receipt_view(result) if receipt_view else result))
            return result




# LLM: 签名使用真实正文摘要；每次 nonce 独立，不用固定签名冒充 native 认证。
# 函数用途: 构造原生推送请求。
def _signed(secret, owner, now):
    raw = json.dumps({'target_owner': owner, 'instruction': 'synthetic event',
                      'idempotency_key': 'synthetic-push-one'}).encode()
    stamp, nonce = str(int(now)), 'unit-nonce-1234567890'
    signature = hmac.digest(secret.encode(), f'{stamp}.{nonce}.{hashlib.sha256(raw).hexdigest()}'.encode(), 'sha256').hex()
    return raw, {'X-Agent-Push-Token': secret, 'X-Agent-Timestamp': stamp,
                 'X-Agent-Nonce': nonce, 'X-Agent-Signature': signature}






















# LLM: 此夹具不替换 registry、Store、context 或响应，只启本机真实 Gateway 与 echo Agent。
# 函数用途: 提供端到端业务与原生推送入口。
@pytest.fixture
def native_http(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig
    root = tmp_path / 'native-home'
    monkeypatch.setenv('HOME', str(tmp_path / 'os-home'))
    monkeypatch.setenv('MY_AGENT_HOME', str(root))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=False,
        memory_path='memory.jsonl'), tmp_path / 'workspace')
    _select_echo_model(agent)
    agent.business_v13_providers = {}
    server = GatewayHTTPServer(0, gateway_paths_from_root(root / 'gateway'),
                              params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield server, agent
    finally:
        server.stop()


# LLM: 用真实客户端发送精确信封，不把测试身份字段放进 params。
# 函数用途: 调用本机 /client/business。
def _business(native_http, action, params, key=None, user='local-agent'):
    server, _ = native_http
    payload = {'action': action, 'request_id': 'wire-request-' + str(time.monotonic_ns()), 'params': params}
    if key:
        payload['idempotency_key'] = key
    headers = {'Content-Type': 'application/json', 'X-Gateway-Token': server._local_client_credential,
               'X-User-Id': user, 'X-Channel': 'chat' if user == 'local-agent' else 'feishu'}
    return _post(server, '/client/business', json.dumps(payload).encode(), headers)


# LLM: 连接生命周期只属于本次请求；不手写服务器回执。
# 函数用途: 发送真实本机 HTTP 并解析响应。
def _post(server, path, raw, headers):
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=20)
    try:
        connection.request('POST', path, raw, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


# LLM: 空间由真实 W1 创建，不能把单元 DTO 用于 HTTP 集成。
# 函数用途: 创建集成用空间并核验响应。
def _wire_space(native_http):
    status, body = _business(native_http, 'spaces.create', {'name': '收件箱联调'}, 'wire-space-key-0001')
    assert status == 200, body
    return body['data']['space_id']


# LLM: 真实链路必须 200 completed 且闭合信封；缺 W0/注册时测试应失败而不是 skip。
# 函数用途: 验证 issue 空参数样例及模板的实际 HTTP 入口。
def test_envelopes(native_http):
    _wire_space(native_http)
    for action in ('inbox.tokens.list', 'inbox.templates.list'):
        status, body = _business(native_http, action, {})
        assert status == 200, body
        assert body['state'] == 'completed' and body['error'] is None
        assert set(body) == {'request_id', 'operation_id', 'state', 'data', 'error',
                            'allowed_actions', 'warnings', 'effect_outcome'}
        assert body['data']['coverage'] in ('complete', 'partial', 'unknown')


# LLM: 令牌从真实业务端签发，再签真实 body 进原队列，最后查询使用事实并吊销。
# 函数用途: 验证 secret-once 与 /remote-agent/push 的完整原生往返。
def test_wire_mint_push_last_used_rotate_revoke(native_http):
    space_id = _wire_space(native_http)
    params = {'space_id': space_id, 'label': '真实入口测试'}
    key = 'wire-mint-token-key-0001'
    status, body = _business(native_http, 'inbox.tokens.mint', params, key)
    assert status == 200, body
    result = body['data']
    owner = 'local/main'
    raw, headers = _signed(result['secret'], owner, time.time())
    status, receipt = _post(native_http[0], '/remote-agent/push', raw, headers)
    assert status == 202, receipt
    assert receipt['target_owner'] == owner
    status, replay = _business(native_http, 'inbox.tokens.mint', params, key)
    assert status == 200 and replay['data']['secret'] == '<redacted>'
    assert result['secret'] not in json.dumps(replay)
    status, listed = _business(native_http, 'inbox.tokens.list', {})
    assert status == 200, listed
    token = next(row for row in listed['data']['items'] if row['fingerprint'] == result['token']['fingerprint'])
    assert token['last_used_at'] is not None
    status, rotated = _business(native_http, 'inbox.tokens.rotate',
        {'fingerprint': token['fingerprint'], 'grace_hours': 0}, 'wire-rotate-key-0001')
    assert status == 200, rotated
    status, revoked = _business(native_http, 'inbox.tokens.revoke',
        {'fingerprint': rotated['data']['token']['fingerprint']}, 'wire-revoke-key-0001')
    assert status == 200 and revoked['data']['token']['enabled'] is False
    raw, headers = _signed(rotated['data']['secret'], owner, time.time())
    status, refused = _post(native_http[0], '/remote-agent/push', raw, headers)
    assert (status, refused['error_code']) == (401, 'REMOTE_PUSH_TOKEN_INVALID')
    status, other = _business(native_http, 'inbox.tokens.list', {}, user='business-bob')
    assert status == 200 and other['data']['items'] == []
