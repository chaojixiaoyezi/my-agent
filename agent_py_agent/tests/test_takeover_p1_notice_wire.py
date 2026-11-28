"""通过真实 Gateway、socket 与 Chat Thin Client 核对停泊、游标和撤权。"""
from __future__ import annotations

import http.client
import json
import select
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.conversation.background_transcript import (
    TranscriptSource,
    append_background_transcript_event,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.idle_notice_page import capture_notice_watch
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_threading import _consume_background_notices


@pytest.fixture
def gateway(tmp_path, request):
    selector = getattr(request, 'param', True)
    config = AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'),
        gateway_per_user_owner_scoping=False, gateway_http_control_lane_workers=int(selector),
        gateway_http_max_request_workers=4, gateway_http_max_outstanding_requests=96)
    agent = SimpleAgent(config, tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        client = object.__new__(GatewayChatClientAgent)
        client.config = config
        client.home_paths = agent.home_paths
        config.gateway_port = server.server.server_port
        yield server, agent, client
    finally:
        server.stop()


def bind(agent, session):
    return agent.conversation_store.threads.get_or_create({
        'canonical_user_id': 'local-agent', 'channel': 'chat', 'channel_conversation_id': session,
        'channel_user_id': 'local-agent',
    }).thread_id


def append(agent, thread_id, content):
    return agent.conversation_store.messages.append({
        'thread_id': thread_id, 'role': 'assistant', 'content': content,
        'metadata': {'background_delivery_reason': 'root_subagents_terminal', 'assistant_part_id': 'final'},
    })


def eventually(predicate, *, timeout=6.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, '真实停泊状态未在限时内收敛'
        time.sleep(0.005)


def begin(server, stack, session, thread_id, *, wait=12.0, cursor=0, stream='', context=None):
    sock = stack.enter_context(socket.create_connection(server.server.server_address, timeout=18))
    if context is not None:
        sock = stack.enter_context(context.wrap_socket(sock, server_hostname='localhost'))
    payload = json.dumps({'conversation_id': session, 'cursor_thread_id': thread_id,
        'after': cursor, 'event_stream_id': stream, 'wait': wait}).encode()
    # 凭据来自这次隔离服务，关闭用例不将其保存到测试记录。
    credential = server._local_client_credential
    headers = (f'Host: localhost\r\nConnection: close\r\nX-Gateway-Token: {credential}\r\n'
        'X-User-Id: local-agent\r\nX-Channel: chat\r\n')
    sock.sendall((f'POST /client/notices HTTP/1.1\r\nContent-Length: {len(payload)}\r\n' +
        headers + '\r\n').encode() + payload)
    return sock


def finish(sock):
    with http.client.HTTPResponse(sock) as response:
        response.begin()
        return response.status, json.loads(response.read())


@pytest.mark.parametrize('gateway', [True, False], indirect=True, ids=['selector', 'plain-worker'])
def test_60_parked_connections_release_four_original_workers(gateway):
    server, agent, client = gateway
    thread_a = bind(agent, 'session-a')
    thread_b = bind(agent, 'session-b')
    first = client.request_background_notices('session-a', after=0, cursor_thread_id='')
    assert first['cursor_reset_reason'] == 'thread_unanchored' and first['thread_id'] == thread_a
    a = client.request_background_notices('session-a', after=0, cursor_thread_id=thread_a)
    b = client.request_background_notices('session-b', after=0, cursor_thread_id=thread_b)
    transport = server.server
    with ExitStack() as stack:
        waiting = []
        # 分批只消除原运输入队过期的干扰，断言时 60 条连接必须同时停泊。
        for width in (12, 12, 12, 12, 11):
            waiting.extend(begin(server, stack, 'session-a', thread_a, wait=25,
                stream=a['event_stream_id']) for _ in range(width))
            eventually(lambda: transport._deferred.counts() == (len(waiting), 0))
        other = begin(server, stack, 'session-b', thread_b, wait=25, stream=b['event_stream_id'])
        eventually(lambda: transport._deferred.counts() == (60, 0))
        eventually(lambda: transport._request_slots._value == transport.max_outstanding_requests)
        assert len(transport._request_executor._threads) <= 4
        assert transport._deferred._thread.is_alive()
        # 即时普通请求经真实 HTTP 路由，仍能返回。
        seen = client.request_background_notices('session-b', after=0, cursor_thread_id=thread_b)
        assert seen['ok'] and not seen['notices']
        # S5-4：停泊 reactor 把对端 FIN 视为断开并立即释放，半关闭的客户端不再等到应答，这里保持连接完整。
        started = time.monotonic()
        message_b = append(agent, thread_b, '只出现在 B')
        status, result = finish(other)
        assert time.monotonic() - started < 2
        assert status == 200 and [row['message_id'] for row in result['notices']] == [message_b.message_id]
        eventually(lambda: transport._deferred.counts() == (59, 0))
        message_a = append(agent, thread_a, '只出现在 A')
        for sock in waiting:
            status, result = finish(sock)
            assert status == 200 and [row['message_id'] for row in result['notices']] == [message_a.message_id]
        eventually(lambda: transport._deferred.counts() == (0, 0))
    print(f'parked=60 workers={len(transport._request_executor._threads)} resume_slots_full={transport.max_outstanding_requests}')



@pytest.mark.parametrize("publish_during_arming", [False, True], ids=["quiet", "event-before-park"])
def test_transcript_read_anchors_contended_notice_watch(gateway, monkeypatch, publish_during_arming):
    from agent_py_agent.agent.conversation import background_transcript
    from agent_py_agent.agent.gateway_parts import http_handlers, idle_notice_page

    server, agent, client = gateway
    thread = bind(agent, "session-a")
    page = client.request_background_notices("session-a", after=0, cursor_thread_id=thread)
    lock = background_transcript._background_transcript_lock(agent)
    observed_contention = threading.Event()
    observed_probe = threading.Event()
    changes = []
    peek = background_transcript.peek_background_transcript_stamp
    changed = idle_notice_page._NoticeWatch.changed
    activity = http_handlers.conversation_agent_activity

    def observe_peek(owner, thread_id):
        stamp = peek(owner, thread_id)
        if owner is agent and thread_id == thread and stamp is None:
            observed_contention.set()
        return stamp

    def observe_probe(watch, stamp):
        result = changed(watch, stamp)
        if watch._thread_id == thread:
            changes.append(result)
            observed_probe.set()
        return result

    published = []

    def publish_after_transcript_read(*args, **kwargs):
        if not published:
            published.append(background_transcript.append_background_transcript_event(
                agent, source=TranscriptSource(thread, "task-id", "request-id"),
                kind="thinking_completed", phase="completed", block_id="arming", payload={"text": "armed"},
            ))
        return activity(*args, **kwargs)

    monkeypatch.setattr(background_transcript, "peek_background_transcript_stamp", observe_peek)
    monkeypatch.setattr(idle_notice_page._NoticeWatch, "changed", observe_probe)
    if publish_during_arming:
        monkeypatch.setattr(http_handlers, "conversation_agent_activity", publish_after_transcript_read)

    with ExitStack() as stack:
        # Force the actual nonblocking initial observation to return unknown, then let the real page read proceed.
        with lock:
            conn = begin(server, stack, "session-a", thread, stream=page["event_stream_id"])
            assert observed_contention.wait(2)
        assert observed_probe.wait(2)
        if publish_during_arming:
            assert changes[0] is True and len(published) == 1
            status, result = finish(conn)
            assert status == 200 and [row["seq"] for row in result["transcript_events"]] == published
        else:
            assert changes[0] is False
            assert not select.select([conn], [], [], 0.15)[0]
            message = append(agent, thread, "real wake")
            status, result = finish(conn)
            assert status == 200 and [row["message_id"] for row in result["notices"]] == [message.message_id]
        eventually(lambda: server.server._deferred.counts() == (0, 0))


def test_empty_thread_does_not_wake_when_other_thread_creates_shared_message_directory(gateway):
    _, agent, _ = gateway
    thread_a = bind(agent, 'session-a')
    thread_b = bind(agent, 'session-b')
    store = agent.conversation_store
    store.storage.messages_dir.rmdir()
    a = capture_notice_watch(store, thread_a, agent)
    append(agent, thread_b, '只创建 B 与共用父目录')
    assert not a.changed(a.read_stamp())
    append(agent, thread_a, 'A 的首次提交应该唤醒')
    assert a.changed(a.read_stamp())

def test_thread_cursor_gap_transcript_timeout_and_reconnect(gateway):
    server, agent, client = gateway
    thread_a = bind(agent, 'session-a')
    thread_b = bind(agent, 'session-b')
    append(agent, thread_a, 'A' * 1000)
    a = client.request_background_notices('session-a', after=0, cursor_thread_id=thread_a)
    append(agent, thread_b, 'B')
    moved = client.request_background_notices('session-b', after=a['cursor'],
        event_after=a['event_cursor'], event_stream_id=a['event_stream_id'], cursor_thread_id=thread_a)
    assert moved['cursor_reset_reason'] == 'thread_changed' and moved['thread_id'] == thread_b
    assert moved['cursor'] == moved['event_cursor'] == 0 and not moved['notices']
    b = client.request_background_notices('session-b', after=0, cursor_thread_id=thread_b)
    assert [row['content'] for row in b['notices']] == ['B']
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-b', thread_b, cursor=b['cursor'], stream=b['event_stream_id'])
        eventually(lambda: server.server._deferred.counts() == (1, 0))
        seq = append_background_transcript_event(agent,
            source=TranscriptSource(thread_b, 'task-id', 'request-id'),
            kind='thinking_completed', phase='completed', block_id='one', payload={'text': '过程'})
        status, result = finish(conn)
        assert status == 200 and seq > 0
        assert [row['seq'] for row in result['transcript_events']] == [seq]
    started = time.monotonic()
    timed_out = client.request_background_notices('session-b', after=b['cursor'],
        event_after=seq, event_stream_id=b['event_stream_id'], cursor_thread_id=thread_b, wait=0.3)
    assert time.monotonic() - started >= 0.25
    assert timed_out['ok'] and not timed_out['transcript_events']
    agent.conversation_store.storage.message_path(thread_b).write_bytes(b'')
    reset = client.request_background_notices('session-b', after=b['cursor'], cursor_thread_id=thread_b)
    assert reset['cursor_reset_reason'] == 'message_cursor_truncated'
    assert reset['cursor'] == 0 and not reset['notices']
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread_a, cursor=a['cursor'], stream=a['event_stream_id'])
        eventually(lambda: server.server._deferred.counts() == (1, 0))
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        conn.close()
        eventually(lambda: server.server._deferred.counts() == (0, 0))



def test_tui_consumer_anchors_and_rebases_over_real_gateway(gateway):
    _, agent, client = gateway
    thread_a = bind(agent, 'session-a')
    thread_b = bind(agent, 'session-b')
    append(agent, thread_a, 'A' * 1000)
    append(agent, thread_b, 'B')
    runtime = TuiRuntime('session-a')
    cursors = [0]
    seen = set()
    assert _consume_background_notices(client, 'session-a', runtime, [None], seen, cursors)
    assert runtime.background_message_thread_id == thread_a and runtime.background_message_cursor == 0
    assert _consume_background_notices(client, 'session-a', runtime, [None], seen, cursors)
    assert runtime.background_message_cursor > 1000
    assert _consume_background_notices(client, 'session-b', runtime, [None], seen, cursors)
    assert runtime.background_message_thread_id == thread_b and runtime.background_message_cursor == 0
    assert cursors == [0] and not runtime.background_event_stream_id
    assert _consume_background_notices(client, 'session-b', runtime, [None], seen, cursors)
    assert 0 < runtime.background_message_cursor < 1000

def test_parked_request_reauthenticates_before_any_body(gateway):
    server, agent, client = gateway
    thread = bind(agent, 'session-a')
    page = client.request_background_notices('session-a', after=0, cursor_thread_id=thread)
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread, stream=page['event_stream_id'])
        eventually(lambda: server.server._deferred.counts() == (1, 0))
        server.auth_middleware.set_local_client_credential('revoked-in-wire-test')
        append(agent, thread, '旧凭据不得读取该内容')
        status, result = finish(conn)
        assert status == 403 and 'notices' not in result and 'execution_target' not in result
        assert '旧凭据' not in str(result)



def test_publish_between_initial_read_and_socket_handoff(gateway, monkeypatch):
    server, agent, client = gateway
    thread = bind(agent, 'session-a')
    page = client.request_background_notices('session-a', after=0, cursor_thread_id=thread)
    transport = server.server
    entered, proceed = threading.Event(), threading.Event()
    original = transport._deferred.handoff

    def handoff(response, *, valid):
        entered.set()
        assert proceed.wait(6)
        return original(response, valid=valid)

    monkeypatch.setattr(transport._deferred, 'handoff', handoff)
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread, stream=page['event_stream_id'])
        try:
            assert entered.wait(6)
            assert transport._deferred.counts() == (0, 0)
            message = append(agent, thread, '提交早于连接移交')
        finally:
            proceed.set()
        started = time.monotonic()
        status, result = finish(conn)
        assert time.monotonic() - started < 2
        assert status == 200 and [row['message_id'] for row in result['notices']] == [message.message_id]
        eventually(lambda: transport._deferred.counts() == (0, 0))


def test_resume_reclaims_socket_and_slot_when_original_executor_rejects_submit(gateway, monkeypatch):
    server, agent, client = gateway
    thread = bind(agent, 'session-a')
    page = client.request_background_notices('session-a', after=0, cursor_thread_id=thread)
    transport = server.server

    submit = transport._request_executor.submit
    attempts = []

    def shutting_down(fn, *args, **kwargs):
        if fn == transport._run_deferred_http:
            attempts.append(fn)
            raise RuntimeError("cannot schedule new futures after shutdown")
        return submit(fn, *args, **kwargs)

    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread, stream=page['event_stream_id'])
        eventually(lambda: transport._deferred.counts() == (1, 0))
        with monkeypatch.context() as patch:
            patch.setattr(transport._request_executor, 'submit', shutting_down)
            append(agent, thread, '恢复执行器已停止时保留原始通知')
            status, result = finish(conn)
            assert (status, result['error_code'], result['reason_code']) == (503, 'GATEWAY_HTTP_BUSY', 'HTTP_RESUME_UNAVAILABLE')
            assert attempts == [transport._run_deferred_http] and 'notices' not in result
            eventually(lambda: transport._deferred.counts() == (0, 0))
            eventually(lambda: transport._request_slots._value == transport.max_outstanding_requests)
        page = client.request_background_notices('session-a', after=0, cursor_thread_id=thread)
        assert page['ok'] and len(page['notices']) == 1

def test_tls_parked_socket_keeps_session_until_resume(gateway, tmp_path):
    openssl = shutil.which('openssl')
    if not openssl:
        pytest.skip('测试 TLS 握手需要 openssl')
    cert, key = tmp_path / 'certificate.pem', tmp_path / 'private.pem'
    subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-subj', '/CN=localhost', '-out', str(cert), '-keyout', str(key)],
        check=True, timeout=15, capture_output=True)
    server, agent, client = gateway
    thread = bind(agent, 'session-a')
    page = client.request_background_notices('session-a', after=0, cursor_thread_id=thread)
    lctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    lctx.load_cert_chain(cert, key)
    server.server.socket = lctx.wrap_socket(server.server.socket, server_side=True, do_handshake_on_connect=False)
    cctx = ssl.create_default_context(cafile=str(cert))
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread, stream=page['event_stream_id'], context=cctx)
        eventually(lambda: server.server._deferred.counts() == (1, 0))
        assert len([thread for thread in threading.enumerate() if thread.name == 'gateway-http-parked']) == 1
        append(agent, thread, 'TLS 通知')
        status, result = finish(conn)
        assert status == 200 and [row['content'] for row in result['notices']] == ['TLS 通知']
