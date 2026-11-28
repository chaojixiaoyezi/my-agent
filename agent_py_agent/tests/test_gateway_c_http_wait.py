"""真实临时C/凭据/HTTP pool与等待耐久；只连本测试127.0.0.1，不调用模型或日常服务。"""
from __future__ import annotations

import http.client
import json

from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
)


# LLM: 仅发给本fixture的真实回环端口；凭据取本次原G1内存值不打印、不复用真实配置，连接每次明确关闭。
# 函数用途: 通过完整dispatcher与原middleware请求临时HTTP，返回已读JSON。
def request(server, method, path, body=None, *, credential=True, headers=None):
    supplied = {'X-User-Id': 'alice', 'X-Channel': 'feishu'}
    if credential:
        supplied['X-Gateway-Token'] = server._local_client_credential
    supplied.update(headers or {})
    payload = None if body is None else json.dumps(body).encode()
    if payload is not None:
        supplied['Content-Type'] = 'application/json'
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=4)
    try:
        connection.request(method, path, payload, supplied)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def body(*, idempotent=True):
    metadata = {'channel_chat_type': 'private'}
    if idempotent:
        metadata['message_id'] = 'synthetic-http-message'
    return {'goal': '读取已有材料后说明结果', 'conversation_id': 'synthetic-http-private', 'metadata': metadata}


def test_count_zero_without_agent_keeps_original_control_none_contract(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / 'gateway'))
    server.start()
    try:
        status, missing = request(server, 'POST', '/control', {'command': '/status', 'conversation_id': 'test'})
        assert status == 500 and missing == {'error': 'server control service not initialized'}
    finally:
        server.stop()
