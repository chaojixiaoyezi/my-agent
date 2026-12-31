"""合成空载回归：逐拍 CPU 与热 owner 枚举量。不是线上容量或网关启动验收。"""
from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from contextlib import ExitStack
from statistics import median
from types import SimpleNamespace

import pytest

from scripts.idle_gateway_probe import build_synthetic_home

_TICKS = 11


class _IdleScheduler:
    """不执行模型、投递、工具或异步任务。真实计划路径仍参与 owner 变更判定。"""

    def __init__(self, agent, _channels):
        self.runtime = SimpleNamespace(agent=agent)
        self.scheduler_service = SimpleNamespace(repository=agent.scheduler_repository)

    def prepare_tick(self, **kwargs):
        pass

    def ready_thread_ids(self, **kwargs):
        return []


def _forbid(*args, **kwargs):
    pytest.fail("空载门不允许启动线程、子进程或网络连接")


def _fail_segment(context, worker_id, exc):
    pytest.fail(f"空载段异常：{context} ({type(exc).__name__})")


def _isolate(patch, root):
    patch.setenv("HOME", str(root))
    patch.setenv("MY_AGENT_HOME", str(root / "home"))
    patch.setenv("TMPDIR", str(root))
    patch.setenv("MY_AGENT_GIT_SHA", "0" * 40)  # 构建身份只用合成值，不起 Git。
    patch.setattr(subprocess.Popen, "__init__", _forbid)
    start, lines = threading.Thread.start, []

    def only_the_owner_step_line(thread):
        # 后台循环替用户读目录的那条常驻线程只起一条，见 owner_steps。
        if not thread.name.startswith("gateway-owner-step") or lines:
            _forbid()
        lines.append(thread)
        start(thread)

    patch.setattr(threading.Thread, "start", only_the_owner_step_line)
    patch.setattr(socket.socket, "connect", _forbid)
    patch.setattr(socket.socket, "bind", _forbid)
    for name in ("fork", "forkpty", "posix_spawn", "posix_spawnp", "system"):
        if hasattr(os, name):
            patch.setattr(os, name, _forbid)

    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.cli import gateway_loops as loops

    patch.setattr(loops, "_build_background_scheduler", _IdleScheduler)
    patch.setattr(loops, "_print_gateway_loop_error", _fail_segment)
    # SQLite 回收原来异步提交，在此同步跑同一有界片；不用别的线程替本拍付 CPU。
    def retire(registry, *, max_entries, max_ms, checkout_at=None):
        if checkout_at is not None:
            return False
        return bool(sqlite_pool.retire_idle_connections(
            max_entries=max_entries, deadline=time.monotonic() + max_ms / 1000,
        ))

    patch.setattr(sqlite_pool, "_schedule_idle_retirement", retire)


def _idle_context(fixture):
    from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    class CountedRegistry(ActiveOwnerRegistry):
        # 只计实际物化的条数，不额外遍历。即使扫描在快机器上只耗几十微秒也能看见。
        rows = 0

        def snapshot(self):
            result = super().snapshot()
            self.rows += len(result)
            return result

        def hard_snapshot(self):
            result = super().hard_snapshot()
            self.rows += len(result)
            return result

    registry = CountedRegistry(max_owners=256)
    home = fixture.home
    config = AgentConfig(
        my_agent_home=str(home.root), gateway_workspace=str(fixture.paths.root),
        model_backend="echo", gateway_port=0, owner_agent_pool_max_agents=256,
        owner_agent_idle_seconds=0, memory_curator_enabled=False, enable_self_learning=False,
    )
    agent = SimpleNamespace(
        config=config, root=home.owner_workspace_dir, home_paths=home, delivery_service=None,
        scheduler_repository=fixture.owners[OwnerIdentity.local_main()], _active_owner_registry=registry,
    )
    # 刚完成请求、实例还驻留但无人忙。池只提供预先构造的视图，测量时不造 owner。
    resident = {}
    for identity, repo in fixture.owners.items():
        if identity == OwnerIdentity.local_main():
            continue
        assert registry.record(identity)
        scoped = SimpleNamespace(
            my_agent_owner_provider=identity.provider, my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
        )
        resident[identity] = SimpleNamespace(config=scoped, scheduler_repository=repo)
    hot = tuple(resident.values())
    pool = SimpleNamespace(
        peek=resident.get, get_cached_only=lambda owner, **kwargs: resident[owner], hard_agents=lambda: hot,
    )
    return SimpleNamespace(agent=agent, paths=fixture.paths), pool, registry


def _settle_terminal_projections(dispatch, pending, directory, owners):
    # 每片最多 16 行，不保证处理满页。原有 96 片无进展预算不变；
    # 只有首次确认本库合成终态的片才不扣预算，每片最多抵一次，合计不超过 owner 数。
    confirmed = set()
    acknowledge = type(pending).acknowledge

    def observe(index, kind, request_id, version, stamp):
        result = acknowledge(index, kind, request_id, version, stamp)
        if result and kind == "terminal" and index.path == pending.path and len(confirmed) < owners:
            confirmed.add(request_id)
        return result

    # 只观察启动期真实 CAS 的返回值；选中、重试、同键再确认都不延长追平。
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(pending), "acknowledge", observe)
        stalled = 0
        for _ in range(96 + owners):
            before = len(confirmed)
            dispatch._projection_lane_step()
            if not dispatch._terminal_projection_startup and pending.settled("terminal", directory):
                return
            if len(confirmed) == before:
                stalled += 1
                if stalled >= 96:
                    break
    pytest.fail("终态投影未追平，不得将启动积压计作空闲")


def _idle_segments(stack, fixture):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
    from agent_py_agent.cli import gateway_loops as loops

    context, pool, registry = _idle_context(fixture)
    paths = context.paths
    dispatch = loops._RequestDispatcher(context, paths)
    stack.callback(dispatch.shutdown)
    # 走生产车道入口，串行推进，禁止 tick 内联再跑一遍。读页用产品现有的同步分支。
    lanes = dispatch.maintenance_lanes
    lanes.running = True
    dispatch._scan_gate.note_ready_stale = lanes._note_ready_stale
    dispatch._scan_gate.note_inbox_changed = lanes._note_inbox_changed
    dispatch._scan_gate.ready_reconcile_in_background = True
    dispatch._ready_executor.saturated = lambda: True
    dispatch._next_connection_budget_log_at = time.monotonic() + 60
    # 先追平真正的启动投影；不能拿 200 人的冷启动积压与 20 人的稳态相比。
    pending = RecoveryPendingIndex(paths.root)
    _settle_terminal_projections(dispatch, pending, paths.terminal, len(fixture.owners))
    for _ in range(32):
        if isinstance(lanes._repair_ready_slice(), loops.LaneIdle):
            break
    else:
        pytest.fail("就绪索引没有进入空闲")

    background = loops._BackgroundMainSupervisor(context)
    stack.callback(background.shutdown)
    background._owner_pool = pool
    background._managed_owner_pool = SimpleNamespace(handles=lambda owner: False, hard_agents=lambda: ())
    background._next_wake_rescan_at = time.monotonic() + background._wake_rescan_interval
    # 一拍最多给 16 个人接上调度器：20 人两拍接完，200 人要十几拍。没接完就开始量，量到的是启动，机器一慢就误报。
    attached = -1
    while attached < len(background._owner_schedulers):
        attached = len(background._owner_schedulers)
        assert not background.tick()
    assert attached >= len(fixture.owners) - 1, f"后台循环只给 {attached} 个人接上了调度器"
    due = loops._GatewaySchedulerDueController(context)
    due._legacy_repair_done = True

    def dispatch_tick():
        # 每轮各取一次到期工作，不等真实间隔；保留所有缓存、分页游标和目录戳。
        dispatch._history_wait._next_at = 0.0
        dispatch._recover_throttle._next_at = 0.0
        assert dispatch.tick() == 0
        assert not dispatch.tick_failed

    def due_tick():
        assert due.tick() == 0

    def background_tick():
        assert not background.tick()
        assert not background._inflight

    return {
        "gateway_request_dispatch.iteration": dispatch_tick,
        "gateway_closing_deadline.iteration": lanes._stop_and_closing_step,
        "gateway_control_operation_retention.iteration": dispatch._retention_lane_step,
        "gateway_request_recovery.iteration": dispatch._recovery_lane_step,
        "gateway_terminal_projection.iteration": dispatch._projection_lane_step,
        "gateway_input_reconcile.iteration": dispatch._reconcile_lane_step,
        "gateway_history_repairs.tick": dispatch._history_repair_lane_step,
        "gateway_ready_index.reconcile": lanes._repair_ready_slice,
        "gateway_scheduler_due.tick": due_tick,
        "gateway_background_main.tick": background_tick,
    }, registry


def _measure(root, size):
    from agent_py_agent.agent.io.sqlite_pool import defer_wal_checkpoints

    root.mkdir(mode=0o700)
    # 造 200 人的数据会把日志写到要收拢的大小，收拢另起线程；同一进程里前面的测试起过线程才碰巧能过。
    with defer_wal_checkpoints(), pytest.MonkeyPatch.context() as patch, ExitStack() as stack:
        _isolate(patch, root)
        fixture = build_synthetic_home(root / "home", size)
        segments, registry = _idle_segments(stack, fixture)
        samples = {name: [] for name in (*segments, "TOTAL")}
        snapshots = []
        for tick in range(3 + _TICKS):
            registry.rows = 0
            start = previous = time.thread_time_ns()
            for name, step in segments.items():
                step()
                end = time.thread_time_ns()
                if tick >= 3:
                    samples[name].append((end - previous) / 1e6)
                previous = end
            if tick >= 3:
                samples["TOTAL"].append((end - start) / 1e6)
                snapshots.append(registry.rows)
        return {key: median(values) for key, values in samples.items()}, median(snapshots)


def test_idle_gateway_cost_does_not_scale_with_owner_count(tmp_path):
    small, small_rows = _measure(tmp_path / "small", 20)
    large, large_rows = _measure(tmp_path / "large", 200)
    # 分段防止总量掩盖局部扫描，另设固定余量吸收计时噪声。条数允许一页小幅波动。
    failures = []
    for name in small:
        if large[name] > 1.5 * small[name] + (1.0 if name == "TOTAL" else 0.25):
            failures.append(name)
    if large_rows > 1.5 * small_rows + 32:
        failures.append("registry_snapshot_rows")
    ranking = sorted(small, key=lambda name: large[name] - small[name], reverse=True)
    lines = [f"median CPU ms/tick ({_TICKS} ticks): 20 -> 200 owners, sorted by delta"]
    lines.extend(f"{name}: {small[name]:.4f} -> {large[name]:.4f}" for name in ranking)
    lines.append(f"registry_snapshot_rows/tick: {small_rows} -> {large_rows}")
    print("\n".join(lines))
    assert not failures, "idle scaling: " + ", ".join(failures)
