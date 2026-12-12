"""R8-C2（P1-R8-02）原生业务线缆合同。

生产 business_client_for_agent → post_gateway_json → 真实临时 Gateway；原样回执交给 Python BusinessClient，
Node 参考 Web 经真实 fetch 访问同一回环 Gateway。只在 urllib 出口旁路记录离开客户端的字节，不替换生产运输；
Node 侧只补原认证头充当同源认证层。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from agent_py_agent.cli.chat_parts.tui_background_agents import TuiBackgroundAgents
from agent_py_agent.cli.space_commands import (
    BusinessClient,
    BusinessCommandSession,
    PreparedBusinessCall,
    business_client_for_agent,
    consume_business_command,
)

from agent_py_agent.agent.gateway_parts.client_credentials import gateway_client_credentials
from agent_py_agent.agent.gateway_parts.owner_conversation_store import owner_conversation_store
from agent_py_agent.agent.plugin_host.contracts import DomainResult
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli import chat_client_context
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent, post_gateway_json
from agent_py_agent.tests.test_business_v12_background_scheduling import refresh_projections

APP = Path(__file__).resolve().parents[1] / 'static/business_space_ui/app.js'
ALICE = OwnerIdentity.provider_user('feishu', 'business-alice')
GROUP = OwnerIdentity.provider_group('feishu', 'business-group')
MAIN = OwnerIdentity.local_main()
LOST = '结果丢失'
RECEIPT_FIELDS = ['allowed_actions', 'data', 'effect_outcome', 'error', 'operation_id', 'request_id', 'state', 'warnings']


class MainOwnerPort:
    """local/main 组合根注入的 W2 端口；回执仍由真实 execute_business 据 DomainResult(202) 生成。"""

    def __init__(self):
        self.keys = []

    def execute(self, action, params, *, actor, context, expected_revision=None, idempotency_key=''):
        self.keys.append(idempotency_key)
        if params['text'] == LOST:
            raise OSError('dispatch outcome lost after hand-off')
        return DomainResult(202, {'request_id': 'domain-' + idempotency_key, 'operation_id': 'op-' + idempotency_key,
                                  'target_thread_id': params['agent_id']})


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'gateway-home'))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=False,
                                    memory_path='memory.jsonl'), tmp_path / 'workspace')
    agent.business_background = MainOwnerPort()
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
                               params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield SimpleNamespace(server=server, agent=agent, port=server.server.server_address[1], tmp=tmp_path)
    finally:
        server.stop()


@pytest.fixture
def wire(monkeypatch):
    """原样转发到真实 Gateway，只记录生产 urlopen 送出的路径、头和正文。"""
    sent = []
    forward = chat_client_context.urllib.request.urlopen

    def record(request, *args, **kwargs):
        sent.append({'path': urlsplit(request.full_url).path,
                     'headers': {key.lower(): value for key, value in request.header_items()},
                     'body': json.loads(request.data) if request.data else None})
        return forward(request, *args, **kwargs)

    monkeypatch.setattr(chat_client_context.urllib.request, 'urlopen', record)
    return sent


def thin_client(gateway, identity, *, port=None, token=''):
    """与 TUI 相同的薄客户端：凭据取宿主数据根的本机凭据，身份只来自 owner_identity。"""
    return GatewayChatClientAgent(SimpleNamespace(), SimpleNamespace(gateway_port=port or gateway.port,
                                  gateway_auth_token=token), gateway.tmp, [gateway.tmp],
                                  SimpleNamespace(root=gateway.agent.home_paths.root), owner_identity=identity)


def closed_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def run_node(gateway, script, *, identity=ALICE, **fixtures):
    node = shutil.which('node')
    assert node, '线缆合同必须由 Node 执行前端协议断言'
    auth = chat_client_context._gateway_headers(identity, credentials=gateway_client_credentials(thin_client(gateway, identity)))
    prelude = (f'const ui = require({json.dumps(str(APP))});\n'
               "const assert = require('node:assert/strict');\n"
               'const GATEWAY = process.env.R8_GATEWAY_URL, AUTH = JSON.parse(process.env.R8_GATEWAY_HEADERS);\n'
               'const live = (path, options) => fetch(GATEWAY + path, {...options, headers: {...options.headers, ...AUTH}});\n'
               f'const FIELDS = {json.dumps(RECEIPT_FIELDS)};\n')
    constants = ''.join(f'const {name} = {json.dumps(value, ensure_ascii=False)};\n' for name, value in fixtures.items())
    source = (prelude + constants + '(async () => {\n' + script
              + '\n})().then(() => process.exit(0), error => { console.error(error); process.exit(1); });\n')
    result = subprocess.run([node, '-e', source], capture_output=True, text=True, timeout=60,
                            env={**os.environ, 'R8_GATEWAY_URL': f'http://127.0.0.1:{gateway.port}',
                                 'R8_GATEWAY_HEADERS': json.dumps(auth)})
    assert result.returncode == 0, result.stdout + result.stderr


def command(session, raw, **body):
    return consume_business_command(raw + (' ' + json.dumps(body, ensure_ascii=False) if body else ''), session=session)










def test_node_consumes_real_200_202_and_error_envelopes(gateway):
    run_node(gateway, r'''
 const api = new ui.BusinessClient(live);
 const listed = await api.call('spaces.list', {});
 assert.deepEqual(Object.keys(listed).sort(), FIELDS, '回执原样返回，没有 ok 字段');
 assert.equal(listed.state, 'completed'); assert.equal(listed.error, null); assert.equal(listed.effect_outcome, 'none');
 const created = await api.call('spaces.create', {name: 'Node 空间'}, {mutating: true});
 assert.equal(created.state, 'completed'); assert.equal(created.effect_outcome, 'committed');
 const rejected = async (promise, status, code) => {
   const error = await promise.then(() => null, e => e);
   assert.ok(error, code + ' 被当成功'); assert.equal(error.status, status); assert.ok(error.message.includes(code)); assert.ok(error.message.includes('not_started')); assert.ok(error.message.includes('请'));
   assert.deepEqual(Object.keys(error.body).sort(), FIELDS, 'HTTP 错误正文仍可读');
   assert.equal(error.body.state, 'failed'); assert.equal(error.body.error.code, code);
   assert.equal(error.body.effect_outcome, 'not_started');
 };
 await rejected(api.call('spaces.list', {owner_id: 'business-bob'}), 400, 'INVALID_SCHEMA');
 await rejected(api.call('approvals.decide', {approval_id: 'wire-approval', decision: 'approved', response_ticket: 'wire-ticket'},
   {mutating: true, expected_revision: 0}), 403, 'CAPABILITY_DENIED');
 await rejected(api.call('spaces.update', {space_id: created.data.space_id, name: '改名'}, {mutating: true, expected_revision: 99}),
   409, 'REVISION_CONFLICT');
 const forged = new ui.BusinessClient((path, options) => fetch(GATEWAY + path,
   {...options, headers: {...options.headers, ...AUTH, 'X-Gateway-Token': 'not-the-gateway-credential'}}));
 const denied = await forged.call('spaces.list', {}).then(() => null, e => e);
 assert.equal(denied.status, 403);
 assert.deepEqual(Object.keys(denied.body).sort(), FIELDS);
 assert.equal(denied.body.state, 'failed'); assert.equal(denied.body.effect_outcome, 'not_started');
 assert.equal(denied.body.error.code, 'LOCAL_CREDENTIAL_REQUIRED'); assert.equal(denied.body.error.retryable, false);
 const facts = Object.fromEntries(denied.body.error.details.map(row => [row.key, row.value]));
 assert.equal(facts.reason, 'business_transport_authentication_rejected');
 assert.equal(facts.retry_same_request, false); assert.ok(facts.next_action);
''')
    run_node(gateway, r'''
 const api = new ui.BusinessClient(live);
 const accepted = await api.call('background_agents.messages.send', {agent_id: 'wire-agent', text: '原样受理', input_kind: 'message'},
   {mutating: true});
 assert.deepEqual(Object.keys(accepted).sort(), FIELDS);
 assert.equal(accepted.state, 'accepted'); assert.equal(accepted.effect_outcome, 'running'); assert.equal(accepted.error, null);
 assert.equal(accepted.operation_id, accepted.data.operation_id);
 const params = {agent_id: 'wire-agent', text: LOST, input_kind: 'message'};
 const first = api.prepare('background_agents.messages.send', params, {mutating: true});
 const unknown = await api.send(first).then(() => null, e => e);
 assert.equal(unknown.status, 503); assert.ok(unknown.message.includes('未确认'));
 assert.equal(unknown.body.error.code, 'OUTCOME_UNKNOWN'); assert.equal(unknown.body.effect_outcome, 'unknown');
 assert.equal(api.prepare('background_agents.messages.send', params, {mutating: true}), first, '未知结果只复用原准备对象');
''', identity=MAIN, LOST=LOST)
