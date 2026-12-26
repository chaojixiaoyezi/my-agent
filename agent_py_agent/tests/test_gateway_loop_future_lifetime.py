"""Completed ordinary Gateway maintenance leaves no consumer-owned Future cycle."""

import errno
import gc
import json
import time
import weakref
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport
from agent_py_agent.agent.gateway_parts.managed_owner_runtime import ManagedOwnerPool
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops


class _Scope(SimpleNamespace):
    """Only the owner work surface is synthetic, not the pool, pin, or Future."""


class _SweepReport(dict):
    pass


@pytest.fixture
def before_cyclic_gc():
    was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.collect()
        if was_enabled:
            gc.enable()


def _io_error():
    return OSError(errno.EIO, "synthetic owner read failed")


def _orphan_controller(root, *, failed, scope_bytes=256):
    config = SimpleNamespace(
        my_agent_home=str(root), orphan_supervision_interval_seconds=60,
        background_owner_workers=1, owner_agent_pool_max_agents=4,
    )
    reconciler = loops._GatewayOrphanReconciler(SimpleNamespace(agent=SimpleNamespace(config=config)))
    pool = OwnerScopedAgentPool(config, root)
    reconciler._owner_pool = pool
    reconciler._managed_owner_pool = ManagedOwnerPool(root, host_options=config, shared_pool=pool)
    scopes, reports, closed = [], [], []

    def build(_config, _root, owner, _workspaces):
        label = owner.owner_id
        scope = _Scope(
            payload=bytearray(scope_bytes),
            tools=SimpleNamespace(close_mcp_clients=lambda: closed.append(label)),
            subagents=SimpleNamespace(
                runtime_db=SimpleNamespace(has_orphan_obligations=lambda: False, has_running_attempt=lambda **_: False),
                persistence=SimpleNamespace(
                    workspace_has_no_subagents=lambda **_: False,
                    run_index=SimpleNamespace(
                        recovery_page=lambda **_: SimpleNamespace(
                            complete=True, run_ids=(), pending_ids=(), after=None),
                    ),
                ),
            ),
        )
        scopes.append(weakref.ref(scope))
        return scope

    def sweep(scope, label):
        assert pool.pinned_count == 1 and scope is scopes[-1]()
        if failed:
            raise _io_error()
        report = _SweepReport(owner=label, provider_supply_redispatched=0, provider_supply_waiting=0)
        reports.append(weakref.ref(report))
        return report

    pool._builder = build
    reconciler._sweep = sweep
    return reconciler, pool, scopes, reports, closed


def _submit_orphan(reconciler, executor, owner):
    reconciler._owner_executor = executor
    assert reconciler._watch(owner, changed=True)
    reconciler._submit_owner_sweeps(time.monotonic())
    key = reconciler._owner_key(owner)
    # Fence the original worker's WorkItem teardown without re-raising the measured Future.
    executor.submit(int, 0).result(timeout=5)
    assert reconciler._owner_inflight[key].done()
    return key


def _evict_scope(pool):
    _key, candidate = pool.scan_idle(time.monotonic())
    assert candidate is not None and pool.evict_idle(*candidate)


def _check_error(output, context, worker_id):
    prefix = "[gateway-loop-error] "
    [line] = [line for line in output.splitlines() if line.startswith(prefix)]
    report = json.loads(line.removeprefix(prefix))
    assert report["error_type"] == "OSError"
    assert f"[Errno {errno.EIO}]" in report["message"]
    assert report["context"] == context
    assert report["worker_id"] == worker_id
    assert "synthetic owner read failed" in report["message"]


@pytest.mark.parametrize("failed", [False, True], ids=["success", "read-error"])
def test_orphan_sweep_releases_completed_future_and_evicted_scope(tmp_path, capsys, before_cyclic_gc, failed):
    reconciler, pool, scopes, reports, closed = _orphan_controller(tmp_path, failed=failed)
    owner = OwnerIdentity.local_user("synthetic-756")
    with DurableDaemonThreadPoolExecutor(max_workers=1) as executor:
        key = _submit_orphan(reconciler, executor, owner)
        future_ref = weakref.ref(reconciler._owner_inflight[key])
        assert pool.pinned_count == 0 and pool.hard_count == 1
        reconciler._collect_finished_sweeps()
        _evict_scope(pool)
    assert closed == [owner.owner_id] and pool.hard_count == 0
    assert not reconciler._owner_inflight
    if failed:
        assert key in reconciler._watched and reconciler._owner_next_at[key] > 0
        _check_error(capsys.readouterr().err, "gateway_orphan_reconcile.owner", "/".join(key))
    else:
        assert key not in reconciler._watched and key in reconciler._idle_until
        assert len(reports) == 1 and reports[0]() is None
        assert not capsys.readouterr().err
    assert (future_ref() is None, scopes[0]() is None) == (True, True)


def _background_controller():
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._inflight = OrderedDict()
    supervisor._active_by_owner = {}
    supervisor._scheduler_lane_owners = set()
    return supervisor


def _submit_background(supervisor, executor, lane, owner, failed, result_refs, wakes, *, payload_bytes=256):
    key = owner, lane

    def work():
        if lane == loops._SCHEDULER_LANE_ID:
            report = _Scope(payload=bytearray(payload_bytes), _note_gateway_scheduler_wake_ids=wakes.extend)
            result = report, ("synthetic-wake",), True
        else:
            report = BackgroundMainAgentReport(lane, "task", "ordinary", "x" * payload_bytes, "local", "", 1.0)
            result = [report]
        result_refs.append(weakref.ref(report))
        if failed:
            raise _io_error()
        return result

    supervisor._inflight[key] = executor.submit(work)
    supervisor._active_by_owner[owner] = {lane}
    if lane == loops._SCHEDULER_LANE_ID:
        supervisor._scheduler_lane_owners.add(owner)
    executor.submit(int, 0).result(timeout=5)
    assert supervisor._inflight[key].done()
    return key


@pytest.mark.parametrize("lane", ["synthetic-thread", loops._SCHEDULER_LANE_ID])
@pytest.mark.parametrize("failed", [False, True], ids=["success", "read-error"])
def test_background_reap_releases_completed_future_and_payload(capsys, before_cyclic_gc, lane, failed):
    supervisor = _background_controller()
    result_refs, wakes = [], []
    owner = OwnerIdentity.local_user("synthetic-756")
    with DurableDaemonThreadPoolExecutor(max_workers=1) as executor:
        key = _submit_background(supervisor, executor, lane, owner, failed, result_refs, wakes)
        future_ref = weakref.ref(supervisor._inflight[key])
        reports = supervisor._collect_finished_ticks()
    assert not supervisor._inflight and not supervisor._active_by_owner
    assert not supervisor._scheduler_lane_owners
    if failed:
        assert reports == [] and wakes == []
        if lane == loops._SCHEDULER_LANE_ID:
            _check_error(capsys.readouterr().err, "gateway_background_main.scheduler_lane", str(owner))
        else:
            _check_error(capsys.readouterr().err, "gateway_background_main.owner_result", str(key))
    elif lane == loops._SCHEDULER_LANE_ID:
        assert reports == [] and wakes == ["synthetic-wake"]
        assert list(supervisor._urgent_schedulers) == [owner]
    else:
        assert len(reports) == 1 and reports[0] is result_refs[0]()
        assert reports[0].task_id == "task" and reports[0].reason == "ordinary" and wakes == []
    del reports
    assert (future_ref() is None, result_refs[0]() is None) == (True, True)


@pytest.mark.parametrize("lane", ["orphan", "synthetic-thread", loops._SCHEDULER_LANE_ID])
def test_observing_a_consumed_failure_still_has_its_original_exception(tmp_path, lane):
    owner = OwnerIdentity.local_user("synthetic-756")
    with DurableDaemonThreadPoolExecutor(max_workers=1) as executor:
        if lane == "orphan":
            reconciler, pool, _, _, _ = _orphan_controller(tmp_path, failed=True)
            key = _submit_orphan(reconciler, executor, owner)
            future = reconciler._owner_inflight[key]
            drain = reconciler._collect_finished_sweeps
        else:
            supervisor = _background_controller()
            key = _submit_background(supervisor, executor, lane, owner, True, [], [])
            future = supervisor._inflight[key]
            drain = supervisor._collect_finished_ticks
        error = future.exception()
        assert type(error) is OSError and error.errno == errno.EIO
        assert error.strerror == "synthetic owner read failed"
        traceback = error.__traceback__
        drain()
        assert future.done() and not future.cancelled() and future.exception() is error
        with pytest.raises(OSError) as got:
            future.result()
        assert got.value is error
        seen = got.value.__traceback__
        while seen is not traceback and seen is not None:
            seen = seen.tb_next
        assert seen is traceback
        if lane == "orphan":
            _evict_scope(pool)
