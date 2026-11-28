"""低并发真实 Gateway 上，绑定送前核验独立限流，普通停泊仍沿原 socket 继续。"""

import http.client
import json
import threading
from contextlib import ExitStack, closing
from functools import partial

import pytest

from agent_py_agent.agent.gateway_parts.bounded_http_server import current_deferred_watch
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.tests import test_gateway_delegated_scope_contract as gateway_case
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers
from agent_py_agent.tests.test_takeover_p1_notice_wire import append, bind, eventually


def _begin(stack, server, agent, route, user, channel, conversation, body):
    conn = stack.enter_context(closing(http.client.HTTPConnection(*server.server.server_address, timeout=4)))
    headers = authenticated_headers(agent.home_paths.root, user=user, channel=channel)
    headers.update({"Content-Type": "application/json", "X-Conversation-Id": conversation})
    conn.request("POST", route, json.dumps(body), headers=headers)
    return conn


def _end(conn):
    with conn.getresponse() as result:
        return result.status, json.load(result)


def _idle(parked):
    with parked._lock:
        return not parked._owners and not parked._total and not parked._running and not parked._binding_running and not parked._waiting


@pytest.mark.parametrize("ending", ["revoked", "disconnect"])
def test_private_busy_delivery_rejects_only_binding_resume_and_returns_all_tickets(tmp_path, monkeypatch, ending):
    monkeypatch.setattr(gateway_case, "AgentConfig", partial(
        gateway_case.AgentConfig, gateway_http_max_request_workers=4, gateway_http_max_outstanding_requests=16,
        gateway_event_hub_ring_events=8, gateway_http_queue_timeout_seconds=40,
    ))
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        assert transport.max_request_workers == 4 and parked.resume_capacity == 1
        assert transport.request_queue_timeout == 40
        monkeypatch.setattr(store, "_can_observe", False)
        monkeypatch.setattr(store, "_observable", False)
        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        conversation = "binding-delivery"
        body = {"command": "/status", "conversation_id": conversation, "metadata": {"channel_chat_type": "p2p"}}

        def private_request():
            return _begin(stack, server, agent, "/control", "alice", "feishu", conversation, body)

        code, seed = _end(private_request())
        assert code == 200 and seed["task_status"]["user_role"] == "管理员"
        monkeypatch.setattr(server.conversation_status_read_view, "refresh_interval_seconds", float("inf"))
        ordinary = "chat-delivery"
        thread = bind(agent, ordinary)
        notice = {"conversation_id": ordinary, "cursor_thread_id": thread}
        code, page = _end(_begin(stack, server, agent, "/client/notices", "local-agent", "chat", ordinary, notice))
        assert code == 200 and page["thread_id"] == thread
        wait = dict(notice, wait=12, after=page["cursor"], event_after=page["event_cursor"],
                    event_stream_id=page["event_stream_id"])
        ordinary_socket = _begin(stack, server, agent, "/client/notices", "local-agent", "chat", ordinary, wait)
        eventually(lambda: parked.parked_count() == 1)

        final_read = store.delivery_check
        blocked, release = threading.Event(), threading.Event()
        workers = []

        def pause_first(expected):
            ticket = current_deferred_watch()
            assert ticket is not None
            workers.append(threading.current_thread())
            if not blocked.is_set():
                blocked.set()
                assert release.wait(12)
            return final_read(expected)

        monkeypatch.setattr(store, "delivery_check", pause_first)
        first = private_request()
        try:
            assert blocked.wait(5)
            if ending == "revoked":
                # 第二个同源、同身份授权的请求也必须有自己的票据，无权借用上一个最终核验。
                code, refused = _end(private_request())
                assert (code, refused["error_code"], refused["reason_code"]) == (
                    503, "GATEWAY_HTTP_BUSY", "HTTP_RESUME_UNAVAILABLE",
                )
                assert "task_status" not in refused and "effect_outcome" not in refused
            code, menu = gateway_case._post(server, agent, "/client/models", {"operation": "list"},
                                            user="local-agent", channel="chat", conversation=ordinary)
            assert code == 200 and menu["ok"]
            msg = append(agent, thread, "普通通知仍通过原连接送达")
            code, delivered = _end(ordinary_socket)
            assert code == 200 and [row["message_id"] for row in delivered["notices"]] == [msg.message_id]
            assert len(workers) == 1 and workers[0] not in transport._request_executor._threads
            if ending == "disconnect":
                first.close()
            else:
                assert remove_admin_channel_identity(home, "feishu", "alice")
        finally:
            release.set()
        if ending == "revoked":
            code, denied = _end(first)
            assert code == 200 and denied["error_code"] == "CONVERSATION_STATUS_SCOPE_UNAVAILABLE"
            assert "task_status" not in denied
        eventually(lambda: _idle(parked))
        code, recovered = _end(private_request())
        role = "管理员" if ending == "disconnect" else "普通用户"
        assert code == 200 and recovered["task_status"]["user_role"] == role
        eventually(lambda: _idle(parked))


def test_ready_ordinary_queue_head_cannot_block_private_original_socket(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_case, "AgentConfig", partial(
        gateway_case.AgentConfig, gateway_http_max_request_workers=4, gateway_http_max_outstanding_requests=16,
        gateway_event_hub_ring_events=8, gateway_http_queue_timeout_seconds=40,
    ))
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        assert transport.max_request_workers == 4 and parked.resume_capacity == 1
        monkeypatch.setattr(store, "_can_observe", False)
        monkeypatch.setattr(store, "_observable", False)
        bind_admin_channel_identity(agent.home_paths.root, "feishu", "alice")
        session = "two-original-notice-sockets"
        thread = bind(agent, session)
        ordinary = {"conversation_id": session, "cursor_thread_id": thread}

        def notice(body):
            return _begin(stack, server, agent, "/client/notices", "local-agent", "chat", session, body)

        code, seed = _end(notice(ordinary))
        assert code == 200 and seed["thread_id"] == thread
        wait = dict(ordinary, wait=12, after=seed["cursor"], event_after=seed["event_cursor"],
                    event_stream_id=seed["event_stream_id"])
        clients = [notice(wait), notice(wait)]
        eventually(lambda: parked.parked_count() == 2)
        working, release, final_checked = threading.Event(), threading.Event(), threading.Event()
        native_run = transport._run_deferred_http
        native_check = store.delivery_check

        def hold_one_ordinary(response):
            if not working.is_set():
                working.set()
                assert release.wait(12)
            return native_run(response)

        def final_check(version):
            certified = native_check(version)
            assert current_deferred_watch() is not None and certified is not None
            final_checked.set()
            return certified

        def other_ordinary_is_ready():
            with parked._lock:
                return parked._running == 1 and any(item.ready for item in parked._waiting.values())

        monkeypatch.setattr(transport, "_run_deferred_http", hold_one_ordinary)
        monkeypatch.setattr(store, "delivery_check", final_check)
        msg = append(agent, thread, "两个已就绪套接字各自读取这条通知")
        try:
            assert working.wait(5)
            eventually(other_ordinary_is_ready)
            private = {"command": "/status", "conversation_id": "priv", "metadata": {"channel_chat_type": "p2p"}}
            code, page = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "priv", private))
            assert code == 200 and page["task_status"]["user_role"] == "管理员"
            assert final_checked.is_set() and other_ordinary_is_ready()
        finally:
            release.set()
        for conn in clients:
            code, delivered = _end(conn)
            assert code == 200 and [row["message_id"] for row in delivered["notices"]] == [msg.message_id]
        eventually(lambda: _idle(parked))
