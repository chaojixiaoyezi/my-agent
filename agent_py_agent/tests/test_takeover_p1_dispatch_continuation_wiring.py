"""生产请求循环、模型等待与独立控制的源接线回归。"""
from __future__ import annotations

import json
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service, request_worker
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.multiprocess_drain_runtime import GatewayDrainRuntime
from agent_py_agent.agent.gateway_parts.owner_retention import gateway_terminal_exists
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import read_model_wait_closeout
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_gateway_prepared_route_immutability import context as context


def wait_for(probe, label, *, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.01)
    raise AssertionError(label)


def post(server, headers, route, body):
    connection = HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=30)
    try:
        connection.request("POST", route, json.dumps(body), {**headers, "Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def physical_empty(executor):
    with executor._shutdown_lock:
        return not executor._threads


class _DrainObservedStop(threading.Event):
    def bind_foreground_blockers(self, callback):
        self.foreground_blockers = callback


@pytest.mark.parametrize("stop_mode", ["http-stop", "durable-watermark", "natural-host-stop"])
def test_production_loop_retires_request_slice_while_provider_and_stop_are_live(tmp_path, monkeypatch, stop_mode):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    configuration = AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False,
                                gateway_http_max_request_workers=128, gateway_http_control_lane_workers=2,
                                request_timeout=120, prompt_files=[],
                                gateway_worker_idle_retire_seconds=0.25)
    agent = SimpleAgent(configuration, tmp_path / "ws")
    profile_id = "60664404-af4b-42c6-823a-6d746796912a"
    execute_model_profile_operation(agent, "add", {"profile_id": profile_id, "profile": {
        "model_backend": "echo", "model_name": "isolated-echo", "transport": "offline", "capability": "agentic",
    }})
    execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    run_context = GatewayRunContext(agent, paths, tmp_path / "config.yaml")
    entered, release = threading.Event(), threading.Event()
    stop = _DrainObservedStop()
    model_threads, controls, dispatchers = [], [], []

    def held_backend(*_args, **_kwargs):
        model_threads.append(threading.current_thread())
        entered.set()
        release.wait()
        return ModelResponse(text="held provider returned", backend="echo")

    make_dispatcher = gateway_loops._RequestDispatcher.__init__

    def record_dispatcher(dispatcher, *args, **kwargs):
        make_dispatcher(dispatcher, *args, **kwargs)
        dispatchers.append(dispatcher)

    execute_stop = control_service.execute_client_turn_stop

    def observe_stop(*args, **kwargs):
        controls.append(threading.current_thread())
        return execute_stop(*args, **kwargs)

    monkeypatch.setattr(EchoBackend, "generate", held_backend)
    monkeypatch.setattr(gateway_loops._RequestDispatcher, "__init__", record_dispatcher)
    monkeypatch.setattr(control_service, "execute_client_turn_stop", observe_stop)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(configuration),
    ))
    loop = threading.Thread(target=gateway_loops._gateway_request_loop,
                            args=(run_context, paths, stop), name="production-slope-dispatch", daemon=True)
    server.start()
    loop.start()
    try:
        headers = {**GatewayClientCredentials(agent.home_paths.root).headers(),
                   "X-Channel": "chat", "X-User-Id": "local-agent"}
        status, accepted = post(server, headers, "/ask", {
            "prompt": "hold one offline provider operation", "conversation_id": "slope-turn",
            "delivery_intent": "queue",
        })
        assert status < 300 and accepted.get("request_id"), accepted
        rid = accepted["request_id"]
        path = paths.processing / f"{rid}.json"
        if not entered.wait(30):
            observed = {p.name: p.read_text() for d in (paths.inbox, paths.processing, paths.responses)
                        for p in (d / path.name,) if p.is_file()}
            raise AssertionError(("provider_not_entered", accepted, observed, loop.is_alive()))
        dispatcher, = dispatchers
        assert dispatcher._continuations is not None
        assert dispatcher._continuations._ready_executor is dispatcher._ready_executor
        assert dispatcher._ready_executor._max_workers == min(dispatcher._executor._max_workers, 4)
        wait_for(lambda: physical_empty(dispatcher._executor), "parked provider retained its parent worker")
        assert len(model_threads) == 1 and model_threads[0].is_alive()
        marker = read_model_wait_closeout(json.loads(path.read_text()))
        assert marker and marker["phase"] == "prepared"
        assert server.server.effective_capacity()["max_request_workers"] == 128

        if stop_mode == "natural-host-stop":
            stop.set()
            wait_for(lambda: dispatcher._continuations._draining, "stop did not close continuation admission")
            pending = json.loads(path.read_text())
            assert read_model_wait_closeout(pending)["phase"] == "prepared"
            assert stop.foreground_blockers() == [{
                "reason": "foreground_turn_unsettled", "ref": rid, "side_effect_state": "unknown",
                "execution_attempt_id": pending["execution_attempt_id"], "lease_epoch": pending["lease_epoch"],
            }]
            assert not gateway_terminal_exists(paths, path.name)
            assert loop.is_alive()
            release.set()
            wait_for(lambda: gateway_terminal_exists(paths, path.name), "natural drain did not commit original response")
            terminal = json.loads((paths.terminal / path.name).read_text())["terminal_response"]
            assert terminal["status"] == "done"
            assert terminal.get("runtime_reason") != "user_stop"
            assert len(model_threads) == 1
            return

        if stop_mode == "http-stop":
            status, receipt = post(server, headers, "/client/turn-stop", {
                "conversation_id": "slope-turn", "message_id": "slope-stop", "expected_turn_id": rid,
            })
            assert status in (200, 202) and receipt.get("receipt_id"), (status, receipt)
            assert len(controls) == 1 and controls[0].name.startswith("gateway-http-stop")
            assert controls[0] is not model_threads[0]
        else:
            from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic

            # 模拟另一个进程提交原取消事实，仅变更规范文件，不发送进程内提示。
            update_json_file_atomic(path, lambda row: {**row, "cancel_requested": True, "turn_phase": "closing"},
                                    require_existing=True)
            assert not controls

        def stopped_while_physical_work_is_held():
            record = read_model_wait_closeout(json.loads(path.read_text()))
            return record and record["phase"] == "stop"

        wait_for(stopped_while_physical_work_is_held, "protected stop readiness did not record the original attempt")
        assert not gateway_terminal_exists(paths, path.name)
        assert model_threads[0].is_alive() and not release.is_set()
        release.set()
        wait_for(lambda: gateway_terminal_exists(paths, path.name), "released provider did not reach terminal")
        assert len(model_threads) == 1
    finally:
        release.set()
        stop.set()
        loop.join(30)
        server.stop()
        assert not loop.is_alive()
        assert not stop.foreground_blockers()


def test_positive_count_keeps_original_p6_request_pool(context):
    runtime = GatewayDrainRuntime(context)
    agent = SimpleNamespace(config=context.config, home_paths=home_paths(context.home_root))
    original = GatewayRunContext(agent, context.paths, Path("fixture.yaml"),
                                 coordinator_worker_count=context.worker_count,
                                 control_plane=context, drain_runtime=runtime)
    dispatcher = gateway_loops._RequestDispatcher(original, context.paths)
    try:
        assert dispatcher._continuations is None and dispatcher._ready_executor is None
        assert dispatcher._executor._max_workers == dispatcher.limits.global_inflight
        assert dispatcher._drain_group is runtime._resources["gateway/request-pool"]
        assert dispatcher._drain_group.owner is dispatcher._executor
        assert dispatcher._admission_gate._runtime_takeover is context.controller()
        assert runtime._admission_origins[0][0] is dispatcher._admission_gate
    finally:
        dispatcher.shutdown()


def test_completed_continuations_get_bounded_preference_per_owner(tmp_path, monkeypatch):
    from concurrent.futures import Future

    from agent_py_agent.agent.concurrency.work_item_pool import ParkedFutureGroup
    from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
    from agent_py_agent.agent.gateway_parts.request_continuation import (
        GatewayRequestContinuations,
        _RequestContinuation,
    )

    reactor = GatewayRequestContinuations(None, max_running=2, max_owner_running=1)
    monkeypatch.setattr(reactor, "_schedule_observer", lambda: None)

    def request(name, owner="active", parked=None):
        path = tmp_path / f"{name}.json"
        claim = GatewayClaim(path, name, f"attempt-{name}", 1, f"lease-{name}")
        path.write_text(json.dumps({
            "id": name, "status": "processing", "execution_attempt_id": claim.execution_attempt_id,
            "lease_epoch": claim.lease_epoch, "lease_owner": claim.lease_owner,
        }), encoding="utf-8")
        return _RequestContinuation(claim, None, owner, parked=parked)

    def ready_probe(item):
        reactor._enqueue(item, "probe")
        assert reactor._pick() == (item, "probe")
        reactor._reserve(item, "probe")
        reactor._advance(item, "probe")

    held = request("held")
    reactor._reserve(held, "body")
    fresh_first, fresh_second = request("fresh-first"), request("fresh-second")
    other = request("other-owner", owner="other")
    for item in (fresh_first, fresh_second, other):
        reactor._enqueue(item, "body")

    unfinished = Future()
    timer = ParkedFutureGroup((unfinished,))
    timer.deadline = time.monotonic() - 1
    timer_item = request("timer-only", parked=timer)
    ready_probe(timer_item)
    completed = []
    for i in range(3):
        future = Future()
        group = ParkedFutureGroup((future,))
        future.set_result(object())
        item = request(f"complete-{i}", parked=group)
        completed.append(item)
        ready_probe(item)

    # 即使业务位已满，第二个 owner 仍有同一个原全局 runnable 位可用。
    assert reactor._pick() == (other, "body")
    reactor._reserve(other, "body")
    assert reactor._pick() is None
    reactor._release(other)
    assert reactor._pick() is None
    reactor._release(held)
    for expected in (*completed[:2], fresh_first, completed[2], fresh_second, timer_item):
        assert reactor._pick() == (expected, "body")
        reactor._reserve(expected, "body")
        assert reactor._pick() is None
        reactor._release(expected)
    assert not reactor._body_by_owner and not reactor._eligible
    assert not unfinished.done()


def test_review_lanes_wake_on_dedicated_commit_topics(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.request_event_hub import (
        bind_hub,
        hub_from_config,
        notify_committed,
        unbind_hub,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    hub = hub_from_config(AgentConfig(gateway_event_hub_ring_events=8))
    assert hub is not None
    bind_hub(paths, hub)
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=paths))
    workers = []
    try:
        for site, kind in ((gateway_loops._PROJECTION_SITE, "terminal"), (gateway_loops._RECONCILE_SITE, "input")):
            first, next_iteration = threading.Event(), threading.Event()

            def step():
                if first.is_set():
                    next_iteration.set()
                first.set()
                return 60.0

            worker = threading.Thread(target=lanes._run, args=(site, step), daemon=True)
            workers.append(worker)
            worker.start()
            assert first.wait(5)
            notify_committed(paths, "request-for-maintenance", kind)
            assert next_iteration.wait(5), kind
            # 当前车道的回调关闭在 finally，下一车道再用独立订阅。
            lanes._stop.set()
            worker.join(5)
            assert not worker.is_alive()
            lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=paths))
    finally:
        lanes._stop.set()
        for worker in workers:
            worker.join(5)
        unbind_hub(paths, hub)
        hub.close()


def test_missing_policy_and_real_maintenance_failures_have_separate_counts():
    from agent_py_agent.agent.user_space.owner_maintenance import OwnerMaintenanceResult

    missing = OwnerMaintenanceResult(
        True, "policy_missing", apply_outcome="refused", reasons=("MEMORY_RETENTION_POLICY_MISSING@policy",),
    )
    storage = OwnerMaintenanceResult(
        True, "policy_unavailable", apply_outcome="refused", reasons=("OWNER_STORAGE_UNREADABLE@entry",),
    )
    mixed = OwnerMaintenanceResult(
        True, "policy_missing", apply_outcome="refused",
        reasons=(*missing.reasons, *storage.reasons),
    )
    summary = gateway_loops._maintenance_summary([missing, storage, mixed], 3)
    assert summary["policy_missing"] == 2
    assert summary["refused"] == 3
    assert summary["failed"] == 2


def test_history_wait_sweep_requires_actual_cold_owner_coverage(tmp_path):
    from dataclasses import asdict

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.gateway_parts.control_plane import GatewayControlPlane
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.multiprocess_control_target import (
        authenticated_control_store,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.request_context import maintain_gateway_history_repairs
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.agent.gateway_parts.request_ready_index import select_ready_requests
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    home = tmp_path / "home"
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    config = AgentConfig(gateway_event_hub_ring_events=0)
    control = GatewayControlPlane(config, home, paths, 1, "cold")
    # 空网关和重启中的空观察都走被动读；投影只由之后的原请求写者发布。
    for _ in range(2):
        gateway_loops._GatewayHistoryWaitSweep().step(paths, control)
        assert not (paths.root / "request-ready.sqlite3").exists()
    owner = OwnerIdentity.provider_user("feishu", "original")
    cold = authenticated_control_store(config, home, owner)
    store = ConversationStore(cold.storage.root)
    thread = store.threads.create().thread_id
    store.messages.append({"thread_id": thread, "role": "user", "content": "必须先覆盖的原文"})
    revision = [None, list(store.messages.history_revision(thread)[1])]
    request_id = "cold-wait"
    pending = paths.inbox / f"{request_id}.json"
    payload = {
        "id": request_id, "kind": "ask", "status": "pending", "goal": "ask",
        "owner_id": resolve_owner_home(home, owner).owner_id,
        REQUEST_OWNER_KEY: asdict(owner),
        "history_preparation_episode": {
            "schema_version": "gateway_history_preparation_episode.v1",
            "request_id": request_id, "thread_id": thread, "status": "waiting",
            "wait_generation": 1, "episode_id": "episode", "required_revision": revision,
        },
    }
    write_json_file_atomic(pending, payload)
    gateway_loops._GatewayHistoryWaitSweep().step(paths, control)
    assert read_json_file(pending)["history_preparation_episode"]["status"] == "waiting"
    assert not select_ready_requests(paths.inbox).candidates
    assert claim_request(paths, pending) is None

    assert maintain_gateway_history_repairs() >= 1
    # 新实例没有前一轮的 cursor、通知或内存请求。覆盖证明和停放请求均由原盘恢复。
    gateway_loops._GatewayHistoryWaitSweep().step(paths, control)
    episode = read_json_file(pending)["history_preparation_episode"]
    assert episode["status"] == "active" and episode["wait_generation"] == 1
    assert episode["last_observation"] == {"status": "ready", "covered_revision": revision, "wait_generation": 1}
    assert select_ready_requests(paths.inbox).candidates[0][0] == pending
