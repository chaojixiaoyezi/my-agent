"""2.6 使用真实 HTTP 入队、调度执行池与本地供应商，验证持久重排后的让槽。"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter
from dataclasses import dataclass, replace
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.agent_core import tool_model_generation
from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.backends import gateway_helpers
from agent_py_agent.agent.backends import provider_backoff as pb
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import recovery, request_context, request_execution
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.gateway_pending_samples import pending_samples


class _Clock:
    def __init__(self):
        self.now = time.time()
        self.ticks = time.monotonic()

    def time(self):
        return self.now

    def advance_to(self, when):
        assert when >= self.now
        self.ticks += when - self.now
        self.now = when

    def __getattr__(self, name):
        return getattr(time, name)


class _ModelEndpoint(BaseHTTPRequestHandler):
    def do_POST(self):
        endpoint = self.server
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload.get("messages", ())
        marker = next((name for message in reversed(messages) if message["role"] == "user"
                       for name in ("alpha-wire", "beta-wire", "other-wire", "peer-wire", "independent-wire")
                       if name in str(message["content"])), "aux")
        with endpoint.guard:
            endpoint.attempts.append(marker)
            endpoint.request_events.append({"marker": marker, "opened_at": time.monotonic()})
            endpoint.models[marker] = payload["model"]
            fail = marker == "alpha-wire" and endpoint.fail_alpha
            probe = marker == "alpha-wire" and not fail and endpoint.pause_probe
        if marker == "other-wire":
            endpoint.peer_observed.set()
        if probe:
            endpoint.probe_entered.set()
            if not endpoint.probe_release.wait(30):
                self.send_error(500, "test probe release timeout")
                return
        if not fail:
            with endpoint.guard:
                endpoint.effects[marker] += 1
        if fail:
            status, response = 503, {"error": {"message": "synthetic service unavailable", "type": "server_error"}}
        else:
            status, response = 200, {
                "id": "local-result", "object": "chat.completion", "created": 1, "model": "wire-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "确实完成。"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        with endpoint.guard:
            endpoint.response_events.append({"marker": marker, "status": status, "responded_at": time.monotonic()})
        raw = json.dumps(response, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


@dataclass
class _World:
    gateway: GatewayHTTPServer
    agent: SimpleAgent
    paths: object
    dispatcher: gateway_loops._RequestDispatcher
    endpoint: ThreadingHTTPServer
    clock: _Clock
    display_before_failure: str = ""

    def post(self, path, payload, *, user):
        client = HTTPConnection(*self.gateway.server.server_address, timeout=10)
        try:
            client.request("POST", path, json.dumps(payload),
                headers={"X-Gateway-Token": "local-wire-test", "X-User-Id": user, "X-Channel": "feishu"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def ask(self, marker, *, user="owner-a", conversation="same-chat"):
        status, data = self.post("/ask", {
            "goal": marker, "conversation_id": conversation, "delivery_intent": "queue",
            "metadata": {"message_id": marker},
        }, user=user)
        assert status == 202, data
        return data["request_id"]

    def stop(self, request_id, pending, *, user="owner-a", conversation="same-chat"):
        status, data = self.post("/client/turn-stop", {
            "message_id": f"stop-{request_id}", "conversation_id": conversation,
            "thread_id": pending["conversation_claim"]["thread_id"], "expected_turn_id": request_id,
        }, user=user)
        assert status == 200 and data["queued_cancelled"] == 1, data

    def pending(self, request_id):
        return read_json_file(self.paths.inbox / f"{request_id}.json")

    def terminal(self, request_id):
        return read_json_file(self.paths.terminal / f"{request_id}.json")

    def submit(self, *, first_probe_only=False):
        limits = self.dispatcher.limits
        if first_probe_only:
            limits = replace(limits, global_inflight=1)
        return rw.dispatch_pending_requests(self.paths, limits, self.dispatcher._submit)

    def collect(self, *, deadline=None):
        with self.dispatcher._future_gate:
            futures = tuple(self.dispatcher._request_futures.items())
        for future, _claim in futures:
            try:
                timeout = 10 if deadline is None else max(0, min(10, deadline - time.monotonic()))
                future.result(timeout=timeout)
            except TimeoutError:
                pytest.fail(f"worker outlived slot release bound; model requests: {self.endpoint.attempts!r}")
        self.dispatcher._collect_request_futures()
        assert rw.admission.snapshot()["total"] == 0

    def dispatch(self):
        count = self.submit()
        self.collect()
        return count



    def retry_history_preparation(self, request_id, deadline, *, first_probe_only=False, predecessor=None):
        queued = self.pending(request_id)
        if queued.get("deferred_reason") != "GATEWAY_HISTORY_INDEX_PENDING":
            return False
        assert queued["history_preparation_retry_count"] >= 1
        if predecessor is not None:
            for key in ("id", "user_id", "conversation", "conversation_claim",
                        "runtime_authority", "active_turn_recovery"):
                assert queued[key] == predecessor[key], key
            previous_pin = predecessor["active_turn_recovery"]["provider_pin_execution"]
            next_pin = queued["pending_admission_attempt"]
            assert next_pin["request_id"] == request_id
            assert next_pin["execution_attempt_id"] != previous_pin["execution_attempt_id"]
            assert next_pin["lease_epoch"] == queued["lease_epoch"] > previous_pin["lease_epoch"]
        # 此 wire 手动派送，没有生产后台循环。Tick 真实维修入口，不改待办/规范原文。
        self.collect(deadline=deadline)
        while recovery.history_preparation_waiting(self.pending(request_id)):
            remaining = deadline - time.monotonic()
            assert remaining > 0, "history preparation outlived the original wire deadline"
            request_context.maintain_gateway_history_repairs(limit=4)
            self.dispatcher._history_wait.step(self.paths, self.agent)
            request_context.history_repair_worker_idle(min(0.05, remaining))
        assert time.monotonic() < deadline, "history preparation outlived the original wire deadline"
        assert self.submit(first_probe_only=first_probe_only) == 1
        return True

    def finish_history_preparation(self, request_id):
        deadline = time.monotonic() + 10
        while self.retry_history_preparation(request_id, deadline):
            self.collect(deadline=deadline)

    def wait_for_provider_probe(self, request_id, predecessor, *, seconds):
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if self.endpoint.probe_entered.wait(min(0.025, remaining)):
                return True
            self.retry_history_preparation(request_id, deadline, first_probe_only=True, predecessor=predecessor)
        return self.endpoint.probe_entered.is_set()

    def restart(self, monkeypatch):
        self.dispatcher.shutdown()
        self.gateway.stop()
        _reset_runtime(monkeypatch, self.clock)
        self.agent = SimpleAgent(self.agent.config, self.agent.root)
        assert gateway_paths(self.agent) == self.paths
        bindings = GatewayHTTPServerParams(agent=self.agent, auth_middleware=self.gateway.auth_middleware)
        self.gateway = GatewayHTTPServer(0, self.paths, params=bindings)
        self.gateway.start()
        self.dispatcher = gateway_loops._RequestDispatcher(
            GatewayRunContext(self.agent, self.paths, self.agent.root / "test.yaml"), self.paths)



def _reset_runtime(monkeypatch, clock):
    shared = pb.ProviderBackoff(clock=lambda: clock.ticks, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", shared)
    # Donor 在逻辑回合模块保存独立导入的共享表引用。修版物理传输读取原定义。
    if hasattr(retry, "SHARED_PROVIDER_BACKOFF"):
        monkeypatch.setattr(retry, "SHARED_PROVIDER_BACKOFF", shared)
    monkeypatch.setattr(rw, "admission", rw.GatewayAdmission())
    monkeypatch.setattr(gateway_loops, "admission", rw.admission)



def _configure_profile(agent, profile_id, model, endpoint, credential, operation):
    added = execute_model_profile_operation(agent, "add", {"profile_id": profile_id, "profile": {
        "model_backend": "openai_compatible", "model_name": model,
        "api_base": endpoint, "api_key": credential, "model_context_window_tokens": 200_000,
    }})
    assert added["ok"], added
    chosen = execute_model_profile_operation(agent, operation, {"profile_id": profile_id})
    assert chosen["ok"], chosen


@pytest.fixture
def wire(tmp_path, monkeypatch, request):
    clock = _Clock()
    for module in (rw, recovery, retry, request_execution, pb):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(retry, "apply_retry_jitter", lambda seconds: seconds)
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _policy=None: (45.0,))
    _reset_runtime(monkeypatch, clock)
    # 仍走真实 HTTP，仅去掉传输自带多枪阶梯，隔离要验证的回合让槽周期。
    monkeypatch.setattr(gateway_helpers, "_RETRYABLE_HTTP_DELAYS_SECONDS", ())

    endpoint = ThreadingHTTPServer(("127.0.0.1", 0), _ModelEndpoint)
    endpoint.fail_alpha = True
    endpoint.guard = threading.Lock()
    endpoint.attempts = []
    endpoint.request_events = []
    endpoint.response_events = []
    endpoint.effects = Counter()
    endpoint.models = {}
    endpoint.pause_probe = False
    endpoint.probe_entered = threading.Event()
    endpoint.probe_release = threading.Event()
    endpoint.peer_observed = threading.Event()
    model_thread = threading.Thread(target=endpoint.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    model_thread.start()
    config = AgentConfig(
        my_agent_home=str(tmp_path / "home"),
        model_backend="openai_compatible", model_name="wire-model", api_key="test-only",
        api_base=f"http://127.0.0.1:{endpoint.server_port}/v1",
        stream_enabled=False, enable_tools=False, enable_self_learning=False, model_retry_backoff_seconds=[],
        provider_in_slot_backoff_max_seconds=30.0,
        gateway_global_inflight_limit=getattr(request, "param", 1),
        gateway_user_inflight_limit=getattr(request, "param", 1),
        gateway_per_user_owner_scoping=True, provider_transient_turn_resume_max_count=3,
    )
    agent = SimpleAgent(config, tmp_path / "agent")
    _configure_profile(
        agent, "6cf08ca8-9d00-41c5-8d3f-6808c27a3c06", "wire-model", config.api_base,
        "test-only", "set_initial",
    )
    paths = gateway_paths(agent)
    rw.ensure_gateway_folders(paths)
    auth = AuthMiddleware(AuthManager(admin_user_id="admin"), auth_token="local-wire-test")
    service = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth))
    dispatcher = gateway_loops._RequestDispatcher(GatewayRunContext(agent, paths, tmp_path / "test.yaml"), paths)
    service.start()
    world = _World(service, agent, paths, dispatcher, endpoint, clock)
    visible = tool_model_generation._model_visible_chunk_callback

    def first_chunk(params, model_call_id):
        write = visible(params, model_call_id)
        # 只给指定请求的第一枪送一条合成展示事件，原显示回调记录调用编号。
        # 仍走原 Feishu HTTP、真实 503 和供应判断，不改重排结果或等待。
        if world.display_before_failure and params.request_id == world.display_before_failure:
            assert model_call_id and callable(write)
            write("正在核对。")
            assert params.live_archive_state["_model_output_displayed"] is True
            world.display_before_failure = ""
        return write

    monkeypatch.setattr(tool_model_generation, "_model_visible_chunk_callback", first_chunk)
    try:
        yield world
    finally:
        endpoint.probe_release.set()
        world.dispatcher.shutdown()
        world.gateway.stop()
        endpoint.shutdown()
        endpoint.server_close()
        model_thread.join(2)


def _assert_unanswered_outage(wire, request_id):
    response = wire.terminal(request_id)["terminal_response"]
    assert (response["ok"], response["status"], response["runtime_source"]) == (True, "done", "foreground_supply")
    assert "连不上模型（wire-model），这条消息还没处理，等待中的后台任务会自动重试。" in response["response"]
    assert not response.get("provider_transient_resume") and not wire.pending(request_id)
    assert wire.endpoint.attempts == ["alpha-wire"]
    assert [event["status"] for event in wire.endpoint.response_events] == [503]
    assert not wire.endpoint.effects and not rw.admission.conversation_pins()


def test_first_unanswered_feishu_outage_closes_with_host_answer(wire):
    request_id = wire.ask("alpha-wire")
    assert wire.dispatch() == 1
    _assert_unanswered_outage(wire, request_id)


def _requeue_alpha(wire, *, prepare_owner=False):
    a = wire.ask("alpha-wire")
    wire.display_before_failure = a
    if prepare_owner:
        rw._resolve_request_agent(wire.agent, wire.pending(a))
    assert wire.dispatch() == 1
    assert not wire.display_before_failure
    requeued = wire.pending(a)
    assert wire.endpoint.attempts == ["alpha-wire"], (wire.endpoint.attempts, wire.terminal(a).get("terminal_response"), requeued)
    assert requeued["active_turn_recovery"]["provider_resume_count"] == 1
    assert float(requeued["not_before_at"]) > wire.clock.now
    held = next(iter(rw.admission.conversation_pins().values()))
    assert held.request_id == a and not wire.terminal(a)
    return a, requeued


def test_real_worker_requeues_on_provider_backoff_and_releases_physical_slot(wire):
    assert wire.dispatcher._executor._max_workers == 1
    a, requeued = _requeue_alpha(wire)
    b = wire.ask("beta-wire")
    independent = wire.ask("independent-wire", user="owner-c", conversation="other-owner-chat")
    independent_request = wire.pending(independent)
    assert independent_request["owner_id"] != requeued["owner_id"]
    independent_agent = rw._resolve_request_agent(wire.agent, independent_request)
    _configure_profile(
        independent_agent, "80c4c127-637d-4f4b-8c00-095398790314", "wire-independent",
        f"http://127.0.0.1:{wire.endpoint.server_port}/v1", "independent-test-only", "set_default",
    )
    assert wire.dispatch() == 1
    assert wire.pending(b)["admission_wait_reason"] == "conversation_pinned"
    assert wire.terminal(independent)["terminal_response"]["ok"] is True
    assert wire.endpoint.models["independent-wire"] == "wire-independent"
    assert wire.clock.now < requeued["not_before_at"]

    # 独立退避下：即使其他会话在同档案不同会话上先失败退避，当前 peer 会话也不受跨会话阻断，直接发出并完成。
    for marker, owner in (("peer-wire", "owner-a"), ("other-wire", "owner-b")):
        peer = wire.ask(marker, user=owner, conversation="peer-chat")
        assert wire.dispatch() == 1
        assert wire.terminal(peer)["terminal_response"]["ok"] is True
    with wire.endpoint.guard:
        wire.endpoint.fail_alpha = False
    wire.clock.advance_to(float(requeued["not_before_at"]) + 0.1)
    assert wire.dispatch() == 1
    assert wire.terminal(a)["terminal_response"]["ok"] is True
    assert wire.dispatch() == 1
    assert wire.terminal(b)["terminal_response"]["ok"] is True
    assert wire.endpoint.effects == {"alpha-wire": 1, "beta-wire": 1, "independent-wire": 1, "peer-wire": 1, "other-wire": 1}
    assert not rw.admission.conversation_pins()



@pytest.mark.parametrize("restart", [False, True], ids=["ordinary", "restart-b-first"])
def test_real_requeue_preserves_a_claim_then_a_and_b_complete_once(wire, monkeypatch, restart):
    a, requeued = _requeue_alpha(wire)
    claim = requeued["conversation_claim"]
    due = float(requeued["not_before_at"])
    wire.clock.advance_to(wire.clock.now + 0.031)
    b = wire.ask("beta-wire")
    if restart:
        wire.restart(monkeypatch)
        order = [item.path.stem for item in rw._fair_dispatch_order(pending_samples(wire.paths), {}, wire.clock.now)]
        assert order == [b, a]
    assert wire.dispatch() == 0
    assert wire.pending(b)["admission_wait_reason"] == "conversation_pinned"
    assert wire.pending(a)["conversation_claim"] == claim
    pinned = next(iter(rw.admission.conversation_pins().values()))
    assert pinned.request_id == a and pinned.thread_id == claim["thread_id"]
    with wire.endpoint.guard:
        wire.endpoint.fail_alpha = False
    wire.clock.advance_to(due - 0.01)
    assert wire.dispatch() == 0
    assert wire.endpoint.attempts == ["alpha-wire"]
    wire.clock.advance_to(due + 0.01)
    assert wire.dispatch() == 1
    assert wire.terminal(a)["terminal_response"]["ok"] is True
    assert wire.dispatch() == 1
    assert wire.terminal(b)["terminal_response"]["ok"] is True
    assert wire.endpoint.effects == {"alpha-wire": 1, "beta-wire": 1}
    assert not rw.admission.conversation_pins()


def test_restarted_provider_budget_expires_before_next_physical_attempt(wire, monkeypatch):
    a, requeued = _requeue_alpha(wire)
    marker = requeued["active_turn_recovery"]
    expected_deadline = float(marker["provider_first_failed_at"]) + retry.provider_transient_total_budget_seconds(
        wire.agent.runtime_guard_policy)
    late_at = expected_deadline + 1
    original_claim = requeued["conversation_claim"]
    initial_store = rw._resolve_request_agent(wire.agent, requeued).conversation_store
    previous = initial_store.claims.load(original_claim["thread_id"])
    assert previous["status"] == "running"
    wire.restart(monkeypatch)
    with wire.endpoint.guard:
        wire.endpoint.fail_alpha = False
    wire.clock.advance_to(late_at)
    assert wire.dispatch() == 1
    assert wire.endpoint.attempts == ["alpha-wire"], (
        "跨重启过期作业进入物理供应商", wire.endpoint.attempts, wire.terminal(a).get("terminal_response"))
    assert marker["provider_retry_deadline_at"] == pytest.approx(expected_deadline)
    terminal = wire.terminal(a)["terminal_response"]
    assert terminal["ok"] is False
    assert terminal["error_code"] == "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
    assert not wire.pending(a)
    store = rw._resolve_request_agent(wire.agent, requeued).conversation_store
    closed = store.claims.load(original_claim["thread_id"])
    assert closed["status"] == "failed" and closed["claim_id"] == previous["claim_id"], closed
    assert not rw.admission.conversation_pins()
    b = wire.ask("beta-wire")
    assert wire.dispatch() == 1
    wire.finish_history_preparation(b)
    assert wire.terminal(b)["terminal_response"]["ok"] is True
    assert wire.endpoint.effects == {"beta-wire": 1}



def test_late_stop_fences_requeued_a_and_hands_conversation_to_b(wire):
    a, requeued = _requeue_alpha(wire)
    b = wire.ask("beta-wire")
    assert wire.dispatch() == 0
    claim = requeued["conversation_claim"]
    store = rw._resolve_request_agent(wire.agent, requeued).conversation_store
    original_claim = store.claims.load(claim["thread_id"])
    assert original_claim["status"] == "running" and original_claim["task_id"] == f"gateway:{a}"
    wire.stop(a, requeued)
    assert wire.terminal(a)["terminal_response"]["status"] == "cancelled"
    assert store.claims.renew({"thread_id": claim["thread_id"], "claim_id": original_claim["claim_id"]}) is None
    assert not rw.admission.conversation_pins()
    wire.clock.advance_to(float(requeued["not_before_at"]) + 0.1)
    assert wire.dispatch() == 1
    wire.finish_history_preparation(b)
    assert wire.terminal(b)["terminal_response"]["ok"] is True
    assert wire.endpoint.attempts == ["alpha-wire", "beta-wire"]


@pytest.mark.parametrize("wire", [2], indirect=True)
@pytest.mark.parametrize(
    ("peer_user", "reopened"),
    [("owner-a", False), ("owner-b", False), ("owner-b", True)],
    ids=["same-owner", "shared-profile-across-owners", "reopened-shared-profile"],
)
def test_half_open_provider_reserves_only_one_physical_probe(wire, monkeypatch, request, peer_user, reopened):
    # 独立退避下：即使 alpha-wire 在途挂起探测，同档案不同会话的 peer 请求也绝不被跨会话阻断，直接并发完成。
    a, requeued = _requeue_alpha(wire, prepare_owner=True)
    if reopened:
        wire.restart(monkeypatch)
    c = wire.ask("other-wire", user=peer_user, conversation="unrelated-chat")
    a_ready_started = time.monotonic()
    rw._resolve_request_agent(wire.agent, wire.pending(a))
    peer_ready_started = time.monotonic()
    rw._resolve_request_agent(wire.agent, wire.pending(c))
    ready_at = time.monotonic()
    observation = {
        "a_owner_ready_seconds": peer_ready_started - a_ready_started,
        "peer_owner_ready_seconds": ready_at - peer_ready_started,
        "durable_due": requeued["not_before_at"],
        "durable_retry_deadline": requeued["active_turn_recovery"].get("provider_retry_deadline_at"),
        "predecessor_epoch": requeued["lease_epoch"],
    }
    with wire.endpoint.guard:
        wire.endpoint.fail_alpha = False
        wire.endpoint.pause_probe = True
    wire.clock.advance_to(float(requeued["not_before_at"]) + 0.1)
    assert wire.submit(first_probe_only=True) == 1
    try:
        assert wire.wait_for_provider_probe(a, requeued, seconds=20)
        assert not (wire.paths.processing / f"{c}.json").exists()
        observation["peer_submitted_at"] = time.monotonic()
        assert wire.submit() == 1
        assert wire.endpoint.peer_observed.wait(20), "独立会话的并发请求未在 alpha 在途期间直接触达物理端点"
    finally:
        observation["probe_release_at"] = time.monotonic()
        wire.endpoint.probe_release.set()
        try:
            wire.collect()
        finally:
            with wire.endpoint.guard:
                observation["physical_requests"] = list(wire.endpoint.request_events)
                observation["physical_responses"] = list(wire.endpoint.response_events)
            observation["final_epochs"] = [wire.terminal(item).get("lease_epoch") for item in (a, c)]
            request.node.user_properties.append(("provider_wire_observation", json.dumps(observation, sort_keys=True)))
    assert wire.terminal(a)["terminal_response"]["ok"] is True
    assert wire.terminal(c)["terminal_response"]["ok"] is True
    assert wire.endpoint.effects == {"alpha-wire": 1, "other-wire": 1}
