"""W13生产入口合同；不把静态schema/替身当成跨片验收。"""
import pytest

from agent_py_agent.agent.plugin_host import composition
from agent_py_agent.agent.plugin_host.authorization import _requires_execution
from agent_py_agent.agent.plugin_host.contracts import Call, HostDomainPorts
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    UNREADY_BUSINESS_ACTIONS,
    production_call,
)
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    production_host as production_host,
)


def test_business_stream_is_transport_only_and_legacy_tasks_unchanged():
    from agent_py_agent.agent.plugin_host.action_specs import action_spec
    assert composition.domain_name("business.events.stream") == "business"
    assert action_spec("business.events.stream").mode == "stream"
    assert composition.domain_name("tasks.list") == "observations"
    assert action_spec("tasks.list").capabilities == {"tasks.read"}




def business_heartbeat():
    return {'stream_item': 'heartbeat', 'event_id': 'event-one', 'cursor': 'opaque-cursor',
        'event_type': 'heartbeat', 'occurred_at': '2026-11-01T12:00:00Z', 'node': None,
        'space_id': None, 'task_id': None, 'run_id': None, 'attempt_id': None, 'operation_id': None,
        'payload': {'server_time': '2026-11-01T12:00:00Z'}, 'coverage': 'unknown'}


def test_business_typed_event_uses_original_bounded_sse_pump(monkeypatch):
    """运输叶子替身；W14真人scope/续传联测仍须独立验收。"""
    from types import SimpleNamespace

    from agent_py_agent.agent.plugin_host import http_transport as transport
    event = business_heartbeat()
    monkeypatch.setattr(transport, 'stream_events', lambda *args: (row for row in [event]))
    authorized = SimpleNamespace(call=SimpleNamespace(action='business.events.stream'))
    session = transport.StreamSession(authorized, HostDomainPorts())
    session.ready.set()
    session.produce()
    assert session.events.get_nowait() == ('business', event)
    assert session.events.get_nowait() is None
    assert session.events.maxsize == 8
    assert (transport.STREAM_MAX_COUNT, transport.INSTALL_STREAM_MAX_COUNT, transport.HEARTBEAT_SECONDS) == (16, 2, 15)


def test_business_approval_normalization_is_reissued_by_original_issuer(production_host):
    import json
    from dataclasses import replace

    from agent_py_agent.agent.plugin_host import authorization
    from agent_py_agent.agent.plugin_host.contracts import decode_call
    from agent_py_agent.agent.plugin_host.errors import HostAPIError
    server, token, *_ = production_host
    issuer = server.plugin_host.composition.issuer
    original = issuer.authorize(issuer.ingress(token), decode_call(json.dumps({'schema': 'plugin_host_call.v2',
        'action': 'business.approvals.decide', 'payload': {'approval_id': 'approval-one', 'decision': 'approved',
            'expected_revision': 1, 'response_ticket': 'opaque-ticket'}, 'idempotency_key': 'business-approval-key'}).encode()))
    normalize = getattr(authorization, 'canonical_business_approval', None)
    assert callable(normalize)
    canonical = normalize(original)
    authorization.revalidate_call(canonical)
    assert canonical is not original and canonical.call.action == 'interactions.approvals.respond'
    assert canonical.call.payload['interaction_id'] == 'approval-one'
    assert canonical.effective_owner == original.effective_owner
    with pytest.raises(HostAPIError):
        normalize(replace(original))








def plugin_observation_task(production_host, *, user=None):
    """原安装/grant/issuer及HTTP创建空间，任务和运行事件只准备在原规范库。"""
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.business_contracts import (
        BusinessContextIntent,
        BusinessExecutionContext,
    )
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner

    server, _, owner, *_ = production_host
    if server.agent is None:
        server.agent = SimpleNamespace(config=AgentConfig(),
            home_paths=home_paths_with_owner(home_paths(owner.root), owner))
    backend = composition.business_port(server.plugin_host.composition.ports)
    before = set(backend._services)
    space = production_call(production_host, 'business.spaces.create', {'name': '观察空间'},
        user=user, key='observation-space-' + (user or 'main'))
    [services] = [value for key, value in backend._services.items() if key not in before]
    store = services.host.conversation_store
    source = store.threads.require(production_call(production_host, 'conversations.threads.create',
        {'title': '原安装来源'}, user=user, key='observation-source-thread', status=201)['thread_id'])
    target = store.threads.require(production_call(production_host, 'conversations.threads.create',
        {'title': '原安装目标'}, user=user, key='observation-target-thread', status=201)['thread_id'])
    intent = BusinessContextIntent(services.owner_id, space['space_id'], None, None)
    task = store.session_tasks.create(SessionTaskDraft(source.thread_id, target.thread_id, '插件原任务'),
        business_context_intent=intent, business_context_factory=lambda tid: BusinessExecutionContext(
            services.owner_id, space['space_id'], None, tid, 0, None, (), (), 'business-context.v1'))
    return services, task


def open_plugin_observation(production_host, *, cursor=None):
    import http.client
    import json

    server, token, *_ = production_host
    conn = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=20)
    conn.request('POST', '/plugin-host/v2/stream', json.dumps({'schema': 'plugin_host_call.v2',
        'action': 'business.events.stream', 'payload': {'request_id': 'plugin-observation', 'filter': {},
            **({'cursor': cursor} if cursor else {})}}).encode(),
        {'Content-Type': 'application/json', 'X-Plugin-Host-Token': token})
    return conn, conn.getresponse()


def read_business_sse(response):
    import json

    name, data = None, None
    for _ in range(32):
        line = response.readline()
        if not line:
            return None, None
        if line.startswith(b'event: '):
            name = line[7:].strip().decode()
        if line.startswith(b'data: '):
            data = json.loads(line[6:])
        if line == b'\n' and name is not None:
            return name, data
    pytest.fail('没有读到完整有界SSE帧')


def test_observation_plugin_query_uses_owner_service_and_null_workflow(production_host):
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    services, task = plugin_observation_task(production_host)
    db = runtime_db_path(services.owner_home)
    assert not db.exists()
    listed = production_call(production_host, 'business.tasks.list')
    assert [row['task_id'] for row in listed['items']] == [task.task_id]
    detail = production_call(production_host, 'business.tasks.get', {'task_id': task.task_id})
    assert detail['workflow_ref'] is None and detail['assignments'][0]['task_id'] == task.task_id
    assert not db.exists()
    production_call(production_host, 'users.local.create', {'user_id': 'alice'}, key='observe-create-alice', status=201)
    alice, alice_task = plugin_observation_task(production_host, user='alice')
    assert alice.observation is not services.observation
    assert [row['task_id'] for row in production_call(production_host, 'business.tasks.list', user='alice')['items']] == [alice_task.task_id]
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request
    status, denied = http_request(production_host[0], production_host[1], {'schema': 'plugin_host_call.v2',
        'action': 'business.tasks.get', 'as_user': {'user_id': 'alice'}, 'payload': {'task_id': task.task_id}})
    assert status == 404 and denied['error']['code'] == 'OBSERVATION_NOT_FOUND'




# LLM: 探针只记录本安装的真实流；前一测试已关闭流仍走原撤权门，不能把其正常401混进本次锁竞争断言。
# 函数用途: 在真实WAL短写锁下验证当前订阅交付snapshot，保留鉴权与SQLite异常断言。
def test_observation_plugin_sse_survives_short_runtime_write_lock(production_host, monkeypatch):
    """在200头之后制造真实WAL独占窗口，仍须交付原snapshot，不能静默EOF。"""
    import threading
    import traceback
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.plugin_host.http_transport import StreamSession
    from agent_py_agent.tests.test_mega_business_api_actions import seed_observed_runtime

    services, task = plugin_observation_task(production_host)
    runtime, run = seed_observed_runtime(services, task)
    locked, reading, release = threading.Event(), threading.Event(), threading.Event()
    original_connect = runtime._runtime_connect
    original_revalidate = StreamSession._revalidate_stream
    issuer = production_host[0].plugin_host.composition.issuer
    checks, faults, published = 0, [], []

    def writer_connect():
        conn = original_connect()
        try:
            assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
            conn.execute('PRAGMA locking_mode=EXCLUSIVE')
            conn.execute('BEGIN EXCLUSIVE')
            locked.set()
            assert reading.wait(5), 'SSE没有进入锁竞争读入口'
            # 被测的是零等待与短竞争的差别：读入口到达后保留100ms物理锁，
            # 不是用sleep猜测请求何时完成；finally另有显式释放与线程回收。
            release.wait(0.1)
            return conn
        except BaseException:
            conn.close()
            raise

    with ThreadPoolExecutor(max_workers=1) as pool:
        # LLM: 跨测试残留流仍执行原重验并传播拒绝，不计入当前安装的屏障、次数或faults。
        # 函数用途: 将写锁探针绑定到本次真实宿主，避免全局类patch串入旧订阅。
        def revalidate(session):
            nonlocal checks
            if session.authorized.binding.source._issuer is not issuer:
                return original_revalidate(session)
            checks += 1
            if checks == 2:
                published.append(pool.submit(runtime.append_event, event_type='attempt.progress',
                    attempt_id=run['attempt_id'], agent_run_id=run['agent_run_id'], task_run_id=run['task_run_id']))
                assert locked.wait(5), '写者没有取得真实SQLite锁'
                reading.set()
            try:
                return original_revalidate(session)
            except Exception as error:
                faults.append((type(error).__name__, getattr(error, 'sqlite_errorcode', None), traceback.format_exc()))
                raise

        monkeypatch.setattr(runtime, '_runtime_connect', writer_connect)
        monkeypatch.setattr(StreamSession, '_revalidate_stream', revalidate)
        conn, response = open_plugin_observation(production_host)
        try:
            assert response.status == 200, response.read()
            name, frame = read_business_sse(response)
            assert name == 'business' and isinstance(frame, dict), '\n'.join(fault[2] for fault in faults)
            assert frame['stream_item'] == 'snapshot'
            assert [row['task_id'] for row in frame['payload']['tasks']] == [task.task_id]
            assert checks >= 2 and locked.is_set() and reading.is_set()
            assert not faults
            assert published[0].result(timeout=5)['attempt_id'] == run['attempt_id']
        finally:
            release.set()
            response.close()
            conn.close()


def test_observation_runtime_reader_wait_budget_preserves_read_only_and_c_short_writes(production_host):
    import sqlite3

    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.tests.test_mega_business_api_actions import seed_observed_runtime

    services, task = plugin_observation_task(production_host)
    runtime, _ = seed_observed_runtime(services, task)
    with services.observation.runtime._runtime_connection() as conn:
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 30000
        with pytest.raises(sqlite3.OperationalError) as denied:
            conn.execute("INSERT INTO metadata(key,value) VALUES ('observation-write','forbidden')")
        assert denied.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
    # 观察读口的等待不能扩散到C现存库短提交，也不能把缺库创建成空事实源。
    coordinator = RuntimeRepository(runtime.db_path, existing_only=True)
    with coordinator._runtime_connection() as conn:
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 0
    missing = runtime.db_path.parent / 'missing-observation-runtime.db'
    reader = RuntimeRepository(missing, read_only=True)
    with pytest.raises(ProjectionReadUnavailableError) as unavailable:
        with reader._runtime_connection():
            pytest.fail('只读连接不应创建缺库')
    assert isinstance(unavailable.value.__cause__, FileNotFoundError)
    assert 'effect_outcome=not_started' in str(unavailable.value)
    assert not missing.exists()
    assert not any(missing.with_name(missing.name + suffix).exists()
                   for suffix in ('-wal', '-shm', '-journal', '.generation.lock'))


def scoped_authorized(host, action, payload=None, *, user=None, key=None):
    import json

    from agent_py_agent.agent.plugin_host.contracts import decode_call

    request = {'schema': 'plugin_host_call.v2', 'action': action, 'payload': payload or {}}
    if user:
        request['as_user'] = {'user_id': user}
    if key:
        request['idempotency_key'] = key
    issuer = host[0].plugin_host.composition.issuer
    return issuer.authorize(issuer.ingress(host[1]), decode_call(json.dumps(request).encode()))








def test_scope_plugin_actor_is_original_and_factory_read_discovery_creates_no_thread(production_host):
    from agent_py_agent.agent.plugin_host.authorization import revalidate_call
    from agent_py_agent.agent.plugin_host.errors import HostAPIError

    services, _ = plugin_observation_task(production_host)
    authorized = scoped_authorized(production_host, 'business.background_agents.list')
    backend = composition.business_port(production_host[0].plugin_host.composition.ports)
    context, _ = backend.context(authorized)
    assert context.actor is authorized
    revalidate_call(context.actor)
    assert callable(context.actor_factory)
    before = services.host.conversation_store.threads.list_report(limit=0)
    with pytest.raises(HostAPIError) as denied:
        backend.call(authorized)
    assert denied.value.status == 404
    assert services.host.conversation_store.threads.list_report(limit=0) == before


@pytest.mark.parametrize('user', [None, 'alice'], ids=['main', 'alice'])
def test_scope_plugin_background_create_replay_and_controller_keep_validated_provenance(production_host, user):
    if user:
        production_call(production_host, 'users.local.create', {'user_id': user}, key='actor-create-' + user, status=201)
    services, task = plugin_observation_task(production_host, user=user)
    space = task.metadata['business_context']['space_id']
    params = {'space_id': space, 'name': '插件合法身份'}
    first = production_call(production_host, 'business.background_agents.create', params,
        user=user, key='plugin-scope-background-create')
    before_replay = services.host.conversation_store.threads.list_report(limit=0)
    replay = production_call(production_host, 'business.background_agents.create', params,
        user=user, key='plugin-scope-background-create')
    assert first == replay
    assert services.host.conversation_store.threads.list_report(limit=0) == before_replay
    agent = production_call(production_host, 'business.background_agents.get',
        {'agent_id': first['agent']['agent_id']}, user=user)
    assert agent['agent']['name'] == params['name']
    controller = production_call(production_host, 'business.controllers.ensure', user=user, key='plugin-scope-controller')
    assert production_call(production_host, 'business.controllers.get', user=user)['thread_id'] == controller['thread_id']
    authorized = scoped_authorized(production_host, 'business.background_agents.get',
        {'agent_id': first['agent']['agent_id']}, user=user)
    backend = composition.business_port(production_host[0].plugin_host.composition.ports)
    context, _ = backend.context(authorized)
    actor = context.actor_factory('background_agents.get')
    for tid in (first['agent']['thread_id'], controller['thread_id'], actor.source_thread_id):
        row = services.host.conversation_store.threads.require(tid)
        assert row.owner_id == services.owner_id and row.owner_home == str(services.owner_home)
        assert row.metadata['plugin_host_v2']['installation_ref'] == authorized.binding.installation_ref
    assert actor.owner_id == services.owner_id and actor.channel == 'plugin'
    assert actor.conversation_id == authorized.binding.installation_ref
    assert context.actor is authorized






def revoke_business_installation(host):
    from dataclasses import replace

    from agent_py_agent.agent.plugin_activation import PluginActivationRequest
    from agent_py_agent.agent.plugin_install_store import PluginInstallStore

    store = PluginInstallStore(host[2])
    entry = next(row for row in store.snapshot() if row.installation_ref == host[3].installation_ref)
    store.change_activation(PluginActivationRequest('revoke-business-test', entry.revision,
        replace(entry.activation, phase='revoked')))


@pytest.mark.parametrize('stage', ['before', 'final-response', 'origin-creation', 'stream-event'])
def test_scope_live_revocation_stops_disclosure_and_origin_effect(production_host, monkeypatch, stage):
    from agent_py_agent.agent.plugin_host.errors import HostAPIError

    services, task = plugin_observation_task(production_host)
    backend = composition.business_port(production_host[0].plugin_host.composition.ports)
    store = services.host.conversation_store
    if stage == 'stream-event':
        authorized = scoped_authorized(production_host, 'business.events.stream',
            {'request_id': 'revoke-stream', 'filter': {}})
        iterator = backend.stream(authorized)
        try:
            assert next(iterator)['stream_item'] == 'snapshot'
            revoke_business_installation(production_host)
            with pytest.raises(HostAPIError):
                next(iterator)
        finally:
            iterator.close()
        return
    if stage == 'origin-creation':
        authorized = scoped_authorized(production_host, 'business.background_agents.create',
            {'space_id': task.metadata['business_context']['space_id'], 'name': '不得创建'}, key='revoked-origin-create')
        original = backend.conversation.new_thread

        def revoke_during_creation(*args, **kwargs):
            value = original(*args, **kwargs)
            revoke_business_installation(production_host)
            return value

        monkeypatch.setattr(backend.conversation, 'new_thread', revoke_during_creation)
    else:
        authorized = scoped_authorized(production_host, 'business.tasks.get', {'task_id': task.task_id})
        if stage == 'before':
            revoke_business_installation(production_host)
        else:
            original = services.invoke

            def revoke_after_read(*args, **kwargs):
                value = original(*args, **kwargs)
                revoke_business_installation(production_host)
                return value

            monkeypatch.setattr(services, 'invoke', revoke_after_read)
    before = store.threads.list_report(limit=0)
    with pytest.raises(HostAPIError) as denied:
        backend.call(authorized)
    assert denied.value.status in {401, 403}
    assert store.threads.list_report(limit=0) == before






def test_private_business_approval_reader_is_wired_without_gifting_complete_coverage(production_host):
    from types import SimpleNamespace

    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner

    server, _, owner, *_ = production_host
    server.agent = SimpleNamespace(config=AgentConfig(),
        home_paths=home_paths_with_owner(home_paths(owner.root), owner))
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders

    ensure_gateway_folders(server.paths)
    # 原私有HTTP授权与目标owner store真实装配；没有完整运行宿主时不把缺记录宣称不存在。
    listed = production_call(production_host, 'business.approvals.list')
    assert listed['items'] == [] and listed['coverage'] == 'partial'
    backend = composition.business_port(server.plugin_host.composition.ports)
    service = next(iter(backend._services.values()))
    assert {'approvals', 'approvals.get'} <= set(service.projection.readers)
    assert service.projection.owner_id == owner.owner_id
    assert 'approvals.decide' not in listed.get('allowed_actions', [])
