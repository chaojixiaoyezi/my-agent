"""原 socket 的送前绑定复核遇到 Gateway 关停时，只取消尚未开始的读。"""

import http.client
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from queue import Queue

import pytest

from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.tests import test_gateway_delegated_scope_contract as gateway_case
from agent_py_agent.tests.test_r4_parked_binding_delivery import _begin, _end, _idle
from agent_py_agent.tests.test_takeover_p1_notice_wire import eventually


@pytest.mark.parametrize("late_registration", [False, True], ids=["queued", "register-after-close"])
def test_gateway_close_cancels_queued_private_delivery_before_running_one_finishes(
    tmp_path, monkeypatch, late_registration,
):
    monkeypatch.setattr(gateway_case, "AgentConfig", partial(
        gateway_case.AgentConfig, gateway_http_max_request_workers=8, gateway_http_max_outstanding_requests=32,
        gateway_event_hub_ring_events=8, gateway_http_queue_timeout_seconds=40,
    ))
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        transport, store = server.server, server.admin_binding_publication
        parked = transport._deferred
        assert parked.resume_capacity >= 2
        assert transport.effective_capacity()["binding_delivery_workers"] == parked.resume_capacity
        # 单独把恢复执行器缩到 1 个工位，以确定性构造“1 条在跑 + 1 条尚在排队”的关停取消竞态。
        monkeypatch.setattr(transport._binding_delivery_executor, "_max_workers", 1)
        monkeypatch.setattr(store, "_can_observe", False)
        monkeypatch.setattr(store, "_observable", False)
        bind_admin_channel_identity(agent.home_paths.root, "feishu", "alice")
        conversation = "binding-stop"
        body = {"command": "/status", "conversation_id": conversation, "metadata": {"channel_chat_type": "p2p"}}

        def request():
            return _begin(stack, server, agent, "/control", "alice", "feishu", conversation, body)

        code, seed = _end(request())
        assert code == 200 and seed["task_status"]["user_role"] == "管理员"
        eventually(lambda: _idle(parked))
        monkeypatch.setattr(server.conversation_status_read_view, "refresh_interval_seconds", float("inf"))
        entered, release = threading.Event(), threading.Event()
        registration = threading.Event()
        captured = Queue()
        reads = []
        original_check, original_track = store.delivery_check, parked.track_binding_future

        def hold_first(version):
            reads.append(version)
            entered.set()
            assert release.wait(12)
            return original_check(version)

        def track(future):
            if late_registration and entered.is_set() and not future.running():
                captured.put(future)
                assert registration.wait(12)
                original_track(future)
            else:
                original_track(future)
                captured.put(future)

        def occupancy():
            with parked._lock:
                return parked._binding_running, parked._total, tuple(parked._owners.values())

        monkeypatch.setattr(store, "delivery_check", hold_first)
        monkeypatch.setattr(parked, "track_binding_future", track)
        with ThreadPoolExecutor(max_workers=1) as closer:
            try:
                first = request()
                running = captured.get(timeout=5)
                assert entered.wait(5) and running.running()
                second = request()
                queued = captured.get(timeout=5)
                assert not queued.running() and not queued.done()
                assert occupancy() == (2, 2, (2,))
                assert transport.effective_capacity()["resuming_http_responses"] == 2
                shutting_down = closer.submit(server.stop)
                eventually(lambda: parked._closing)
                registration.set()
                eventually(queued.cancelled)
                with pytest.raises(http.client.RemoteDisconnected):
                    second.getresponse()
                assert running.running() and occupancy() == (1, 1, (1,))
                assert transport.effective_capacity()["resuming_http_responses"] == 1
                assert len(reads) == 1
            finally:
                registration.set()
                release.set()
            code, result = _end(first)
            assert code == 200 and result["error_code"] == "CONVERSATION_STATUS_SCOPE_UNAVAILABLE"
            assert "task_status" not in result
            shutting_down.result(timeout=10)
        eventually(lambda: _idle(parked))
        assert transport.effective_capacity()["resuming_http_responses"] == 0
        assert running.done() and not running.cancelled() and len(reads) == 1
