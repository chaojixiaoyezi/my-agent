"""T6-02：Gateway 托管作用域只在持有单例生命周期锁期间生效；拒绝启动不进入托管、不跑停机回调。"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.concurrency import work_item_pool
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import (
    standalone_lifecycle,
    standalone_sources,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.llm_scale import gateway_transport_admission
from agent_py_agent.agent.observability import log_volume_rotation
from agent_py_agent.cli import common as cli_common
from agent_py_agent.cli import gateway_log_stamp, gateway_process


# LLM: 只替换启动链上有进程级副作用或要真实目录/锁的环节；托管作用域与 ExitStack 的先后关系保持原样。
# 函数用途: 搭一条可在测试进程里跑完的 cmd_gateway_run，返回事件记录与可调的锁/前任行为。
@pytest.fixture
def gateway_run(monkeypatch, tmp_path):
    events: list[tuple[str, object]] = []
    behavior = {"predecessor_exited": True, "lock_refused": False}
    lock = {"held": False}
    original_guard = standalone_lifecycle.standalone_lifecycle_guard

    @contextmanager
    def lifecycle_guard(root):
        if behavior["lock_refused"]:
            raise standalone_lifecycle.StandaloneLifecycleUnavailable("lock held by another gateway")
        with original_guard(root) as held:
            lock["held"] = True
            events.append(("lock", "acquired"))
            try:
                yield held
            finally:
                lock["held"] = False
                events.append(("lock", "released"))

    def serve(_args, _lifecycle):
        events.append(("serve", cp.is_gateway_hosted()))
        return 0

    def hook():
        events.append(("hook", lock["held"]))

    noop = lambda *_a, **_k: None  # noqa: E731 测试替身
    for name in ("_isolate_gateway_package_path", "_initialize_capacity_profile", "mark_hosting_gateway_process",
                 "_apply_sqlite_capacity_limits", "_apply_core_resident_threads", "_apply_capacity_auto",
                 "_install_health_meters", "_heal_runtime_db_before_agent"):
        monkeypatch.setattr(gateway_process, name, noop)
    monkeypatch.setattr(gateway_process, "wait_for_predecessor_exit", lambda _pid: behavior["predecessor_exited"])
    monkeypatch.setattr(gateway_process, "gateway_memory_tracing", lambda _config: nullcontext())
    monkeypatch.setattr(gateway_process, "_run_standalone_gateway", serve)
    monkeypatch.setattr(cli_common, "frozen_gateway_arguments", lambda args: args)
    monkeypatch.setattr(log_volume_rotation, "install_daemon_log_rotation", noop)
    monkeypatch.setattr(gateway_log_stamp, "install_gateway_log_timestamps", noop)
    monkeypatch.setattr(standalone_lifecycle, "standalone_lifecycle_guard", lifecycle_guard)
    monkeypatch.setattr(cli_common, "cold_gateway_paths", lambda _args: gateway_paths_from_root(tmp_path))
    monkeypatch.setattr(standalone_sources, "require_standalone_sources", noop)

    def startup_retirement(_paths, _lifecycle, *, recheck_inventory):
        assert lock["held"] and callable(recheck_inventory)
        return nullcontext()

    monkeypatch.setattr(gateway_io, "gateway_startup_retirement_scope", startup_retirement)
    monkeypatch.setattr(gateway_transport_admission, "gateway_transport_binding", lambda _root, _limit: nullcontext())
    monkeypatch.setattr(work_item_pool, "gateway_work_item_retirement", lambda _frozen: nullcontext())
    assert not cp.is_gateway_hosted()
    cp.register_gateway_shutdown_hook(hook)
    args = SimpleNamespace(after_pid=0, _gateway_frozen_config=None)
    try:
        yield SimpleNamespace(events=events, behavior=behavior, run=lambda: gateway_process.cmd_gateway_run(args))
    finally:
        with cp._LOCK:
            cp._shutdown_hooks[:] = [item for item in cp._shutdown_hooks if item is not hook]


# 函数用途: 正常服务后停机回调在生命周期锁释放之前跑完，服务期间处于托管作用域。
def test_shutdown_hooks_run_while_lifecycle_lock_is_held(gateway_run):
    assert gateway_run.run() == 0
    assert gateway_run.events == [("lock", "acquired"), ("serve", True), ("hook", True), ("lock", "released")]
    assert not cp.is_gateway_hosted()


# 函数用途: 前任未退出或生命周期锁不可得的拒绝启动既不进入托管作用域，也不跑停机回调。
@pytest.mark.parametrize("refusal", ["predecessor_timeout", "lock_unavailable"])
def test_refused_startup_runs_no_shutdown_hooks(gateway_run, refusal):
    if refusal == "predecessor_timeout":
        gateway_run.behavior["predecessor_exited"] = False
    else:
        gateway_run.behavior["lock_refused"] = True
    assert gateway_run.run() == 2
    assert gateway_run.events == []
    assert not cp.is_gateway_hosted()
