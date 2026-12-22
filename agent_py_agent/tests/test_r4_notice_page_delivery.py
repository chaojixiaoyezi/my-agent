"""真实通知连接在来源被阻塞时释放请求工位，发送前保留原授权与线程绑定。"""

import gc
import http.client
import json
import threading
import weakref
from contextlib import ExitStack, closing

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.tests.test_takeover_p1_notice_wire import (
    append,
    begin,
    bind,
    eventually,
    finish,
)
from agent_py_agent.tests.test_takeover_p1_notice_wire import gateway as gateway


def test_notice_builds_release_all_original_workers(gateway, monkeypatch):
    server, agent, _ = gateway
    thread = bind(agent, 'session-a')
    reached, release = threading.Event(), threading.Event()
    source_threads = []
    read = http_handlers.read_gateway_client_notices

    def hold(*args, **kwargs):
        source_threads.append(threading.current_thread())
        reached.set()
        assert release.wait(8)
        return read(*args, **kwargs)

    monkeypatch.setattr(http_handlers, 'read_gateway_client_notices', hold)
    transport = server.server
    with ExitStack() as connections:
        sockets = [begin(server, connections, 'session-a', thread, wait=0) for _ in range(4)]
        try:
            assert reached.wait(3)
            eventually(lambda: transport._deferred.counts() == (4, 0))
            with closing(http.client.HTTPConnection(*transport.server_address, timeout=2)) as check:
                check.request('GET', '/status', headers={'X-Gateway-Token': server._local_client_credential})
                response = check.getresponse()
                assert response.status == 200 and json.loads(response.read())
        finally:
            release.set()
        for connection in sockets:
            status, response = finish(connection)
            assert status == 200 and response['ok'] and response['thread_id'] == thread
    eventually(lambda: transport._deferred.counts() == (0, 0))
    assert len(source_threads) == 4
    assert all(thread.name.startswith('read-view-') for thread in source_threads)


@pytest.mark.parametrize('phase', ['source', 'send', 'corrupt'])
def test_notice_rechecks_binding_after_old_page_is_read(gateway, monkeypatch, phase):
    server, agent, client = gateway
    old = agent.conversation_store.threads.get_or_create({
        'canonical_user_id': 'local-agent', 'channel': 'chat', 'channel_conversation_id': 'session-a',
        'channel_user_id': 'local-agent', 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir),
    }).thread_id
    old_message = append(agent, old, 'old-private-page')
    reached, release = threading.Event(), threading.Event()
    read = http_handlers.read_gateway_client_notices

    def held_after_sample(*args, **kwargs):
        page = read(*args, **kwargs)
        if any(row['message_id'] == old_message.message_id for row in page['notices']):
            reached.set()
            assert release.wait(8)
        return page

    if phase == 'source':
        monkeypatch.setattr(http_handlers, 'read_gateway_client_notices', held_after_sample)
    else:
        resume = server.server._resume_deferred_http

        def hold_before_response(response):
            reached.set()
            assert release.wait(8)
            return resume(response)

        monkeypatch.setattr(server.server, '_resume_deferred_http', hold_before_response)
    with ExitStack() as connections:
        socket = begin(server, connections, 'session-a', old, wait=0)
        try:
            assert reached.wait(3)
            if phase == 'corrupt':
                index = agent.conversation_store.storage.bindings_path
                original = index.read_bytes()
                index.write_bytes(b'{broken')
            else:
                new = agent.conversation_store.threads.succeed(old).thread_id
                current_message = append(agent, new, 'new-private-page')
        finally:
            release.set()
        code, withheld = finish(socket)
        if phase == 'source':
            assert code == 200 and withheld['binding_state'] == 'invalid' and withheld['failure_kind'] == 'permission_denied'
        else:
            assert code == 403 and withheld['error_code'] == 'NOTICE_WAIT_OWNER_UNAVAILABLE'
        assert not withheld['ok'] and not withheld.get('notices') and old_message.message_id not in json.dumps(withheld)
    if phase == 'corrupt':
        assert withheld['failure_kind'] == 'binding_invalid' and withheld['cause'] in {'JSONDecodeError', 'DataCorruptionError'}
        assert withheld['effect'] == 'not_started' and '/client/notices' in withheld['message']
        index.write_bytes(original)
        fresh = client.request_background_notices('session-a', after=0, cursor_thread_id=old)
        assert [row['message_id'] for row in fresh['notices']] == [old_message.message_id]
        return
    fresh = client.request_background_notices('session-a', after=0, cursor_thread_id=new)
    assert fresh['thread_id'] == new and [row['message_id'] for row in fresh['notices']] == [current_message.message_id]


def test_private_owner_revoked_after_build_cannot_send_old_page(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.user_space.admin_channel_identity import (
        bind_admin_channel_identity,
        remove_admin_channel_identity,
    )
    from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        home = agent.home_paths.root
        bind_admin_channel_identity(home, 'feishu', 'alice')
        thread = agent.conversation_store.threads.get_or_create({
            'canonical_user_id': 'alice', 'channel': 'feishu', 'channel_user_id': 'alice',
            'channel_conversation_id': 'original',
        }).thread_id
        secret = append(agent, thread, 'private-owner-before-unbind')
        body = {'conversation_id': 'original', 'cursor_thread_id': thread, 'metadata': {'channel_chat_type': 'p2p'}}
        transport = server.server
        resume = transport._resume_deferred_http
        reached, release = threading.Event(), threading.Event()

        def pause(response):
            reached.set()
            assert release.wait(6)
            return resume(response)

        with monkeypatch.context() as pending, ThreadPoolExecutor(1) as reader:
            pending.setattr(transport, '_resume_deferred_http', pause)
            request = reader.submit(_post, server, agent, '/client/notices', body, user='alice', conversation='original')
            try:
                assert reached.wait(4)
                assert remove_admin_channel_identity(home, 'feishu', 'alice')
            finally:
                release.set()
            status, result = request.result(6)
        assert status == 403 and result['error_code'] == 'NOTICE_WAIT_OWNER_UNAVAILABLE'
        assert secret.message_id not in json.dumps(result) and secret.content not in json.dumps(result)


def test_disconnected_source_releases_old_response_before_source_returns(gateway, monkeypatch):
    server, agent, _ = gateway
    thread = bind(agent, 'scope')
    transport = server.server
    entered, release = threading.Event(), threading.Event()
    original_read = http_handlers.read_gateway_client_notices
    handoff = transport._deferred.handoff
    refs = []

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original_read(*args, **kwargs)

    def observe(response, *, valid):
        refs.append(weakref.ref(response))
        return handoff(response, valid=valid)

    monkeypatch.setattr(transport._deferred, 'handoff', observe)
    monkeypatch.setattr(http_handlers, 'read_gateway_client_notices', hold)
    with ExitStack() as clients:
        first = begin(server, clients, 'scope', thread, wait=0)
        try:
            assert entered.wait(3)
            first.close()
            eventually(lambda: transport._deferred.counts() == (0, 0))
            # 让 reactor 处理另一张真实票据，清掉循环局部保留的上一轮 selector key。
            second = begin(server, clients, 'scope', thread, wait=0)
            eventually(lambda: len(refs) == 2 and transport._deferred.counts() == (1, 0))
            gc.collect()
            assert refs[0]() is None
            second.close()
            eventually(lambda: transport._deferred.counts() == (0, 0))
            server.stop()
            assert not transport._deferred._read_complete
        finally:
            release.set()


def test_client_notices_initial_owner_resolution_error_returns_403_not_socket_drop(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        status, result = _post(
            server,
            agent,
            '/client/notices',
            {'conversation_id': 'missing-user-scope'},
            user='',
            channel='feishu',
            conversation='missing-user-scope',
        )
        assert status == 403
        assert result['ok'] is False
        assert result['error_code'] == 'NOTICE_WAIT_OWNER_UNAVAILABLE'
        assert result['effect'] == 'not_started'
        assert 'OwnerScopeUnavailableError' in result['message']
        eventually(lambda: server.server._deferred.counts() == (0, 0))


@pytest.mark.parametrize(
    'error_factory',
    [
        lambda: __import__(
            'agent_py_agent.agent.user_space.admin_channel_identity', fromlist=['AdminIdentityStoreError']
        ).AdminIdentityStoreError('identity store unreadable'),
        lambda: __import__(
            'agent_py_agent.agent.gateway_parts.request_worker', fromlist=['OwnerScopeUnavailableError']
        ).OwnerScopeUnavailableError('owner scope unavailable'),
        lambda: __import__(
            'agent_py_agent.agent.runtime_errors', fromlist=['DataCorruptionError']
        ).DataCorruptionError('corrupt binding'),
        lambda: TypeError('unexpected binding snapshot type'),
    ],
    ids=['admin_store_error', 'owner_scope_error', 'data_corruption', 'type_error'],
)
def test_client_notices_deferred_deliver_owner_resolution_error_returns_403(tmp_path, monkeypatch, error_factory):
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
    from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        home = agent.home_paths.root
        bind_admin_channel_identity(home, 'feishu', 'alice')
        thread = agent.conversation_store.threads.get_or_create({
            'canonical_user_id': 'alice',
            'channel': 'feishu',
            'channel_user_id': 'alice',
            'channel_conversation_id': 'deliver-err',
        }).thread_id
        secret = append(agent, thread, 'must-never-leak-on-deliver-error')
        body = {'conversation_id': 'deliver-err', 'cursor_thread_id': thread, 'metadata': {'channel_chat_type': 'p2p'}}
        original_resolve = request_worker._resolve_request_owner_from_config
        calls = [0]
        from agent_py_agent.agent.gateway_parts.bounded_http_server import current_deferred_watch

        def fail_on_resume(*args, **kwargs):
            calls[0] += 1
            if current_deferred_watch() is not None:
                raise error_factory()
            return original_resolve(*args, **kwargs)

        monkeypatch.setattr(request_worker, '_resolve_request_owner_from_config', fail_on_resume)
        status, result = _post(server, agent, '/client/notices', body, user='alice', conversation='deliver-err')
        assert status == 403
        assert result['ok'] is False
        assert result['error_code'] == 'NOTICE_WAIT_OWNER_UNAVAILABLE'
        assert result['effect'] == 'not_started'
        assert secret.content not in json.dumps(result, ensure_ascii=False)
        assert secret.message_id not in json.dumps(result)
        eventually(lambda: server.server._deferred.counts() == (0, 0))


def test_notice_page_delivery_accept_owner_catches_type_error():
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.notice_page_delivery import NoticePageDelivery

    delivery = NoticePageDelivery(
        scope=GatewayControlScope('alice', 'feishu', 'conv'),
        owner_key='private',
        owner=None,
        publication=None,
        binding_version=None,
        resolve_binding=lambda _snap: (_ for _ in ()).throw(TypeError('bad snapshot')),
        shared_refresh=lambda: None,
        binding_view=None,
        view=None,
        build=lambda *_args: None,
        seconds=0,
        source_timeout=1.0,
        hub=None,
    )
    assert delivery._accept_owner(object()) is True
    code, body = delivery.response(delivery.scope)
    assert code == 403
    assert body['error_code'] == 'NOTICE_WAIT_OWNER_UNAVAILABLE'
    assert body['effect'] == 'not_started'
    assert 'TypeError' in body['message']


@pytest.mark.parametrize('seconds', [25.0, 0])
def test_change_seen_shortly_before_the_end_keeps_the_source_budget(tmp_path, seconds):
    """长询最后一刻看到新消息、重读还在进行时到点：重读照样有一次来源预算，不能直接回 503；wait=0 不会多得一次。"""
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.notice_page_delivery import (
        NoticePage,
        NoticePageDelivery,
    )
    from agent_py_agent.agent.gateway_parts.read_views import ReadView
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    options = {'after': 0, 'event_after': 0, 'event_stream_id': 'stream-a'}
    messages, release, done = [], threading.Event(), threading.Semaphore(0)

    class Watch:
        source_key = (str(tmp_path), 1)

        def read_stamp(self):
            return len(messages)

        def changed(self, stamp):
            return stamp != 0

    def build(_owner, _version):
        if messages or not seconds:
            release.wait()
        page = {'ok': True, 'binding_state': 'confirmed', 'thread_id': 'thread-a', 'cursor': 0, 'event_cursor': 0,
                'event_stream_id': 'stream-a', 'notices': list(messages), 'transcript_events': []}
        return NoticePage.freeze(page, owner_id='local/main', watch=Watch(), options=options, binding=None)

    owner, view = OwnerIdentity.local_main(), ReadView('conversation_status', refresh_interval_seconds=60.0, max_workers=2)
    delivery = NoticePageDelivery(
        scope=GatewayControlScope('alice', 'chat', 'conv'), owner_key='local/main', owner=owner, publication=None,
        binding_version=None, resolve_binding=lambda _snap: (owner, 'local/main'), shared_refresh=lambda: None,
        binding_view=view, view=view, build=build, seconds=seconds, source_timeout=2.0, hub=None,
    )
    delivery.start(lambda _future: done.release())
    if seconds:
        done.acquire()
        assert delivery.changed({}) is False  # 首页没有新内容，停下来等
        messages.append('new')
    assert delivery.changed({}) is False  # 读取已经开始，还没读完
    assert delivery.source_deadline(100.0) == (102.0 if seconds else None)
    assert delivery.source_deadline(102.0) is None  # 预算只有一次
    code, body = delivery.response(delivery.scope)
    assert code == 503 and body['error_code'] == 'GATEWAY_HTTP_RESUME_UNAVAILABLE'
    release.set()
    done.acquire()
    assert delivery.changed({}) is True
    code, page = delivery.response(delivery.scope)
    assert code == 200 and json.loads(page.payload)['notices'] == messages
