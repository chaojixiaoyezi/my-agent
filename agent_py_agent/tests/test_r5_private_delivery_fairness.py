"""R5-F03 回归：私聊响应逐连接终验与回写使用独立有界并发恢复工位，慢客户端不拖垮其他 owner。"""
from __future__ import annotations

import json
import select
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial

import pytest

from agent_py_agent.agent.gateway_parts.bounded_http_server import current_deferred_watch
from agent_py_agent.agent.gateway_parts.conversation_status_view import admin_binding_read_view
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.tests import test_gateway_delegated_scope_contract as gateway_case
from agent_py_agent.tests.test_r4_parked_binding_delivery import _begin, _end, _idle
from agent_py_agent.tests.test_takeover_p1_notice_wire import append, eventually


def _force_portable(store, monkeypatch):
    monkeypatch.setattr(store, "_can_observe", False)
    monkeypatch.setattr(store, "_observable", False)
    assert not store.supports_hot_reads


def test_slow_private_client_a_write_never_causes_client_b_503(tmp_path, monkeypatch):
    """F03 红转绿核心回归：16 HTTP 工位派生 4 恢复工位时，A 写阻塞期间 B 立即拿 200，不排队超时 503。"""
    monkeypatch.setattr(
        gateway_case,
        "AgentConfig",
        partial(
            gateway_case.AgentConfig,
            gateway_http_max_request_workers=16,
            gateway_http_max_outstanding_requests=64,
            gateway_event_hub_ring_events=8,
            gateway_http_queue_timeout_seconds=1.5,
            gateway_http_socket_timeout_seconds=6.0,
        ),
    )
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        assert transport.max_request_workers == 16
        assert parked.resume_capacity == 4
        assert transport.effective_capacity()["binding_delivery_workers"] == 4
        _force_portable(store, monkeypatch)

        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        body_a = {"command": "/status", "conversation_id": "conv-a", "metadata": {"channel_chat_type": "p2p"}}
        body_b = {"command": "/status", "conversation_id": "conv-b", "metadata": {"channel_chat_type": "p2p"}}

        # 预热两个私聊会话，使快照就绪且稳定。
        code_a0, seed_a = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "conv-a", body_a))
        code_b0, seed_b = _end(_begin(stack, server, agent, "/control", "bob", "feishu", "conv-b", body_b))
        assert code_a0 == 200 and seed_a["task_status"]["user_role"] == "管理员"
        assert code_b0 == 200 and seed_b["task_status"]["user_role"] == "普通用户"
        monkeypatch.setattr(server.conversation_status_read_view, "refresh_interval_seconds", float("inf"))

        a_write_entered = threading.Event()
        a_write_release = threading.Event()
        delivery_threads: dict[str, str] = {}
        write_counts: dict[str, int] = {"alice": 0, "bob": 0}
        original_send = GatewayHTTPHandler._send_payload

        def controlled_send(handler, status, content_type, body):
            user = handler.headers.get("X-User-Id", "")
            if handler.path == "/control" and user in write_counts:
                write_counts[user] += 1
                delivery_threads[user] = threading.current_thread().name
                if user == "alice":
                    a_write_entered.set()
                    assert a_write_release.wait(10)
            return original_send(handler, status, content_type, body)

        monkeypatch.setattr(GatewayHTTPHandler, "_send_payload", controlled_send)
        # 确认 admin_binding ReadView 仅用于共享刷新，不接收任何 socket 发送回调（甚至未被私聊回写触发创建）。
        assert getattr(server, "_admin_binding_refresh_view", None) is None
        binding_view = admin_binding_read_view(server)
        view_submits = []
        original_submit = binding_view.submit_owner_read

        def record_binding_view_submit(owner, build, *, blocking=True):
            view_submits.append(owner)
            return original_submit(owner, build, blocking=blocking)

        monkeypatch.setattr(binding_view, "submit_owner_read", record_binding_view_submit)

        conn_a = _begin(stack, server, agent, "/control", "alice", "feishu", "conv-a", body_a)
        try:
            assert a_write_entered.wait(5), "客户端 A 未进入最终写回阶段"
            started_b = time.monotonic()
            conn_b = _begin(stack, server, agent, "/control", "bob", "feishu", "conv-b", body_b)
            code_b, res_b = _end(conn_b)
            elapsed_b = time.monotonic() - started_b
            assert code_b == 200 and res_b["task_status"]["user_role"] == "普通用户"
            assert elapsed_b < 1.2, f"B 应在 A 写阻塞期间立即返回 200，实际耗时 {elapsed_b:.3f}s"
            assert not a_write_release.is_set()
        finally:
            a_write_release.set()

        code_a, res_a = _end(conn_a)
        assert code_a == 200 and res_a["task_status"]["user_role"] == "管理员"
        eventually(lambda: _idle(parked))
        assert not parked._binding_futures
        assert write_counts == {"alice": 1, "bob": 1}
        assert delivery_threads["alice"].startswith("gateway-http-binding")
        assert delivery_threads["bob"].startswith("gateway-http-binding")
        assert delivery_threads["alice"] != delivery_threads["bob"]
        assert view_submits == [], f"admin_binding ReadView 不得承接 socket 发送：{view_submits}"


def test_private_delivery_succeeds_while_general_http_pool_is_full(tmp_path, monkeypatch):
    """普通 HTTP 请求池完全占满时，已停泊的私聊响应仍经独立并发恢复工位完成终验并回写。"""
    monkeypatch.setattr(
        gateway_case,
        "AgentConfig",
        partial(
            gateway_case.AgentConfig,
            gateway_http_max_request_workers=8,
            gateway_http_max_outstanding_requests=32,
            gateway_http_control_lane_workers=2,
            gateway_event_hub_ring_events=8,
            gateway_http_queue_timeout_seconds=10.0,
        ),
    )
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        _force_portable(store, monkeypatch)
        bind_admin_channel_identity(agent.home_paths.root, "feishu", "alice")
        body = {"command": "/status", "conversation_id": "priv-isolated", "metadata": {"channel_chat_type": "p2p"}}
        code, seed = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "priv-isolated", body))
        assert code == 200 and seed["task_status"]["user_role"] == "管理员"

        # 占满普通 _request_executor 的全部工位，验证私聊恢复工位完全不受影响。
        hold_general = threading.Event()
        general_entered = threading.Barrier(transport.max_request_workers + 1)

        def block_general():
            general_entered.wait(timeout=5)
            hold_general.wait(timeout=10)

        general_futures = [transport._request_executor.submit(block_general) for _ in range(transport.max_request_workers)]
        try:
            general_entered.wait(timeout=5)
            workers_seen = []
            real_check = store.delivery_check

            def observe_check(version):
                workers_seen.append(threading.current_thread())
                assert current_deferred_watch() is not None
                return real_check(version)

            monkeypatch.setattr(store, "delivery_check", observe_check)
            code, page = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "priv-isolated", body))
            assert code == 200 and page["task_status"]["user_role"] == "管理员"
            assert workers_seen
            assert all(t not in transport._request_executor._threads for t in workers_seen)
            assert all(t.name.startswith("gateway-http-binding") for t in workers_seen)
        finally:
            hold_general.set()
            for fut in general_futures:
                fut.result(timeout=5)
        eventually(lambda: _idle(parked))


def test_private_delivery_revocation_writes_zero_bytes_of_private_notice_body(tmp_path, monkeypatch):
    """撤权后在独立并发恢复工位上终验失败，原始私聊正文零字节写出，名额精确归零。"""
    monkeypatch.setattr(
        gateway_case,
        "AgentConfig",
        partial(
            gateway_case.AgentConfig,
            gateway_http_max_request_workers=16,
            gateway_http_max_outstanding_requests=64,
            gateway_event_hub_ring_events=8,
        ),
    )
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        _force_portable(store, monkeypatch)
        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        thread = agent.conversation_store.threads.get_or_create({
            "canonical_user_id": "alice",
            "channel": "feishu",
            "channel_user_id": "alice",
            "channel_conversation_id": "secret-conv",
        }).thread_id
        secret = append(agent, thread, "TOP_SECRET_ZERO_BYTE_PAYLOAD_991")

        reached, release = threading.Event(), threading.Event()
        raw_sent_bodies: list[bytes] = []
        original_check = store.delivery_check
        original_send = GatewayHTTPHandler._send_payload

        def pause_before_final_check(version):
            reached.set()
            assert release.wait(10)
            return original_check(version)

        def capture_send(handler, status, content_type, body):
            if handler.path == "/client/notices":
                raw_sent_bodies.append(bytes(body))
            return original_send(handler, status, content_type, body)

        monkeypatch.setattr(store, "delivery_check", pause_before_final_check)
        monkeypatch.setattr(GatewayHTTPHandler, "_send_payload", capture_send)

        notice_body = {
            "conversation_id": "secret-conv",
            "cursor_thread_id": thread,
            "metadata": {"channel_chat_type": "p2p"},
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            conn = _begin(stack, server, agent, "/client/notices", "alice", "feishu", "secret-conv", notice_body)
            result_future = pool.submit(_end, conn)
            try:
                assert reached.wait(5)
                assert remove_admin_channel_identity(home, "feishu", "alice")
            finally:
                release.set()
            status, payload = result_future.result(timeout=8)
        assert status == 403 and payload["error_code"] == "NOTICE_WAIT_OWNER_UNAVAILABLE"
        assert len(raw_sent_bodies) == 1
        assert secret.content.encode("utf-8") not in raw_sent_bodies[0]
        assert secret.message_id.encode("utf-8") not in raw_sent_bodies[0]
        eventually(lambda: _idle(parked))
        assert not parked._binding_futures


def test_private_delivery_submit_rejection_and_expiry_release_slot_exactly_once(tmp_path, monkeypatch):
    """提交拒绝或超时过期时，原 socket 仅写/关一次且 _binding_running 与 owner 名额精确归零。"""
    monkeypatch.setattr(
        gateway_case,
        "AgentConfig",
        partial(
            gateway_case.AgentConfig,
            gateway_http_max_request_workers=8,
            gateway_http_max_outstanding_requests=32,
            gateway_event_hub_ring_events=8,
        ),
    )
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        parked = transport._deferred
        _force_portable(store, monkeypatch)
        bind_admin_channel_identity(agent.home_paths.root, "feishu", "alice")
        body = {"command": "/status", "conversation_id": "reject-once", "metadata": {"channel_chat_type": "p2p"}}
        code, seed = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "reject-once", body))
        assert code == 200 and seed["task_status"]["user_role"] == "管理员"
        eventually(lambda: _idle(parked))

        # 1. 提交到独立恢复执行器抛出 RuntimeError 时，回 503 且精确归还一次名额。
        with monkeypatch.context() as patch:
            def refuse_submit(*_args, **_kwargs):
                raise RuntimeError("binding executor shutting down")

            patch.setattr(transport._binding_delivery_executor, "submit", refuse_submit)
            code, refused = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "reject-once", body))
            assert (code, refused["error_code"], refused["reason_code"]) == (
                503,
                "GATEWAY_HTTP_BUSY",
                "HTTP_RESUME_UNAVAILABLE",
            )
            assert "task_status" not in refused
        eventually(lambda: _idle(parked))

        # 2. 进入恢复工位时已超过 deadline + request_queue_timeout，回 503 且精确归还一次名额。
        original_run = transport._run_binding_delivery

        def expire_before_serve(response):
            response.deadline = time.monotonic() - transport.request_queue_timeout - 1.0
            return original_run(response)

        with monkeypatch.context() as patch:
            patch.setattr(transport, "_run_binding_delivery", expire_before_serve)
            code, expired = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "reject-once", body))
            assert (code, expired["error_code"], expired["reason_code"]) == (
                503,
                "GATEWAY_HTTP_BUSY",
                "HTTP_RESUME_UNAVAILABLE",
            )
            assert "task_status" not in expired
        eventually(lambda: _idle(parked))
        assert not parked._binding_futures

        # 3. 故障恢复后下一次正常私聊请求仍然成功。
        code, recovered = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "reject-once", body))
        assert code == 200 and recovered["task_status"]["user_role"] == "管理员"
        eventually(lambda: _idle(parked))


@pytest.mark.skipif(not hasattr(select, "kqueue"), reason="热见证对照需要 kqueue 平台")
def test_native_hot_witness_path_bypasses_portable_binding_executor(tmp_path, monkeypatch):
    """原生平台热见证路径仍走零额外文件 I/O 的热核验，不占用可移植并发恢复工位。"""
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        store, transport = server.admin_binding_publication, server.server
        assert store.supports_hot_reads
        bind_admin_channel_identity(agent.home_paths.root, "feishu", "alice")
        assert store.refresh() is not None
        body = {"command": "/status", "conversation_id": "hot-contrast", "metadata": {"channel_chat_type": "p2p"}}
        code, seed = _end(_begin(stack, server, agent, "/control", "alice", "feishu", "hot-contrast", body))
        assert code == 200 and seed["task_status"]["user_role"] == "管理员"
        # 热路径未启动任何 gateway-http-binding 线程。
        assert len(transport._binding_delivery_executor._threads) == 0
        eventually(lambda: _idle(transport._deferred))
        assert json.dumps(seed)
