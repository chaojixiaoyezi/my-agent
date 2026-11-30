"""Perf-P2 regression tests: gw-exec pool scaling, non-blocking curators, and SQLite scope decoupling."""
from __future__ import annotations

import threading
import time
from contextlib import ExitStack
from types import SimpleNamespace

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
