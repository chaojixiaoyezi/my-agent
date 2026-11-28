"""在原通知 socket 核实私聊归属、分段准入、撤权与最后一跳发送。"""
import http.client
import json
import os
import select
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers, request_event_hub
from agent_py_agent.agent.gateway_parts.bounded_http_server import current_deferred_watch
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
from agent_py_agent.agent.user_space.admin_channel_identity import (
    admin_channel_identities_path,
    bind_admin_channel_identity,
)
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post
from agent_py_agent.tests.test_r4_admin_binding_publication import _child
from agent_py_agent.tests.test_takeover_p1_notice_wire import append, eventually

native = pytest.mark.skipif(not hasattr(select, "kqueue"), reason="此平台没有 vnode 通知")


@pytest.fixture
def notice_hub(monkeypatch):
    from agent_py_agent.tests import test_gateway_delegated_scope_contract as fixture

    monkeypatch.setattr(fixture, "AgentConfig", partial(fixture.AgentConfig, gateway_event_hub_ring_events=8))


def _thread(agent, user):
    bind_admin_channel_identity(agent.home_paths.root, "feishu", user)
    return agent.conversation_store.threads.get_or_create({
        "canonical_user_id": user, "channel": "feishu", "channel_user_id": user,
        "channel_conversation_id": user,
    }).thread_id


def _without_observable(store, monkeypatch):
    monkeypatch.setattr(store, "_can_observe", False)
    monkeypatch.setattr(store, "_observable", False)
    assert store.current() is None and not store.supports_hot_reads


def _body(user, thread, **options):
    return {"conversation_id": user, "cursor_thread_id": thread,
            "metadata": {"channel_chat_type": "p2p"}, **options}


def _post_notices(server, agent, user, body):
    return _post(server, agent, "/client/notices", body, user=user, conversation=user)


def _begin(server, agent, user, body):
    conn = http.client.HTTPConnection(*server.server.server_address, timeout=16)
    try:
        headers = authenticated_headers(agent.home_paths.root, user=user, channel="feishu")
        headers.update({"Content-Type": "application/json", "X-Conversation-Id": user})
        conn.request("POST", "/client/notices", json.dumps(body), headers=headers)
    except BaseException:
        conn.close()
        raise
    return conn


def _end(conn):
    with conn.getresponse() as response:
        return response.status, json.loads(response.read())


def _owners(parked):
    with parked._lock:
        return dict(parked._owners)


def _owns_hint_source(agent, hub):
    key = str(agent.conversation_store.storage.root)
    with request_event_hub._notice_targets_lock:
        target = request_event_hub._notice_targets.get(key)
        return target is not None and target[0]() is hub and target[1] == "local/main"


@native
def test_native_private_empty_and_wake_use_actual_owner_without_identity_file_io(tmp_path, monkeypatch, notice_hub):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        thread = _thread(agent, "alice")
        publication = server.admin_binding_publication
        assert publication.refresh() is not None and publication.current() is not None
        status, seed = _post_notices(server, agent, "alice", _body("alice", thread))
        assert status == 200 and seed["thread_id"] == thread
        body = _body("alice", thread, after=seed["cursor"], event_after=seed["event_cursor"],
                     event_stream_id=seed["event_stream_id"])
        leaf = admin_channel_identities_path(agent.home_paths.root).name
        in_handler = threading.local()
        opens, checks, published = [], [], []
        real_post, real_open = GatewayHTTPHandler.do_POST, os.open
        real_check = publication.delivery_check
        hub = server.request_event_hub
        publish = hub.publish

        def post(handler):
            in_handler.active = True
            try:
                return real_post(handler)
            finally:
                in_handler.active = False

        def observe(path, *args, **kwargs):
            if getattr(in_handler, "active", False) and isinstance(path, (str, bytes, os.PathLike)):
                if os.path.basename(os.fsdecode(path)) == leaf:
                    opens.append(os.fsdecode(path))
            return real_open(path, *args, **kwargs)

        def check(version):
            checks.append(version)
            return real_check(version)

        def note(topic, *args, **kwargs):
            if topic[0] == "notice":
                published.append(topic)
            return publish(topic, *args, **kwargs)

        monkeypatch.setattr(GatewayHTTPHandler, "do_POST", post)
        monkeypatch.setattr(os, "open", observe)
        for name in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
            supported = getattr(os, name)
            if real_open in supported:
                monkeypatch.setattr(os, name, {*supported, observe})
        monkeypatch.setattr(publication, "delivery_check", check)
        monkeypatch.setattr(hub, "publish", note)
        status, idle = _post_notices(server, agent, "alice", body)
        assert status == 200 and idle["ok"] and not idle["notices"]
        with closing(_begin(server, agent, "alice", dict(body, wait=12))) as conn:
            eventually(lambda: _owners(server.server._deferred) == {"local/main": 1}
                       and hub.has_subscribers(("notice", "local/main")) and _owns_hint_source(agent, hub))
            message = append(agent, thread, "原管理员会话的真实通知")
            status, page = _end(conn)
        assert status == 200 and [row["message_id"] for row in page["notices"]] == [message.message_id]
        assert ("notice", "local/main") in published and opens == [] and checks == []
        eventually(lambda: not _owners(server.server._deferred))


@pytest.mark.parametrize("hot", [pytest.param(True, marks=native), False], ids=["native", "canonical"])
def test_cli_revocation_after_page_build_drops_body_on_original_sender(tmp_path, monkeypatch, hot):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        thread = _thread(agent, "alice")
        secret = append(agent, thread, "private-cli-revocation")
        store = server.admin_binding_publication
        if not hot:
            _without_observable(store, monkeypatch)
        assert store.refresh() is not None
        config = tmp_path / "cli.yaml"
        config.write_text(f"my_agent_home: {agent.home_paths.root}\nmy_agent_owner_provider: local\nmy_agent_owner_kind: main\n")
        reached, release = threading.Event(), threading.Event()
        sequence = []
        transport = server.server
        resume, check, send = transport._resume_deferred_http, store.delivery_check, GatewayHTTPHandler._send_payload

        def hold(response):
            reached.set()
            assert release.wait(35)
            return resume(response)

        def checked(version):
            sequence.append(("check", threading.get_ident(), current_deferred_watch()))
            return check(version)

        def sent(handler, *args):
            if handler.path == "/client/notices":
                sequence.append(("send", threading.get_ident(), current_deferred_watch()))
            return send(handler, *args)

        monkeypatch.setattr(transport, "_resume_deferred_http", hold)
        monkeypatch.setattr(store, "delivery_check", checked)
        monkeypatch.setattr(GatewayHTTPHandler, "_send_payload", sent)
        with ThreadPoolExecutor(1) as executor:
            result = executor.submit(_post_notices, server, agent, "alice", _body("alice", thread))
            try:
                assert reached.wait(6)
                command = _child("-m", "agent_py_agent", "--config", config, "admin", "identities", "remove", "feishu:alice")
                assert "已解除 feishu:alice 的管理员身份" in command.stdout
            finally:
                release.set()
            status, denied = result.result(10)
        assert status == 403 and denied["error_code"] == "NOTICE_WAIT_OWNER_UNAVAILABLE"
        assert secret.content not in json.dumps(denied) and secret.message_id not in json.dumps(denied)
        assert [op for op, _, _ in sequence] == (["send"] if hot else ["check", "send"])
        assert sequence[-1][2] is not None
        if not hot:
            assert sequence[0][1] == sequence[1][1] and sequence[0][2] is sequence[1][2]


@pytest.mark.parametrize("ending", ["disconnect", "timeout", "source_unavailable"])
def test_unticketed_actor_quota_and_failed_source_never_read_owner(tmp_path, monkeypatch, ending):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        thread = _thread(agent, "alice")
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        _without_observable(store, monkeypatch)
        monkeypatch.setattr(parked, "owner_capacity", 1)
        monkeypatch.setattr(transport, "request_socket_timeout", 2 if ending == "timeout" else 10)
        reached, release = threading.Event(), threading.Event()
        reads = []
        read = http_handlers.read_gateway_client_notices

        def missing():
            reached.set()
            assert release.wait(12)
            return None

        def observe(*args, **kw):
            reads.append(kw["scope"].user_id)
            return read(*args, **kw)

        monkeypatch.setattr(store, "refresh", missing)
        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", observe)
        body = _body("alice", thread)
        with closing(_begin(server, agent, "alice", body)) as conn:
            try:
                assert reached.wait(5)
                assert _owners(parked) == {json.dumps(("private_identity", "feishu", "alice")): 1}
                status, denied = _post_notices(server, agent, "alice", body)
                assert status == 503 and denied["error_code"] == "GATEWAY_HTTP_PARK_LIMIT"
                if ending == "disconnect":
                    conn.close()
                elif ending == "timeout":
                    status, denied = _end(conn)
                    assert status == 503 and denied["error_code"] == "GATEWAY_HTTP_RESUME_UNAVAILABLE"
                else:
                    release.set()
                    status, denied = _end(conn)
                    assert not denied["ok"] and denied["error_code"] == "NOTICE_WAIT_OWNER_UNAVAILABLE"
                eventually(lambda: not _owners(parked))
            finally:
                release.set()
        assert reads == []


def test_two_private_admins_share_real_quota_before_reading_second_owner_page(tmp_path, monkeypatch, notice_hub):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        alice = _thread(agent, "alice")
        bob = _thread(agent, "bob")
        _without_observable(server.admin_binding_publication, monkeypatch)
        parked = server.server._deferred
        monkeypatch.setattr(parked, "owner_capacity", 1)
        status, seed = _post_notices(server, agent, "alice", _body("alice", alice))
        assert status == 200 and seed["thread_id"] == alice
        eventually(lambda: not _owners(parked))
        requests = []
        read = http_handlers.read_gateway_client_notices

        def observe(*args, **kw):
            requests.append(kw["scope"].user_id)
            return read(*args, **kw)

        before_release, allow_release = threading.Event(), threading.Event()
        finish = parked.finished
        bob_actor = json.dumps(("private_identity", "feishu", "bob"))

        def hold_refused_completion(response):
            try:
                if response.owner_id == bob_actor:
                    before_release.set()
                    assert allow_release.wait(10)
            finally:
                finish(response)

        monkeypatch.setattr(parked, "finished", hold_refused_completion)
        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", observe)
        body = _body("alice", alice, wait=12, after=seed["cursor"], event_after=seed["event_cursor"],
                     event_stream_id=seed["event_stream_id"])
        with closing(_begin(server, agent, "alice", body)):
            eventually(lambda: _owners(parked) == {"local/main": 1}
                       and server.request_event_hub.has_subscribers(("notice", "local/main")))
            try:
                code, refusal = _post_notices(server, agent, "bob", _body("bob", bob))
                assert code == 503 and refusal["error_code"] == "GATEWAY_HTTP_PARK_LIMIT"
                assert before_release.wait(5)
                assert "bob" not in requests and _owners(parked).get("local/main") == 1
            finally:
                allow_release.set()
            eventually(lambda: _owners(parked) == {"local/main": 1})
            assert "bob" not in requests
        eventually(lambda: not _owners(parked))
        code, fresh = _post_notices(server, agent, "bob", _body("bob", bob))
        assert code == 200 and fresh["thread_id"] == bob and "bob" in requests


@pytest.mark.parametrize("revoke", [False, True], ids=["stable", "revoked_during_final_read"])
def test_slow_final_private_binding_read_leaves_general_http_workers_available(tmp_path, monkeypatch, revoke):
    from agent_py_agent.tests import test_gateway_delegated_scope_contract as fixture

    monkeypatch.setattr(fixture, "AgentConfig", partial(fixture.AgentConfig, gateway_http_max_request_workers=4))
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        thread = _thread(agent, "alice")
        secret = append(agent, thread, "同一条通知仅交给原授权请求")
        store, transport = server.admin_binding_publication, server.server
        _without_observable(store, monkeypatch)
        reached, release = threading.Event(), threading.Event()
        final_workers = []
        read = store._read

        def slow_read():
            if current_deferred_watch() is not None:
                final_workers.append(threading.current_thread())
                reached.set()
                assert release.wait(12)
            return read()

        monkeypatch.setattr(store, "_read", slow_read)
        with ThreadPoolExecutor(1) as requests:
            request = requests.submit(_post_notices, server, agent, "alice", _body("alice", thread))
            try:
                assert reached.wait(5) and not request.done()
                code, menu = _post(server, agent, "/client/models",
                                   {"operation": "list", "conversation_id": "ordinary"},
                                   user="local-agent", channel="chat", conversation="ordinary")
                assert code == 200 and menu["ok"] and not request.done()
                assert transport._deferred.resume_capacity == 1
                code, ordinary = _post(server, agent, "/client/notices", {"conversation_id": "ordinary"},
                                       user="local-agent", channel="chat", conversation="ordinary")
                assert code == 200 and ordinary["ok"] and not request.done()
                assert all(worker not in transport._request_executor._threads for worker in final_workers)
                if revoke:
                    config = tmp_path / "cli.yaml"
                    config.write_text(f"my_agent_home: {agent.home_paths.root}\nmy_agent_owner_provider: local\nmy_agent_owner_kind: main\n")
                    command = _child("-m", "agent_py_agent", "--config", config, "admin", "identities", "remove", "feishu:alice")
                    assert "已解除 feishu:alice 的管理员身份" in command.stdout
            finally:
                release.set()
            code, result = request.result(6)
        if revoke:
            assert code == 403 and result["error_code"] == "NOTICE_WAIT_OWNER_UNAVAILABLE"
            assert secret.message_id not in json.dumps(result) and secret.content not in json.dumps(result, ensure_ascii=False)
        else:
            assert code == 200 and [row["message_id"] for row in result["notices"]] == [secret.message_id]
        eventually(lambda: not _owners(transport._deferred))
