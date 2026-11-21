"""B18 双预算、租户容量和 Redis 失权运行回归。"""

from __future__ import annotations

import os
import select
import socket
import socketserver
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest

from agent_py_agent.agent import queue_worker, worker_handler
from agent_py_agent.agent.backends.gateway_helpers import (
    GatewayRequest,
    post_json,
    provider_attempt_admission,
)
from agent_py_agent.agent.ingress_queue import ClaimedMessage
from agent_py_agent.agent.llm_scale.admission import (
    ExecutionAuthorityLost,
    LLMAdmission,
    ProviderUsage,
    ReservationKey,
    admit_execution_provider,
    execution_authority,
    require_execution_authority,
)
from agent_py_agent.agent.llm_scale.concurrency import ConcurrencyLimiter
from agent_py_agent.agent.llm_scale.rate_limiter import TenantRateLimiter
from agent_py_agent.agent.llm_scale.redis_admission import (
    _RENEW_SCRIPT,
    LostAdmissionLease,
    RedisAdmissionConfig,
    RedisConcurrencyLimiter,
    build_redis_admission,
)
from agent_py_agent.agent.llm_scale.token_budget import TokenBudget
from agent_py_agent.agent.llm_scale.usd_budget import UsdBudget
from agent_py_agent.agent.tooling import registry_invoke
from agent_py_agent.agent.tooling.models import ToolInvocationContext


@dataclass
class Clock:
    ms: int = 0

    def __call__(self) -> int:
        return self.ms


def _local(clock: Clock) -> LLMAdmission:
    return LLMAdmission(
        TenantRateLimiter(0, 2000, clock=clock),
        TokenBudget(100, 1, clock=clock),
        ConcurrencyLimiter(1),
        usd_budget=UsdBudget(1, 1, clock=clock),
    )


@pytest.fixture
def backend():
    endpoint = os.environ.get("ASTRA_TEST_REDIS_URL")
    if not endpoint:
        pytest.skip("未提供 B18 专用 ASTRA_TEST_REDIS_URL")
    redis = pytest.importorskip("redis")
    with redis.Redis.from_url(endpoint, socket_timeout=3, socket_connect_timeout=3) as client:
        assert client.ping()
        yield client


@pytest.fixture(params=["local", "redis"])
def budget(request):
    clock = Clock()
    if request.param == "local":
        return _local(clock), lambda: setattr(clock, "ms", 1000)
    admission = build_redis_admission(
        request.getfixturevalue("backend"), RedisAdmissionConfig(10000, 2000, 100, 1, 1, 1),
    )
    return admission, lambda: time.sleep(1.02)


def test_dual_budget_refunds_500_confirmed_not_sent_and_rejects_atomically(budget):
    admission, _ = budget
    tenant = uuid4().hex
    oversized = admission.reserve(ReservationKey(tenant, "reject", 1), 50, 2)
    assert oversized.reason == "usd_budget_exceeded"
    assert oversized.retry_after_seconds is None
    assert admission._budget.spent(tenant) == 0
    for i in range(500):
        key = ReservationKey(tenant, str(i), 1)
        assert admission.reserve(key, 50, 0.125).admitted
        assert admission.settle_reservation(key, 0, 0)
        assert not admission.settle_reservation(key, 90, 1)
    assert admission._budget.spent(tenant) == 0
    assert admission._usd_budget.spent(tenant) == 0


def test_late_duplicate_refund_keeps_new_window_and_actual_charge(budget):
    admission, advance = budget
    tenant = uuid4().hex
    old = ReservationKey(tenant, "message", 1)
    new = ReservationKey(tenant, "message", 2)
    assert admission.reserve(old, 80, 0.5).admitted
    blocked = admission.reserve(ReservationKey(tenant, "wait", 1), 30, 0.25)
    assert blocked.reason == "budget_exceeded"
    assert 0 < blocked.retry_after_seconds <= 1
    admission.mark_reservation_unknown(old)
    assert admission._budget.spent(tenant) == 80
    advance()
    assert admission.reserve(new, 10, 0.125).admitted
    assert admission.settle_reservation(old, 0, 0)
    assert not admission.settle_reservation(old, 0, 0)
    assert admission._budget.spent(tenant) == 10
    assert admission._usd_budget.spent(tenant) == pytest.approx(0.125)
    assert not admission.reserve(new, 10, 0.125).admitted
    assert admission.settle_reservation(new, 20, 0.25)
    assert admission._budget.spent(tenant) == 20
    assert admission._usd_budget.spent(tenant) == pytest.approx(0.25)


def test_verified_token_receipt_keeps_unverified_usd_and_later_settles_once(budget):
    admission, _ = budget
    tenant = uuid4().hex
    key = ReservationKey(tenant, "msg", 1)
    assert admission.reserve(key, 50, 0.5).admitted
    assert admission.settle_reservation(key, 25, None)
    assert not admission.settle_reservation(key, 10, None)
    assert admission._budget.spent(tenant) == 25
    assert admission._usd_budget.spent(tenant) == pytest.approx(0.5)
    assert admission.settle_reservation(key, 25, 0.25)
    assert not admission.settle_reservation(key, 25, 0)
    assert admission._budget.spent(tenant) == 25
    assert admission._usd_budget.spent(tenant) == pytest.approx(0.25)


def test_rate_and_budget_tenant_capacity_and_idle_reclamation():
    clock = Clock()
    rate = TenantRateLimiter(2, 2, clock=clock, max_tenants=2)
    for tenant in ("a", "b"):
        assert rate.check(tenant, 2) == "ok"
    for i in range(100):
        assert rate.check(str(i)) == "rate_tenant_capacity"
    assert rate.tenant_count() == 2
    clock.ms = 1000
    assert rate.check("c") == "ok"
    assert rate.tenant_count() <= 2
    budget = TokenBudget(10, 1, clock=clock, max_tenants=2)
    admission = LLMAdmission(TenantRateLimiter(0, 100), budget, ConcurrencyLimiter(1))
    assert admission.reserve(ReservationKey("a", "msg", 1), 10, 0).admitted
    assert admission.reserve(ReservationKey("b", "msg", 1), 10, 0).admitted
    assert admission.reserve(ReservationKey("c", "msg", 1), 1, 0).reason == "budget_tenant_capacity"
    clock.ms += 1000
    assert admission.reserve(ReservationKey("c", "msg", 1), 1, 0).reason == "budget_tenant_capacity"
    assert admission.settle_reservation(ReservationKey("a", "msg", 1), 10, 0)
    assert admission.reserve(ReservationKey("c", "msg", 1), 1, 0).admitted
    assert len(budget._states) <= 2


@contextmanager
def _provider_endpoint(on_request):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(on_request())
            self.end_headers()
            self.wfile.write(b"{\"ok\":true}")

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield GatewayRequest(
                f"http://127.0.0.1:{server.server_port}", "b18-test", "/reply", {"model": "gpt-5"}, {},
                timeout=5, max_retries=1, retry_backoff_seconds=(0.001,),
            )
        finally:
            server.shutdown()
            runner.join()


def test_http_retry_rechecks_execution_authority_before_network():
    calls = []

    def upstream():
        calls.append(1)
        return 503

    def check():
        if calls:
            raise ExecutionAuthorityLost("old epoch")

    with _provider_endpoint(upstream) as request:
        with execution_authority(check), provider_attempt_admission(admit_execution_provider):
            with pytest.raises(ExecutionAuthorityLost, match="old epoch"):
                post_json(request)
    assert calls == [1]


def test_worker_reads_selected_price_and_settles_precise_provider_usage(monkeypatch):
    delivery_type = getattr(queue_worker, "DeliveryContext", None)
    if delivery_type is None:
        pytest.skip("需 B15 队列 claim 契约集成预览")
    clock = Clock()
    admission = LLMAdmission(
        TenantRateLimiter(0, 10, clock=clock),
        TokenBudget(5000, 60, clock=clock),
        ConcurrencyLimiter(1),
        usd_budget=UsdBudget(1, 60, clock=clock),
    )
    monkeypatch.setattr(worker_handler, "_ADMISSION", admission)
    payload = {"tenant": "team", "estimated_tokens": 1000}
    claim = ClaimedMessage(1, "lane", payload, "epoch-token", 1)
    delivery = delivery_type(claim, time.monotonic() + 30)

    def upstream():
        assert admission._budget.spent("team") == 1000
        assert admission._usd_budget.spent("team") == pytest.approx(0.008)
        return 200

    def callback(_payload, _trace, live, *, require_active, start_provider):
        assert live.claim_epoch == claim.claim_token
        require_active()
        start_provider(model_name=lambda: "gpt-5")
        assert post_json(request) == {"ok": True}
        return queue_worker.DeliveryAck.CONFIRMED, ProviderUsage(250, 200, 50)

    def downstream(*_):
        pytest.fail("规模队列不得走无 fencing 的 handler")

    downstream.handle_fenced = callback
    monkeypatch.setattr(worker_handler, "_DOWNSTREAM", downstream)
    with _provider_endpoint(upstream) as request:
        assert worker_handler.handle_fenced(payload, delivery) is queue_worker.DeliveryAck.CONFIRMED
    assert admission._budget.spent("team") == 250
    assert admission._usd_budget.spent("team") == pytest.approx(0.0008)


def test_worker_defers_500_capacity_misses_without_starting_or_charging(monkeypatch):
    if not hasattr(queue_worker, "DeliveryDefer"):
        pytest.skip("需 B15/B14 持久容量退避契约集成预览")
    admission = _local(Clock())
    monkeypatch.setattr(worker_handler, "_ADMISSION", admission)
    monkeypatch.setattr(worker_handler, "_SLOT_TIMEOUT_SECONDS", 0)

    def downstream(*_args, **_kwargs):
        pytest.fail("并发容量等待不得启动模型")

    downstream.handle_fenced = downstream
    monkeypatch.setattr(worker_handler, "_DOWNSTREAM", downstream)
    payload = {"tenant": "team", "estimated_tokens": 50}
    with admission.slot():
        for i in range(500):
            delivery = queue_worker.DeliveryContext(
                ClaimedMessage(i, "lane", payload, f"claim-{i}", 1), time.monotonic() + 30,
            )
            result = worker_handler.handle_fenced(payload, delivery)
            assert isinstance(result, queue_worker.DeliveryDefer)
            assert result.reason_code == "concurrency_capacity"
            assert result.not_before_ms > time.time_ns() // 1_000_000
    assert admission._budget.spent("team") == 0
    assert admission._usd_budget.spent("team") == 0


@pytest.fixture
def restartable_redis(tmp_path):
    binary = os.environ.get("ASTRA_TEST_REDIS_SERVER")
    if not binary:
        pytest.skip("需提供独立 ASTRA_TEST_REDIS_SERVER 二进制")
    redis = pytest.importorskip("redis")
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    sock = os.path.join(os.environ["TMPDIR"], f"b18-r-{uuid4().hex[:10]}.sock")
    process = None
    with (tmp_path / "redis-restart.log").open("ab") as log, redis.Redis(
        unix_socket_path=sock, socket_timeout=1, retry=Retry(NoBackoff(), 0),
    ) as client:
        def start():
            nonlocal process
            process = subprocess.Popen(
                [
                    binary, "--port", "0", "--unixsocket", sock, "--dir", str(tmp_path),
                    "--appendonly", "yes", "--appendfsync", "always", "--save", "",
                ],
                stdout=log, stderr=subprocess.STDOUT,
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    if client.ping():
                        return
                except redis.RedisError:
                    time.sleep(0.02)
            pytest.fail(f"独立 Redis 启动失败，查看 {log.name}")

        def stop():
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            client.connection_pool.disconnect()

        try:
            start()
            yield client, start, stop
        finally:
            stop()
            if os.path.exists(sock):
                os.unlink(sock)


def test_durable_usage_reclaims_after_real_redis_restart_without_new_send(
    restartable_redis, tmp_path, monkeypatch,
):
    import json

    if not hasattr(queue_worker, "DeliveryContext"):
        pytest.skip("需 B15 队列 claim 契约集成预览")
    client, restart, stop = restartable_redis
    config = RedisAdmissionConfig(100, 100, 5000, 2, 2, usd_limit=1, lease_seconds=3)
    admission = build_redis_admission(client, config)
    monkeypatch.setattr(worker_handler, "_ADMISSION", admission)
    payload = {"tenant": "restart", "estimated_tokens": 1000}
    receipt_path = tmp_path / "durable-usage.json"
    calls = []
    observed = []

    def upstream():
        calls.append("actual provider POST")
        return 200

    def callback(_payload, _trace, live, *, require_active, start_provider,
                 prepare_provider_receipt, reconcile_provider):
        require_active()
        if live.attempt == 1:
            start_provider(model_name=lambda: "gpt-5")
            assert post_json(request) == {"ok": True}
            receipt = prepare_provider_receipt(ProviderUsage(250, 200, 50))
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            stop()
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if live.attempt == 2:
            # 误投了另一领取代次的证明。必须拒绝其结算，保留真正的原回执。
            receipt["claim_epoch"] = "wrong-original-epoch"
        reconcile_provider(receipt)
        observed.append(live.attempt)
        return queue_worker.DeliveryAck.CONFIRMED, None

    callback.provider_usage_receipts = True

    def downstream(*_):
        pytest.fail("不得绕过 fenced callback")

    downstream.handle_fenced = callback
    monkeypatch.setattr(worker_handler, "_DOWNSTREAM", downstream)

    def deliver(attempt):
        msg = ClaimedMessage(7, "lane", payload, f"epoch-{attempt}", attempt)
        delivery = queue_worker.DeliveryContext(msg, time.monotonic() + 30)
        return worker_handler.handle_fenced(payload, delivery)

    with _provider_endpoint(upstream) as request:
        assert deliver(1) is queue_worker.DeliveryAck.UNKNOWN
        time.sleep(2.02)
        restart()
        # 新 worker 不持有旧进程内对象，只用相同 Redis 与持久出站回执。
        admission = build_redis_admission(client, config)
        monkeypatch.setattr(worker_handler, "_ADMISSION", admission)
        new = ReservationKey("restart", "other-message", 1, "new-window")
        assert admission.reserve(new, 10, 0.125).admitted
        assert deliver(2) is queue_worker.DeliveryAck.UNKNOWN
        assert deliver(3) is queue_worker.DeliveryAck.CONFIRMED
        assert deliver(4) is queue_worker.DeliveryAck.CONFIRMED
    assert calls == ["actual provider POST"]
    assert observed == [3, 4]
    assert admission._budget.spent("restart") == 10
    assert admission._usd_budget.spent("restart") == pytest.approx(0.125)
    origin = ReservationKey("restart", "7", 1, "epoch-1")
    row = client.hgetall(admission._keys(origin)[2])
    assert row[b"state"] == b"settled"
    assert row[b"actual_tokens"] == b"250"
    assert float(row[b"actual_usd"]) == pytest.approx(0.0008)


@pytest.mark.parametrize("tool_name", ["ordinary", "controlled_exec"])
def test_expired_authority_stops_both_tool_dispatches_as_not_started(tool_name, tmp_path, monkeypatch):
    def should_not_run(*args):
        pytest.fail("已失权的工具 handler 被执行")

    class Tool:
        execute_scoped = should_not_run

    request = registry_invoke.AuthorizedToolDispatchRequest(
        tool_name, Tool(), {}, tmp_path, None,
        invocation_context=ToolInvocationContext(runtime_snapshot=None),
        on_handler_started=should_not_run,
    )
    monkeypatch.setattr(registry_invoke, "execute_controlled_exec_tool", should_not_run)

    def lost():
        raise ExecutionAuthorityLost("DELIVERY_EXECUTION_AUTHORITY_LOST")

    with execution_authority(lost):
        outcome = registry_invoke.execute_authorized_tool(request)
    assert not outcome.ok
    assert outcome.handler_executed is False
    assert str(outcome.effect_outcome) == "not_started"
    assert outcome.reported_error_code == "DELIVERY_EXECUTION_AUTHORITY_LOST"
    require_execution_authority()


@pytest.fixture
def redis_partition(backend):
    redis = pytest.importorskip("redis")
    endpoint = urlsplit(os.environ["ASTRA_TEST_REDIS_URL"])
    if endpoint.scheme != "unix":
        pytest.skip("分区用例需要独立 Redis Unix socket")
    disconnected = threading.Event()
    listen_path = os.path.join(os.environ["TMPDIR"], f"b18-{uuid4().hex[:10]}.sock")

    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
                upstream.connect(unquote(endpoint.path))
                while not disconnected.is_set():
                    sockets, _, _ = select.select((self.request, upstream), (), (), 0.05)
                    for source in sockets:
                        data = source.recv(65_536)
                        if not data:
                            return
                        destination = upstream if source is self.request else self.request
                        destination.sendall(data)

    try:
        with socketserver.ThreadingUnixStreamServer(listen_path, Relay) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with redis.Redis(unix_socket_path=listen_path, socket_timeout=0.2) as client:
                    assert client.ping()
                    yield client, disconnected
            finally:
                server.shutdown()
                thread.join()
    finally:
        if os.path.exists(listen_path):
            os.unlink(listen_path)


def test_redis_partition_loses_old_slot_and_reclaims_without_reviving(backend, redis_partition):
    """切断旧执行体到真实 Redis 的连接，同时观察新进程可接槽。"""
    old_client, disconnected = redis_partition
    limiter = RedisConcurrencyLimiter(old_client, 2, lease_seconds=3)
    observer = RedisConcurrencyLimiter(backend, 2, lease_seconds=3)
    suffix = uuid4().hex
    limiter._key = observer._key = f"test:b18:concurrency:{suffix}"
    with ExitStack() as active:
        old = active.enter_context(limiter.slot(timeout=0))
        second = active.enter_context(limiter.slot(timeout=0))
        old.require_active()
        second.require_active()
        assert len(limiter._active) == 2
        assert limiter._renewer is not None
        initial = max(old.safe_until_monotonic, second.safe_until_monotonic)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and min(old.safe_until_monotonic, second.safe_until_monotonic) <= initial:
            time.sleep(0.02)
        assert min(old.safe_until_monotonic, second.safe_until_monotonic) > initial
        disconnected.set()
        deadline = max(old.safe_until_monotonic, second.safe_until_monotonic)
        time.sleep(max(0, deadline - time.monotonic()) + 0.05)
        effects = []
        with execution_authority(old.require_active):
            with pytest.raises(LostAdmissionLease):
                require_execution_authority()
                effects.append("new")
        assert effects == []
        with pytest.raises(LostAdmissionLease):
            second.require_active()
        assert backend.eval(_RENEW_SCRIPT, 1, limiter._key, 3000, old.epoch, second.epoch) == []
        with observer.slot(timeout=1) as replacement:
            assert replacement.epoch != old.epoch
            replacement.require_active()
            disconnected.clear()
            limiter._renew_batch((old,))
            with pytest.raises(LostAdmissionLease):
                old.require_active()
