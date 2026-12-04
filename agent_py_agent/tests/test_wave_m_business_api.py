"""Wave M 名册请求寿命与业务注册表的定向回归。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock, current_thread
from types import SimpleNamespace
from weakref import ref

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.gateway_parts import business_api as api
from agent_py_agent.tests.test_business_v12_background_scheduling import refresh_projections
from agent_py_agent.tests.test_mega_business_api_actions import background_http as background_http


class _Request(SimpleNamespace):
    pass


def _request(channel, credential):
    auth = AuthMiddleware(AuthManager())
    auth.set_local_client_credential(credential)
    headers = {'X-Gateway-Token': credential}
    if channel == 'feishu':
        headers.update({'X-User-Id': 'business-alice', 'X-Channel': channel})
    return _Request(_auth_middleware=auth, headers=headers, client_address=('127.0.0.1', 0))


def _execute(action, context, services, params, **options):
    return api.execute_business({'request_id': 'wave-m-' + action, 'action': action, 'params': params, **options},
        context, services)


@pytest.mark.parametrize(('channel', 'owner'), [('chat', 'local/main'), ('feishu', 'providers/feishu/users/business-alice')])
def test_roster_releases_request_and_rechecks_new_authority(background_http, monkeypatch, channel, owner):
    server, base = background_http
    handler = _request(channel, 'first-component-credential')
    previous = ref(handler)
    context, services = api.native_business_context(handler, server)
    assert context.owner_id == owner
    # 如同可能长持宿主的业务端口，即使宿主适配对象仍可达，请求也应及时释放。
    request_host = context.host
    status, body = _execute('spaces.create', context, services, {'name': 'Wave M 测试空间'},
        idempotency_key='wave-m-create-space')
    assert status == 200, body
    space = {'space_id': body['data']['space_id']}
    status, body = _execute('background_agents.create', context, services, {**space, 'name': 'Wave M 名册成员'},
        idempotency_key='wave-m-create-member')
    assert status == 200, body
    agent_id = body['data']['agent']['agent_id']
    refresh_projections(base, store=services.host.conversation_store)
    status, body = _execute('background_agents.list', context, services, space)
    assert status == 200, body
    assert body['data']['read_view']['generation'] > 0
    assert [agent['agent_id'] for agent in body['data']['items']] == [agent_id]

    del context, handler
    assert previous() is None
    assert request_host.home_paths is services.host.home_paths

    handler = _request(channel, 'second-component-credential')
    context, selected = api.native_business_context(handler, server)
    assert selected is services
    view = server.business_read_view
    original_read = view.read

    def revoke_after_read(*args, **kwargs):
        result = original_read(*args, **kwargs)
        handler._auth_middleware.set_local_client_credential('revoked-component-credential')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(view, 'read', revoke_after_read)
        status, body = _execute('background_agents.list', context, selected, space)
    assert status == 403 and body['data'] == {}, body

    handler = _request(channel, 'third-component-credential')
    context, selected = api.native_business_context(handler, server)
    status, body = _execute('background_agents.list', context, selected, space)
    assert selected is services and status == 200, body
    assert [agent['agent_id'] for agent in body['data']['items']] == [agent_id]


@pytest.mark.parametrize('channel', ('chat', 'feishu'))
def test_business_owner_cache_uses_live_switch_and_reference_source(background_http, monkeypatch, channel):
    server, base = background_http
    handler = _request(channel, 'binding-component-credential')

    def base_reader(kind, ref_id, actor):
        return None

    monkeypatch.setattr(base, 'business_reference_reader', base_reader, raising=False)
    _, initial = api.native_business_context(handler, server)
    assert callable(initial.host.business_reference_reader)
    assert (initial.host.business_reference_reader is base_reader) == (channel == 'chat')
    spaces = initial.spaces

    monkeypatch.setattr(base.config, 'business_spaces_enabled', False)
    _, disabled = api.native_business_context(handler, server)
    assert disabled is initial and disabled.spaces is spaces and not spaces.enabled
    monkeypatch.setattr(base.config, 'business_spaces_enabled', True)
    _, enabled = api.native_business_context(handler, server)
    assert enabled is initial and enabled.spaces is spaces and spaces.enabled

    monkeypatch.setattr(base, 'business_reference_reader', None)
    _, suppressed = api.native_business_context(handler, server)
    assert suppressed is not initial
    assert getattr(suppressed.host, 'business_reference_reader', None) is None
    suppressed.host.business_reference_reader = base_reader
    _, current = api.native_business_context(handler, server)
    assert current is not suppressed
    assert getattr(current.host, 'business_reference_reader', None) is None


def test_full_business_registry_publishes_correct_services_with_concurrent_eviction(tmp_path, monkeypatch):
    config = SimpleNamespace(business_spaces_enabled=True)
    server = SimpleNamespace()
    constructing = Barrier(4)
    published = Event()
    evicted = Event()
    paused_owner = 'feishu/user/paused'

    def get(owner_id):
        home = SimpleNamespace(owner_id=owner_id, owner_home_dir=tmp_path / owner_id)
        host = SimpleNamespace(home_paths=home, config=config, business_complete_host_wired=True)
        sources = api._NativeBusinessSources.from_host(host, ('none',), (), same_owner=False)
        return api._native_business_services(server, host, sources)

    def make_service(host):
        owner = host.home_paths.owner_id
        if owner.startswith('feishu/user/parallel-'):
            constructing.wait(timeout=10)
        return SimpleNamespace(owner_id=owner, host=host)

    monkeypatch.setattr(api, 'BusinessServices', make_service)
    owners = ['local/main', *(f'feishu/user/prior-{index}' for index in range(63))]
    for owner in owners:
        assert get(owner).owner_id == owner
    assert len(server._business_services) == 64

    concurrent_owners = [f'feishu/user/parallel-{index}' for index in range(4)]
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(get, concurrent_owners))
    assert [result.owner_id for result in results] == concurrent_owners
    assert len(server._business_services) == 64
    assert 'local/main' not in {result.owner_id for result in server._business_services.values()}

    class _PauseAtUnlock:
        def __init__(self):
            self.lock = Lock()

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *_exc):
            pause = (current_thread().name.startswith('business-publisher') and any(
                owner_id == paused_owner for owner_id, _ in server._business_services))
            self.lock.release()
            if pause:
                published.set()
                assert evicted.wait(10)

    server._business_services_lock = _PauseAtUnlock()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='business-publisher') as workers:
        waiting = workers.submit(get, paused_owner)
        try:
            assert published.wait(10)
            for index in range(64):
                owner = f'feishu/user/replacement-{index}'
                assert get(owner).owner_id == owner
            assert not any(owner_id == paused_owner for owner_id, _ in server._business_services)
            assert len(server._business_services) == 64
        finally:
            evicted.set()
        assert waiting.result(timeout=10).owner_id == paused_owner
