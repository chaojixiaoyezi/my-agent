"""Perf-P2 regression tests: gw-exec pool scaling, non-blocking curators, and SQLite scope decoupling."""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_worker import AdmissionLimits
from agent_py_agent.agent.io.sqlite_scope import (
    current_connection_scope,
    owns_connection_scope,
    sqlite_connection_scope,
)
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.parameter_registry import applied_value, parameter_registry
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext


def test_gw_exec_limits_scale_with_config_and_expose_health(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.setitem(health_metrics._health_providers, "execution", {})

    # Default config scales gw-exec to >= 128 rather than pinning to 1x CPU count.
    default_cfg = AgentConfig(model_backend="echo", enable_tools=False, memory_path="memory.jsonl")
    default_limits = AdmissionLimits.from_config(default_cfg)
    running_default, owner_default = gateway_loops._runnable_gateway_worker_limits(default_limits, config=default_cfg)
    assert running_default >= 128
    assert owner_default == min(default_limits.user_inflight, running_default)

    # Explicit high HTTP / inflight concurrency scales gw-exec up to 256 (bounded by global_inflight).
    high_cfg = AgentConfig(
        model_backend="echo",
        enable_tools=False,
        memory_path="memory.jsonl",
        gateway_global_inflight_limit=512,
        gateway_user_inflight_limit=128,
        gateway_http_max_request_workers=256,
    )
    high_limits = AdmissionLimits.from_config(high_cfg)
    running_high, owner_high = gateway_loops._runnable_gateway_worker_limits(high_limits, config=high_cfg)
    assert running_high == 256
    assert owner_high == 128

    # Tight global_inflight still acts as strict upper bound.
    tight_cfg = AgentConfig(
        model_backend="echo",
        enable_tools=False,
        memory_path="memory.jsonl",
        gateway_global_inflight_limit=4,
        gateway_http_max_request_workers=256,
    )
    tight_limits = AdmissionLimits.from_config(tight_cfg)
    running_tight, owner_tight = gateway_loops._runnable_gateway_worker_limits(tight_limits, config=tight_cfg)
    assert running_tight == 4
    assert owner_tight == 4

    # Parameter registry & applied_value document gw-exec derivation cleanly.
    registry = parameter_registry()
    for key in ("gateway_global_inflight_limit", "gateway_user_inflight_limit", "gateway_http_max_request_workers"):
        assert key in registry
        val, rule = applied_value(key, high_cfg)
        assert val == getattr(high_cfg, key)
        assert "gw-exec" in rule

    # _RequestDispatcher wires scaled cap to executor, stall watch, and health provider.
    from agent_py_agent.agent.core import SimpleAgent

    agent = SimpleAgent(high_cfg, tmp_path / "ws")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    ctx = GatewayRunContext(agent, paths, tmp_path / "agent_config.yaml")
    dispatcher = gateway_loops._RequestDispatcher(ctx, paths)
    try:
        assert dispatcher._executor._max_workers == running_high
        assert dispatcher._continuations._max_running == running_high
        assert dispatcher._continuations._max_owner_running == owner_high
        assert ctx.exec_diagnostics.watch.cap == running_high
        pool_health = health_metrics.health_provider_snapshot("execution")["gw_exec_pool"]
        assert pool_health["max_workers"] == running_high
        assert pool_health["owner_max_workers"] == owner_high
    finally:
        dispatcher.shutdown()


def test_gw_exec_executor_idle_shrink_retires_elastic_threads(monkeypatch):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 1)
    executor = daemon_executor.DurableDaemonThreadPoolExecutor(
        max_workers=8,
        thread_name_prefix="gw-exec-test",
        idle_timeout_seconds=0.05,
        resident_core=True,
    )
    try:
        barrier = threading.Barrier(4)
        futures = [executor.submit(lambda: barrier.wait(timeout=5)) for _ in range(4)]
        for fut in futures:
            fut.result(timeout=5)
        assert len(executor._threads) == 4
        deadline = time.monotonic() + 5.0
        while len(executor._threads) > 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(executor._threads) == 1
    finally:
        executor.shutdown(wait=True)


def test_submit_due_curators_non_blocking_and_deduplicates_owner(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_tools=False,
            memory_path="memory.jsonl",
            memory_curator_enabled=True,
        ),
        tmp_path / "ws",
        defer_mcp_connect=True,
    )
    ctx = GatewayRunContext(agent, gateway_paths(agent), tmp_path / "agent_config.yaml")
    supervisor = gateway_loops._BackgroundMainSupervisor(ctx)
    try:
        owners = [
            OwnerIdentity.provider_user("test", "slow-owner-0"),
            OwnerIdentity.provider_user("test", "slow-owner-1"),
        ]
        for owner in owners:
            supervisor._registry.record(owner, hard=False)

        resolve_started = threading.Event()
        release_resolve = threading.Event()
        resolve_calls: list[str] = []
        resolve_lock = threading.Lock()
        curator_runs: list[str] = []

        def slow_resolve(kind, candidate, pool, *, supervisor=None):
            if kind != "owner":
                return candidate, False
            with resolve_lock:
                resolve_calls.append(candidate.owner_id)
            resolve_started.set()
            assert release_resolve.wait(timeout=10)
            built = SimpleNamespace(
                owner_id=candidate.owner_id,
                config=SimpleNamespace(memory_curator_enabled=True, memory_enabled=True),
                memory_curator=SimpleNamespace(run_maintenance_if_due=lambda: None),
            )
            return built, True

        monkeypatch.setattr(gateway_loops, "_resolve_curator_candidate", slow_resolve)
        monkeypatch.setattr(gateway_loops, "_curator_candidate_is_admitted", lambda *a, **kw: True)
        monkeypatch.setattr(
            supervisor,
            "_safe_run_curator",
            lambda ag, label: curator_runs.append(label),
        )

        # Ensure _base_agent doesn't take a slot so both owners are attempted via warmup executor.
        monkeypatch.setattr(
            gateway_loops,
            "_curator_candidates",
            lambda _sup, _pool: [("owner", o) for o in owners],
        )

        # Tick 1 must return immediately (< 100ms) even though slow_resolve sleeps until released.
        t0 = time.monotonic()
        supervisor._run_due_curators()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.1
        assert resolve_started.wait(timeout=5)

        # Tick 2 while still in-flight must ALSO finish < 100ms and must NOT duplicate owners.
        supervisor._next_curator_run_at = 0.0
        t1 = time.monotonic()
        supervisor._run_due_curators()
        assert (time.monotonic() - t1) < 0.1

        release_resolve.set()
        deadline = time.monotonic() + 10.0
        while len(curator_runs) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sorted(curator_runs) == ["slow-owner-0", "slow-owner-1"]
        assert sorted(resolve_calls) == ["slow-owner-0", "slow-owner-1"]
    finally:
        supervisor.shutdown()


def test_retire_finished_curators_async_teardown_and_maintenance_due(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_tools=False,
            memory_path="memory.jsonl",
            memory_curator_enabled=True,
        ),
        tmp_path / "ws",
        defer_mcp_connect=True,
    )
    ctx = GatewayRunContext(agent, gateway_paths(agent), tmp_path / "agent_config.yaml")
    supervisor = gateway_loops._BackgroundMainSupervisor(ctx)
    try:
        # _curator_maintenance_due skips agents whose deterministic maintenance ran recently.
        fake_curator = SimpleNamespace(
            _maintenance_at=time.monotonic(),
            config=SimpleNamespace(interval_seconds=3600),
            run_maintenance_if_due=lambda: None,
        )
        idle_agent = SimpleNamespace(
            config=SimpleNamespace(memory_curator_enabled=True),
            memory_curator=fake_curator,
            home_paths=SimpleNamespace(owner_home_dir=""),
        )
        assert gateway_loops._curator_maintenance_due(idle_agent) is False
        fake_curator._maintenance_at = time.monotonic() - 4000
        assert gateway_loops._curator_maintenance_due(idle_agent) is True

        # Slow teardown in _retire_finished_curators does not block background-main when async_teardown=True.
        teardown_started = threading.Event()
        release_teardown = threading.Event()
        evicted: list[int] = []

        def slow_evict(agent_id):
            teardown_started.set()
            assert release_teardown.wait(timeout=10)
            evicted.append(agent_id)
            return True

        pool = SimpleNamespace(evict_soft_agent_id=slow_evict)
        fake_key = 999999
        stack = ExitStack()
        supervisor._curator_pin_stacks[fake_key] = stack
        supervisor._curator_soft_agent_ids.add(fake_key)
        supervisor._curator_inflight[fake_key] = SimpleNamespace(done=lambda: True)

        t0 = time.monotonic()
        gateway_loops._retire_finished_curators(
            supervisor,
            supervisor._curator_soft_agent_ids,
            pool,
            async_teardown=True,
        )
        assert (time.monotonic() - t0) < 0.1
        assert fake_key not in supervisor._curator_inflight
        assert teardown_started.wait(timeout=5)
        release_teardown.set()
        deadline = time.monotonic() + 5.0
        while fake_key not in evicted and time.monotonic() < deadline:
            time.sleep(0.02)
        assert evicted == [fake_key]
    finally:
        supervisor.shutdown()


def test_compact_and_auxiliary_call_do_not_hold_sqlite_scope(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_tools=False,
            memory_path="memory.jsonl",
            model_context_window_tokens=16384,
        ),
        tmp_path / "ws",
        defer_mcp_connect=True,
    )
    store = agent.conversation_store
    thread = store.threads.create(
        owner_id=agent.home_paths.owner_id,
        owner_home=str(agent.home_paths.owner_home_dir),
        title="perf-p2-compact-scope",
    )
    for idx in range(8):
        store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user" if idx % 2 == 0 else "assistant",
                "content": f"message-{idx} " + (f"word{idx} " * 400),
                "message_id": f"m-{idx}",
            }
        )

    observed_scopes: list[tuple[object, bool]] = []

    def fake_backend_generate(prompt, **kwargs):
        observed_scopes.append((current_connection_scope(), owns_connection_scope()))
        return ModelResponse(text="concise summary of messages", backend="echo")

    monkeypatch.setattr(agent.backend, "generate", fake_backend_generate)

    # 1) Direct generate_auxiliary_model_response inside an outer sqlite_connection_scope(True).
    with sqlite_connection_scope(enabled=True):
        assert owns_connection_scope() is True
        resp = generate_auxiliary_model_response(
            AuxiliaryModelCallRequest(agent=agent, prompt="summarize", purpose="auxiliary")
        )
        assert resp.text == "concise summary of messages"
        # Outer scope is cleanly restored after the network call returns.
        assert owns_connection_scope() is True

    assert observed_scopes == [(None, False)]

    # 2) Full prepare_conversation_context inside an outer sqlite_connection_scope(True).
    observed_scopes.clear()
    with sqlite_connection_scope(enabled=True):
        result = prepare_conversation_context(
            agent,
            store,
            thread,
            options=ConversationCompactOptions(force=True, current_prompt="next"),
        )
        assert owns_connection_scope() is True

    assert result.compacted is True
    assert "concise summary of messages" in result.thread.summary
    assert observed_scopes == [(None, False)]


def test_parked_compact_summary_releases_gw_exec_and_respects_cancellation(tmp_path, monkeypatch):
    from agent_py_agent.agent.concurrency.interrupt import wait_interruptibly
    from agent_py_agent.agent.conversation import auxiliary_model_call as auxiliary
    from agent_py_agent.agent.gateway_parts import request_execution
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_turn_transition,
        update_json_file_atomic,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
    from agent_py_agent.agent.gateway_parts.request_continuation import (
        GatewayRequestContinuations,
    )
    from agent_py_agent.agent.model_request_selection import _HOST
    from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
    from agent_py_agent.tests.test_gateway_model_adoption import fake_http
    from agent_py_agent.tests.test_gateway_model_observation import install_backend

    def _init_claim(request_path, request_id, request_dict=None):
        fields = {
            "id": request_id,
            "request_id": request_id,
            "execution_attempt_id": "attempt-1",
            "lease_epoch": 7,
            "lease_owner": "worker-1",
            "status": "processing",
        }
        update_json_file_atomic(request_path, lambda row: {**row, **fields})
        if isinstance(request_dict, dict):
            request_dict.update(fields)
        paths = gateway_paths_from_root(request_path.parent.parent.parent)
        with gateway_turn_transition(paths, request_id):
            pass
        return GatewayClaim(request_path, request_id, "attempt-1", 7, "worker-1")

    # 1) Paused compact summary parks off gw-exec so a ready request finishes first on max_workers=1.
    case_a = tmp_path / "case_a"
    monkeypatch.setenv("MY_AGENT_HOME", str(case_a / "home"))
    monkeypatch.setenv("LLM_ADMISSION_WAIT_SECONDS", "0")
    fixture = _history_request(case_a, mode="disabled", original_window=100_000, history_repeat=2500)
    agent = fixture.agent
    agent.config.memory_compact_trigger_percent = 50
    install_backend(monkeypatch, fixture)

    summary_entered = threading.Event()
    release_summary = threading.Event()
    call_sites: list[tuple[str, str, tuple[object, bool]]] = []
    raw_call_backend = auxiliary._call_backend

    def traced_backend(*args, **kwargs):
        call_sites.append((
            "auxiliary",
            threading.current_thread().name,
            (current_connection_scope(), owns_connection_scope()),
        ))
        return raw_call_backend(*args, **kwargs)

    monkeypatch.setattr(auxiliary, "_call_backend", traced_backend)

    def on_business(wire):
        host = _HOST.get()
        if host is not None and host.compact_recovery is not None and not host.compact_recovery.committed:
            call_sites.append((
                "summary_http",
                threading.current_thread().name,
                (current_connection_scope(), owns_connection_scope()),
            ))
            summary_entered.set()
            assert release_summary.wait(timeout=15)
            return
        call_sites.append((
            "primary_http",
            threading.current_thread().name,
            (current_connection_scope(), owns_connection_scope()),
        ))

    fake_http(monkeypatch, fixture, on_business=on_business)
    claim1 = _init_claim(fixture.context.request_path, fixture.context.request_id, fixture.context.request)
    ready_path = fixture.context.request_path.parent / "ready-req.json"
    ready_path.write_text(json.dumps({"id": "ready-req", "status": "processing"}), encoding="utf-8")
    claim2 = _init_claim(ready_path, "ready-req")

    body_exec = daemon_executor.DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="gw-exec-p1")
    ready_exec = daemon_executor.DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="gw-ready-p1")
    continuations = GatewayRequestContinuations(body_exec, max_running=1, ready_executor=ready_exec, max_ready_running=1)
    try:
        req1 = continuations.submit(
            claim1,
            lambda: request_execution._run_gateway_ask_steps(fixture.context, park=True),
            owner_key="owner-1",
        )
        assert summary_entered.wait(timeout=10)
        # While summary HTTP is paused on MODEL_CALL_POOL, gw-exec is free and compact is not committed yet.
        assert agent.conversation_store.threads.require(fixture.thread_id).compact_generation == 0
        assert any(kind == "auxiliary" and not thread.startswith("gw-exec-p1") and scope == (None, False)
                   for kind, thread, scope in call_sites)

        def ready_steps():
            if False:
                yield None
            return ("ready-ok", threading.current_thread().name)

        req2 = continuations.submit(claim2, ready_steps, owner_key="owner-2")
        ready_val, ready_thread = req2.result(timeout=5)
        assert ready_val == "ready-ok"
        assert ready_thread.startswith("gw-exec-p1")
        assert not req1.done()

        release_summary.set()
        req1.result(timeout=15)
        assert agent.conversation_store.threads.require(fixture.thread_id).compact_generation == 1
        http_order = [kind for kind, _thread, _scope in call_sites if kind.endswith("_http")]
        assert http_order == ["summary_http", "primary_http"]
    finally:
        release_summary.set()
        continuations.drain(cancel_active=False).result(timeout=10)
        ready_exec.shutdown(wait=True)
        body_exec.shutdown(wait=True)

    # 2) Cancellation while compact summary is parked never commits summary and never launches primary model call.
    case_b = tmp_path / "case_b"
    monkeypatch.setenv("MY_AGENT_HOME", str(case_b / "home"))
    fixture2 = _history_request(case_b, mode="disabled", original_window=100_000, history_repeat=2500)
    agent2 = fixture2.agent
    agent2.config.memory_compact_trigger_percent = 50
    install_backend(monkeypatch, fixture2)

    summary_entered2 = threading.Event()
    primary_calls: list[object] = []

    def on_business_cancel(wire):
        host = _HOST.get()
        if host is not None and host.compact_recovery is not None and not host.compact_recovery.committed:
            summary_entered2.set()
            wait_interruptibly(15.0)
            return
        primary_calls.append(wire)

    fake_http(monkeypatch, fixture2, on_business=on_business_cancel)
    claim_cancel = _init_claim(fixture2.context.request_path, fixture2.context.request_id, fixture2.context.request)
    body_exec2 = daemon_executor.DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="gw-exec-cancel")
    ready_exec2 = daemon_executor.DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="gw-ready-cancel")
    cont2 = GatewayRequestContinuations(body_exec2, max_running=1, ready_executor=ready_exec2, max_ready_running=1)
    try:
        req_cancel = cont2.submit(
            claim_cancel,
            lambda: request_execution._run_gateway_ask_steps(fixture2.context, park=True),
            owner_key="owner-cancel",
        )
        assert summary_entered2.wait(timeout=10)
        update_json_file_atomic(claim_cancel.path, lambda row: {**row, "cancel_requested": True})
        cont2.drain(cancel_active=True).result(timeout=10)
        with pytest.raises(InterruptedError):
            req_cancel.result(timeout=10)
        assert agent2.conversation_store.threads.require(fixture2.thread_id).compact_generation == 0
        assert primary_calls == []
    finally:
        ready_exec2.shutdown(wait=True)
        body_exec2.shutdown(wait=True)


def test_curator_shutdown_evicts_queued_soft_owners_and_releases_pins(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.tests.test_owner_scoped_pool import _counting_pool

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    base = SimpleAgent(
        AgentConfig(model_backend="echo", enable_tools=False, memory_path="memory.jsonl", my_agent_home=str(tmp_path / "home")),
        tmp_path / "ws",
        defer_mcp_connect=True,
    )
    sup = gateway_loops._BackgroundMainSupervisor(GatewayRunContext(base, gateway_paths(base), tmp_path / "cfg.yaml"))
    pool, _ = _counting_pool(tmp_path, max_agents=128)
    soft = OwnerIdentity.provider_user("feishu", "test-soft")
    hard = OwnerIdentity.provider_user("feishu", "test-hard")
    sa, ha = pool.get(soft, hard=False), pool.get(hard, hard=True)
    gateway_loops._pin_loaded_curator_agent(sup, ha, pool)

    ex = sup._get_owner_warmup_executor()
    gate = threading.Event()
    bar = threading.Barrier(ex._max_workers + 1)

    def hold():
        bar.wait(5)
        gate.wait(10)

    workers = [ex.submit(hold) for _ in range(ex._max_workers)]
    bar.wait(5)
    try:
        for ag in (sa, ha):
            fut = Future()
            fut.set_result(None)
            sup._curator_inflight[id(ag)] = fut
        soft_ids = {id(sa)}
        assert pool._pins.get(id(ha), 0) == 1
        assert pool.peek(soft) is sa

        gateway_loops._retire_finished_curators(sup, soft_ids, pool, async_teardown=True)
        retire = sup._curator_retire_futures[0]
        sup.shutdown()

        assert retire.cancelled() is True
        assert id(sa) not in soft_ids
        assert pool._pins.get(id(ha), 0) == 0
        assert pool.peek(soft) is None

        gate.set()
        for fut in workers:
            fut.result(timeout=6)
        assert pool._pins.get(id(ha), 0) == 0
        assert pool.peek(soft) is None
    finally:
        gate.set()
