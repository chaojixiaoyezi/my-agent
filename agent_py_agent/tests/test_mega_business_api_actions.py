"""统一入口实际调用原W1存储；跨波缺失服务不视为集成完成。"""
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest


@pytest.fixture
def host(tmp_path):
    return SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path / "alice", owner_id="local/user/alice",
        config_dir=tmp_path / "alice" / "config"),
        config=SimpleNamespace(business_spaces_enabled=True))




















@pytest.fixture
def native_http(tmp_path):
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    root = tmp_path / 'native-home'
    base = SimpleNamespace(home_paths=home_paths(root), config=AgentConfig())
    server = GatewayHTTPServer(0, gateway_paths_from_root(root / 'gateway'), params=GatewayHTTPServerParams(agent=base))
    server.start()
    try:
        yield server, base
    finally:
        server.stop()


def native_request(native_http, method, path, data=None, *, user='business-alice', headers=None, raw=None):
    import http.client
    import json
    server, _ = native_http
    conn = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=10)
    request_headers = {'X-Gateway-Token': server._local_client_credential, 'X-User-Id': user,
        'X-Channel': 'feishu', 'Content-Type': 'application/json', **(headers or {})}
    body = raw if raw is not None else json.dumps(data).encode() if data is not None else None
    try:
        conn.request(method, path, body, request_headers)
        response = conn.getresponse()
        content = response.read()
        return response.status, dict(response.getheaders()), content
    finally:
        conn.close()










@pytest.fixture
def background_http(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'background-home'))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=False,
        memory_path='memory.jsonl'), tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield server, agent
    finally:
        server.stop()


def background_call(server, action, params=None, *, user='business-alice', **extra):
    import json
    if 'idempotency_key' in extra:
        extra['idempotency_key'] = 'background-wire-' + extra['idempotency_key']
    status, _, raw = native_request(server, 'POST', '/client/business', {
        'action': action, 'request_id': 'native-' + action, 'params': params or {}, **extra}, user=user)
    return status, json.loads(raw)


# 冷 scope 的 background_agents.get 只等首个视图发布 READ_VIEW_FIRST_WAIT_SECONDS（每次重读服务端都再等一轮），
# 未发布时回可重试、未执行的 503 READ_VIEW_INITIALIZING；负载高的 CI 上首个构建常超过这一窗口。
# 按该协议重读，直到返回其它结果或超过此上限，最终结果仍由调用方照常断言。
_FIRST_PUBLISH_DEADLINE_SECONDS = 10.0


def published_background_get(server, agent_id, *, user='business-alice'):
    deadline = time.monotonic() + _FIRST_PUBLISH_DEADLINE_SECONDS
    while True:
        status, response = background_call(server, 'background_agents.get', {'agent_id': agent_id}, user=user)
        initializing = status == 503 and response['error']['code'] == 'READ_VIEW_INITIALIZING'
        if not initializing or time.monotonic() >= deadline:
            return status, response


def create_background(server, *, user='business-alice'):
    status, space = background_call(server, 'spaces.create', {'name': '后台空间'},
        user=user, idempotency_key='wire-space')
    assert status == 200, space
    params = {'space_id': space['data']['space_id'], 'name': '原后台身份'}
    status, result = background_call(server, 'background_agents.create', params,
        user=user, idempotency_key='wire-background')
    assert status == 200, result
    return params, result['data']['agent']




def test_native_background_owner_a_b_and_cached_actor_are_not_shared(background_http):
    _, alice = create_background(background_http)
    _, bob = create_background(background_http, user='business-bob')
    assert alice['agent_id'] != bob['agent_id']
    status, response = background_call(background_http, 'background_agents.get',
        {'agent_id': alice['agent_id']}, user='business-bob')
    assert status == 404, response
    assert '原后台身份' not in str(response)
    assert published_background_get(background_http, alice['agent_id'])[0] == 200
    assert published_background_get(background_http, bob['agent_id'], user='business-bob')[0] == 200


def test_native_background_update_lifecycle_and_controller_use_original_methods(background_http):
    _, agent = create_background(background_http)
    identifier = agent['agent_id']
    status, updated = background_call(background_http, 'background_agents.update',
        {'agent_id': identifier, 'name': '新名字'}, expected_revision=agent['revision'], idempotency_key='wire-update')
    assert status == 200, updated
    revision = updated['data']['agent']['revision']
    for action, expected in [('suspend', 'suspended'), ('resume', 'available'),
                             ('retire', 'retired'), ('restore', 'available')]:
        params = {'agent_id': identifier, **({'disposition': 'drain'} if action == 'retire' else {})}
        status, result = background_call(background_http, 'background_agents.' + action, params,
            expected_revision=revision, idempotency_key='wire-' + action)
        assert status == 200, result
        assert result['data']['agent']['identity_state'] == expected
        revision = result['data']['agent']['revision']
    status, controller = background_call(background_http, 'controllers.ensure', idempotency_key='wire-controller')
    assert status == 200, controller
    status, fetched = background_call(background_http, 'controllers.get')
    assert status == 200 and fetched['data']['thread_id'] == controller['data']['thread_id']
    assert fetched['data']['available'] is True










def observed_native_task(native, *, user='business-alice'):
    """经真实HTTP提交普通任务，后续观察不替换任何领域/流生产者。"""
    from agent_py_agent.tests.test_business_v12_background_scheduling import refresh_projections

    params, agent = create_background(native, user=user)
    status, assigned = background_call(native, 'tasks.assign', {'agent_id': agent['agent_id'],
        'space_id': params['space_id'], 'instruction': '原生产任务'}, user=user, idempotency_key='observe-task')
    assert status == 200, assigned
    [services] = [item for item in native[0]._business_services.values() if item.owner_id.endswith('/' + user)]
    refresh_projections(native[1], store=services.host.conversation_store)
    return services, services.host.conversation_store.session_tasks.require(assigned['data']['task_id'])


def seed_observed_runtime(services, task):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    runtime = RuntimeRepository(runtime_db_path(services.owner_home))
    run = runtime.record_run_creation(owner_id=services.owner_id, run_id='observed-' + task.task_id,
        thread_id=task.target_thread_id, task_run_metadata={'business_context': task.metadata.get('business_context'),
            'session_task_ref': task.task_id})
    return runtime, run


def open_native_observation(native, request, *, headers=None):
    import http.client
    import json

    server, _ = native
    conn = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=20)
    conn.request('POST', '/client/business/stream', json.dumps(request).encode(), {
        'X-Gateway-Token': server._local_client_credential, 'X-User-Id': 'business-alice',
        'X-Channel': 'feishu', 'Content-Type': 'application/json', **(headers or {})})
    return conn, conn.getresponse()


def test_observation_native_task_list_detail_owner_and_missing_db(background_http):
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    services, task = observed_native_task(background_http)
    db = runtime_db_path(services.owner_home)
    assert not db.exists()
    status, listed = background_call(background_http, 'tasks.list')
    assert status == 200, listed
    assert [item['task_id'] for item in listed['data']['items']] == [task.task_id]
    status, detail = background_call(background_http, 'tasks.get', {'task_id': task.task_id})
    assert status == 200, detail
    assert detail['data']['workflow_ref'] is None
    assert detail['data']['assignments'][0]['task_id'] == task.task_id
    assert not db.exists(), '只读观察不得创建缺失运行库'
    bob, bob_task = observed_native_task(background_http, user='business-bob')
    status, foreign = background_call(background_http, 'tasks.get', {'task_id': bob_task.task_id})
    assert status == 404, foreign
    assert bob_task.task_id not in str(background_call(background_http, 'tasks.list')[1]['data'])
    assert services.projection is services.observation
    assert services.observation is not bob.observation
    assert services.observation.store is services.host.conversation_store
    assert services.observation.runtime.db_path == db
    assert services.observation.runtime.read_only and not services.observation.runtime.existing_only


def test_observation_native_stream_decodes_once_and_reconnects(background_http):
    import json

    services, task = observed_native_task(background_http)
    runtime, run = seed_observed_runtime(services, task)

    def append():
        return runtime.append_event(event_type='attempt.progress', attempt_id=run['attempt_id'],
            agent_run_id=run['agent_run_id'], task_run_id=run['task_run_id'])

    event = append()
    cursor = None
    for expected in (event, None):
        if expected is None:
            expected = append()
        conn, response = open_native_observation(background_http, {'request_id': 'observe-native', 'filter': {},
            **({'cursor': cursor} if cursor else {})})
        try:
            assert response.status == 200, response.read()
            assert response.getheader('Content-Type').startswith('application/x-ndjson')
            snapshot = json.loads(response.readline())
            assert isinstance(snapshot, dict) and snapshot['stream_item'] == 'snapshot'
            assert snapshot['payload']['tasks'][0]['task_id'] == task.task_id
            for _ in range(8):
                frame = json.loads(response.readline())
                assert isinstance(frame, dict)
                if frame['event_id'] == expected['event_id']:
                    break
            else:
                pytest.fail('真实运行事件没有从原生HTTP流读回')
            assert frame['run_id'] == 'observed-' + task.task_id and frame['attempt_id'] == run['attempt_id']
            cursor = frame['cursor']
        finally:
            response.close()
            conn.close()
    assert services.host.conversation_store.session_tasks.require(task.task_id).status == task.status


@pytest.mark.parametrize('extra,headers,status', [
    ({'forged_owner': 'other'}, {}, 400),
    ({}, {'Origin': 'https://other.invalid'}, 403),
    ({}, {'X-Gateway-Token': ''}, 403),
])
def test_observation_native_stream_keeps_closed_schema_and_auth(background_http, extra, headers, status):
    conn, response = open_native_observation(background_http,
        {'request_id': 'observe-denied', 'filter': {}, **extra}, headers=headers)
    try:
        assert response.status == status
    finally:
        response.close()
        conn.close()
















def test_business_input_rejection_returns_correct_nested_path_on_wire(background_http):
    status, result = background_call(background_http, 'tasks.list', {'include_completed': 'true'})
    assert status == 400 and result['effect_outcome'] == 'not_started', result
    details = {row['key']: row['value'] for row in result['error']['details']}
    assert details['field_path'] == '$.params.include_completed'
    assert details['suggested_path'] == '$.params.filter.include_completed'
    assert details['actual_type'] == 'string' and details['expected_type'] == 'boolean'
    assert 'true' in details['next_action']
    status, result = background_call(background_http, 'tasks.list', {'filter': {'include_completed': True}})
    assert status == 200 and result['state'] == 'completed', result
