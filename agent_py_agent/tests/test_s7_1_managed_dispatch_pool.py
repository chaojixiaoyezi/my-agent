"""S7-1（决策 D-3 方案 A）受管后台派工池与 runner_concurrency=auto 单元测试。"""
from __future__ import annotations

import gc
import threading
import time
import weakref
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg_dispatch
from agent_py_agent.agent.agent_core.orchestration.background.dispatch_pool import (
    DISPATCH_POOL_FULL_REASON,
    BackgroundDispatchRejectedError,
    ManagedBackgroundDispatchPool,
    managed_background_dispatch_pool,
    reset_managed_background_dispatch_pool_for_tests,
)
from agent_py_agent.agent.agent_core.orchestration.dispatch.params import DispatchParams
from agent_py_agent.agent.agent_core.runner.dispatch import (
    _resolve_runner_concurrency,
    _runner_concurrency_setting,
)
from agent_py_agent.agent.agent_core.runner.gate import (
    ConcurrentRunnerParams,
    run_concurrent_runners,
)
from agent_py_agent.agent.common import capacity_profile, memory_headroom
from agent_py_agent.agent.concurrency.interrupt import (
    interrupt_by_name,
    is_interrupted,
    is_interruptible_registered,
    wait_interruptibly,
)
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.process_control import reclaim_background_start


@pytest.fixture(autouse=True)
def _clean_s7_1_state(monkeypatch):
    yield
    reset_managed_background_dispatch_pool_for_tests(create=False)
    capacity_profile.reset_gateway_hosted_for_tests()
    monkeypatch.setattr(memory_headroom, "_GATE", None)


def _owner_agent(
    *,
    model_backend: str = "minimax",
    provider: str = "local",
    owner_kind: str = "main",
    owner_id: str = "main",
    subagents=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        config=SimpleNamespace(
            model_backend=model_backend,
            my_agent_owner_provider=provider,
            my_agent_owner_kind=owner_kind,
            my_agent_owner_id=owner_id,
        ),
        home_paths=SimpleNamespace(
            owner_provider=provider,
            owner_kind=owner_kind,
            owner_id=owner_id,
        ),
        subagents=subagents,
    )


def _real_dispatch_agent(tmp_path, *, dispatch_fn=None, provider: str = "local", owner_kind: str = "main",
                         owner_id: str = "main") -> tuple[SubAgentManager, SimpleNamespace]:
    manager = SubAgentManager(
        tmp_path / "runs",
        owner_id=f"{provider}/{owner_id}",
        owner_home_dir=str(tmp_path / "owner"),
    )
    agent = SimpleNamespace(
        config=AgentConfig(
            model_backend="minimax",
            my_agent_owner_provider=provider,
            my_agent_owner_kind=owner_kind,
            my_agent_owner_id=owner_id,
        ),
        home_paths=SimpleNamespace(
            owner_provider=provider,
            owner_kind=owner_kind,
            owner_id=owner_id,
        ),
        root=tmp_path,
        subagents=manager,
        capability_router=object(),
        local_store=None,
    )
    agent.dispatch_subagents = dispatch_fn or (
        lambda _router, _cfg, *, params: SimpleNamespace(summary="ok", records=[])
    )
    return manager, agent


def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met before timeout")


# ---------------------------------------------------------------------------
# 1. Decision D-3 Scheme A routing (Gateway hosted vs pure CLI)
# ---------------------------------------------------------------------------


def test_d3_scheme_a_routing_hosted_vs_pure_cli() -> None:
    assert capacity_profile.is_gateway_hosted() is False
    local_main = _owner_agent(provider="local", owner_kind="main", owner_id="main")
    empty_provider = _owner_agent(provider="", owner_kind="", owner_id="")
    feishu_user = _owner_agent(provider="feishu", owner_kind="user", owner_id="u1")
    local_user = _owner_agent(provider="local", owner_kind="user", owner_id="alice")
    echo_agent = _owner_agent(model_backend="echo", provider="local", owner_kind="main")

    # 纯 CLI（非 Gateway 托管）：local/main 与无 provider 保持持久子进程。
    assert bg_dispatch._use_inprocess_autostart(local_main) is False
    assert bg_dispatch._use_inprocess_autostart(empty_provider) is False
    assert bg_dispatch._use_inprocess_autostart(feishu_user) is True
    assert bg_dispatch._use_inprocess_autostart(local_user) is True
    assert bg_dispatch._use_inprocess_autostart(echo_agent) is True

    # Gateway 托管作用域内：全部 owner（含 local/main）走进程内受管公平池。
    with capacity_profile.gateway_hosted_scope():
        assert capacity_profile.is_gateway_hosted() is True
        assert bg_dispatch._use_inprocess_autostart(local_main) is True
        assert bg_dispatch._use_inprocess_autostart(empty_provider) is True
        assert bg_dispatch._use_inprocess_autostart(feishu_user) is True
        assert bg_dispatch._use_inprocess_autostart(local_user) is True

    # 退出作用域后立即恢复纯 CLI 路由。
    assert capacity_profile.is_gateway_hosted() is False
    assert bg_dispatch._use_inprocess_autostart(local_main) is False


def test_pure_cli_unhosted_spawns_durable_subprocess_while_hosted_uses_managed_pool(
    tmp_path, monkeypatch,
) -> None:
    manager, agent = _real_dispatch_agent(tmp_path)
    task_cli = manager.create_run(goal="pure CLI durable subprocess")
    task_hosted = manager.create_run(goal="gateway hosted pool")

    spawned: list[str] = []

    def fake_spawn(_agent, request, *, wait_owner):
        spawned.append(request.launch_id)
        proc = SimpleNamespace(pid=42424, poll=lambda: None, wait=lambda: 0)
        wait_owner.bind(proc)
        return proc

    monkeypatch.setattr(bg_dispatch, "_spawn_background_dispatch_process", fake_spawn)
    monkeypatch.setattr(
        bg_dispatch,
        "_auto_start_dispatch_args",
        lambda _agent, run_ids, background_launch_id="": (
            object(),
            object(),
            DispatchParams(include_run_ids=list(run_ids), background_launch_id=background_launch_id),
        ),
    )

    # 纯 CLI（未托管）：local/main 走持久子进程路径。
    cli_receipt = bg_dispatch._start_background_dispatch(agent, [task_cli.id])
    assert cli_receipt["status"] == "started"
    assert cli_receipt["background_backend"] == "process"
    assert cli_receipt["pid"] == 42424
    assert len(spawned) == 1

    # Gateway 托管：local/main 走受管进程内池，不再拉起子进程。
    dispatched_runs: list[list[str]] = []
    done = threading.Event()

    def record_dispatch(_router, _cfg, *, params):
        dispatched_runs.append(list(params.include_run_ids))
        done.set()
        return SimpleNamespace(summary="ok", records=[])

    agent.dispatch_subagents = record_dispatch
    pool = reset_managed_background_dispatch_pool_for_tests(max_workers=2, max_queued=8)
    with capacity_profile.gateway_hosted_scope():
        hosted_receipt = bg_dispatch._start_background_dispatch(agent, [task_hosted.id])
        assert hosted_receipt["status"] == "started"
        assert hosted_receipt["acceptance_status"] == "accepted"
        assert hosted_receipt["background_backend"] == "thread"
        assert len(spawned) == 1
        assert done.wait(5)
        assert pool.wait_idle(timeout=5)
    assert dispatched_runs == [[task_hosted.id]]


# ---------------------------------------------------------------------------
# 2. Bounded concurrency, honest receipts & no bare thread proliferation
# ---------------------------------------------------------------------------


def test_bounded_concurrency_and_honest_receipts_without_thread_proliferation() -> None:
    pool = ManagedBackgroundDispatchPool(max_workers=3, max_queued=64)
    lock = threading.Lock()
    active_now = 0
    peak_active = 0
    completed = 0
    worker_tids: set[int] = set()
    gate = threading.Event()
    first_wave_entered = threading.Barrier(3)

    def run_item(index: int) -> None:
        nonlocal active_now, peak_active, completed
        with lock:
            active_now += 1
            peak_active = max(peak_active, active_now)
            worker_tids.add(threading.get_ident())
        try:
            if index < 3:
                first_wave_entered.wait(timeout=5)
                gate.wait(timeout=5)
            else:
                time.sleep(0.002)
        finally:
            with lock:
                active_now -= 1
                completed += 1

    try:
        receipts = []
        for idx in range(36):
            sub = pool.submit(
                owner_key=f"local/user/u{idx % 4}",
                launch_id=f"launch-{idx}",
                fn=run_item,
                args=(idx,),
            )
            receipts.append(sub)
            if idx == 2:
                # 等首批 3 个工位全部占用后再提交后续 33 条，确保后续均诚实返回 queued。
                _wait_until(lambda: pool.snapshot()["active"] == 3)

        assert [r.status for r in receipts[:3]] == ["started", "started", "started"]
        assert all(r.status == "queued" for r in receipts[3:])
        assert pool.snapshot()["queued"] == 33
        gate.set()
        assert pool.wait_idle(timeout=10)
        snap = pool.snapshot()
        assert completed == 36
        assert peak_active <= 3
        assert len(worker_tids) <= 3
        assert len(pool._executor._threads) <= 3
        assert snap["active"] == 0
        assert snap["queued"] == 0
        assert snap["submitted_total"] == 36
        assert snap["completed_total"] == 36
        assert snap["started_immediately_total"] == 3
        assert snap["queued_total"] == 33
    finally:
        gate.set()
        pool.shutdown(wait=True, cancel_futures=True)


def test_inprocess_dispatch_returns_queued_when_all_workers_busy() -> None:
    pool = reset_managed_background_dispatch_pool_for_tests(max_workers=1, max_queued=4)
    entered = threading.Event()
    release = threading.Event()
    second_ran = threading.Event()

    def blocker() -> None:
        entered.set()
        release.wait(timeout=5)

    try:
        first = pool.submit(owner_key="local/main", launch_id="busy-1", fn=blocker)
        assert first.status == "started"
        assert entered.wait(5)

        host = _owner_agent(provider="local", owner_kind="main", owner_id="main")
        request = bg_dispatch._BackgroundDispatchRequest(
            agent=host,
            run_ids=["run-q1"],
            launch_id="queued-launch-1",
            router=object(),
            cfg=object(),
            params=DispatchParams(include_run_ids=["run-q1"], expected_attempt_ids={"run-q1": "att-1"}),
        )
        # 拦截底层 worker 以观察排队回执与后续真正执行。
        original_worker = bg_dispatch._background_dispatch_worker
        try:
            bg_dispatch._background_dispatch_worker = lambda _req: second_ran.set()
            receipt = bg_dispatch._start_inprocess_dispatch(host, request)
        finally:
            bg_dispatch._background_dispatch_worker = original_worker

        assert receipt["status"] == "queued"
        assert receipt["acceptance_status"] == "accepted"
        assert receipt["dispatch_mode"] == "background"
        assert receipt["background_backend"] == "thread"
        assert receipt["launch_id"] == "queued-launch-1"
        assert receipt["thread_name"] == "my-agent-queued-launch-1"
        assert receipt["run_ids"] == ["run-q1"]
        assert not second_ran.is_set()

        release.set()
        assert second_ran.wait(5)
        assert pool.wait_idle(timeout=5)
    finally:
        release.set()


# ---------------------------------------------------------------------------
# 3. Queued job fenced against reclaimed launch (Amendment 3)
# ---------------------------------------------------------------------------


def test_queued_job_whose_launch_was_reclaimed_is_skipped_without_dispatching(tmp_path) -> None:
    pool = reset_managed_background_dispatch_pool_for_tests(max_workers=1, max_queued=4)
    blocker_entered = threading.Event()
    blocker_release = threading.Event()
    dispatch_calls: list[list[str]] = []

    def dispatch_subagents(_router, _cfg, *, params):
        dispatch_calls.append(list(params.include_run_ids))
        return SimpleNamespace(summary="should not run", records=[])

    manager, agent = _real_dispatch_agent(tmp_path, dispatch_fn=dispatch_subagents)
    task = manager.create_run(goal="reclaimed while queued")

    try:
        def hold_worker() -> None:
            blocker_entered.set()
            blocker_release.wait(timeout=5)

        pool.submit(owner_key="local/user/other", launch_id="hold-1", fn=hold_worker)
        assert blocker_entered.wait(5)

        with capacity_profile.gateway_hosted_scope():
            receipt = bg_dispatch.auto_start_tasks(agent, [task], {})
            assert receipt["status"] == "queued"
            assert receipt["acceptance_status"] == "accepted"
            assert manager.load(task.id).attributes["background_start"]["status"] == "launching"

            # 模拟等待超过 180 秒后该启动记录被监督回收成 reclaimed。
            manager.mutate(task.id, reclaim_background_start)
            assert manager.load(task.id).attributes["background_start"]["status"] == "reclaimed"

            blocker_release.set()
            assert pool.wait_idle(timeout=5)

        assert dispatch_calls == []
        assert manager.load(task.id).attributes["background_start"]["status"] == "reclaimed"
        assert agent._background_subagent_dispatches[receipt["launch_id"]]["status"] == "failed"
    finally:
        blocker_release.set()


# ---------------------------------------------------------------------------
# 4. Owner-fair scheduling (noisy owner cannot starve light owner)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("max_workers", [1, 2])
def test_owner_fair_scheduling_prevents_noisy_owner_starving_light_owner(max_workers: int) -> None:
    pool = ManagedBackgroundDispatchPool(max_workers=max_workers, max_queued=64)
    started_order: list[str] = []
    order_lock = threading.Lock()
    initial_entered = threading.Barrier(max_workers)
    gate = threading.Event()

    def run_noisy(idx: int) -> None:
        with order_lock:
            started_order.append(f"noisy-{idx}")
        if idx < max_workers:
            initial_entered.wait(timeout=5)
            gate.wait(timeout=5)
        else:
            time.sleep(0.005)

    def run_light(idx: int) -> None:
        with order_lock:
            started_order.append(f"light-{idx}")
        time.sleep(0.005)

    try:
        for i in range(max_workers + 16):
            pool.submit(owner_key="feishu/user/noisy", launch_id=f"n-{i}", fn=run_noisy, args=(i,))
        _wait_until(lambda: pool.snapshot()["active"] == max_workers)

        # 轻 owner 在重 owner 塞满 16 条排队后到达。
        for j in range(2):
            sub = pool.submit(owner_key="feishu/user/light", launch_id=f"l-{j}", fn=run_light, args=(j,))
            assert sub.status == "queued"

        gate.set()
        assert pool.wait_idle(timeout=10)
        assert len(started_order) == max_workers + 18
        light_positions = [started_order.index("light-0"), started_order.index("light-1")]
        # 轻 owner 必须在排在前面的少量作业内就获调度，绝不会排在 noisy 的 16 条之后。
        assert light_positions[0] <= max_workers + 1
        assert light_positions[1] <= max_workers + 4
    finally:
        gate.set()
        pool.shutdown(wait=True, cancel_futures=True)


# LLM: 集成补测（变异 W3M6 存活）：两个排队 owner 都不低于保障份额时不登记饥饿，ContentionFairShare 全部放行，
#   只剩"活跃最少者优先"决定续派顺序；去掉排序就退化为按排队先后，先排队的重 owner 会抢到工位。
# 函数用途: 验证工位释放时先续派活跃作业最少的排队 owner，即使活跃更多的 owner 排队更早。
def test_freed_worker_prefers_queued_owner_with_fewest_active_jobs() -> None:
    pool = ManagedBackgroundDispatchPool(max_workers=4, max_queued=16)
    started: list[str] = []
    started_lock = threading.Lock()
    gates = {name: threading.Event() for name in ("c1", "a1", "a2", "b1", "a3", "b2")}

    def run(name: str) -> None:
        with started_lock:
            started.append(name)
        gates[name].wait(timeout=5)

    try:
        for owner, name in (("owner/c", "c1"), ("owner/a", "a1"), ("owner/a", "a2"), ("owner/b", "b1")):
            assert pool.submit(owner_key=owner, launch_id=name, fn=run, args=(name,)).status == "started"
        _wait_until(lambda: len(started) == 4)
        # a 占 2 个工位、b 占 1 个，保障份额为 4 // 3 = 1，两者入队时都不算饥饿；a 先排队。
        assert pool.submit(owner_key="owner/a", launch_id="a3", fn=run, args=("a3",)).status == "queued"
        assert pool.submit(owner_key="owner/b", launch_id="b2", fn=run, args=("b2",)).status == "queued"
        gates["c1"].set()
        _wait_until(lambda: len(started) == 5)
        assert started[4] == "b2"
        for gate in gates.values():
            gate.set()
        assert pool.wait_idle(timeout=10)
        assert sorted(started) == ["a1", "a2", "a3", "b1", "b2", "c1"]
    finally:
        for gate in gates.values():
            gate.set()
        pool.shutdown(wait=True, cancel_futures=True)


# ---------------------------------------------------------------------------
# 5. Pool full & S5-9 memory headroom hold (Amendment 4)
# ---------------------------------------------------------------------------


def test_pool_full_records_failed_raises_and_leaves_no_launching_record(tmp_path) -> None:
    pool = reset_managed_background_dispatch_pool_for_tests(max_workers=1, max_queued=1)
    entered = threading.Event()
    release = threading.Event()
    dispatched: list[list[str]] = []
    redispatch_done = threading.Event()

    def on_dispatch(_router, _cfg, *, params):
        dispatched.append(list(params.include_run_ids))
        redispatch_done.set()
        return SimpleNamespace(summary="ok", records=[])

    manager, agent = _real_dispatch_agent(tmp_path, dispatch_fn=on_dispatch)
    task = manager.create_run(goal="pool overflow must stay reclaimable")

    try:
        pool.submit(
            owner_key="local/user/other",
            launch_id="occupy-worker",
            fn=lambda: (entered.set(), release.wait(timeout=5)),
        )
        assert entered.wait(5)
        queued = pool.submit(owner_key="local/user/other", launch_id="occupy-queue", fn=lambda: None)
        assert queued.status == "queued"

        with capacity_profile.gateway_hosted_scope():
            with pytest.raises(BackgroundDispatchRejectedError) as exc_info:
                bg_dispatch._start_background_dispatch(agent, [task.id])
            assert exc_info.value.reason_code == DISPATCH_POOL_FULL_REASON

            # 持久 background_start 必须为 failed（绝不残留 launching），且内存表记为 failed。
            record = manager.load(task.id).attributes["background_start"]
            assert record["status"] == "failed"
            launch_id = record["launch_id"]
            assert agent._background_subagent_dispatches[launch_id]["status"] == "failed"
            assert pool.snapshot()["rejected_pool_full"] == 1

            # 释放占用后，既有调度器可以立即重派同一任务（无需等 180s 过期）。
            release.set()
            assert pool.wait_idle(timeout=5)
            retry_receipt = bg_dispatch.auto_start_tasks(agent, [manager.load(task.id)], {})
            assert retry_receipt["status"] == "started"
            assert redispatch_done.wait(5)
            assert pool.wait_idle(timeout=5)
            assert dispatched == [[task.id]]
    finally:
        release.set()


def test_memory_headroom_low_records_failed_raises_and_recovers_cleanly(tmp_path, monkeypatch) -> None:
    available_bytes = [50 * 1024 * 1024]  # 低于 256 MiB 暂停水位 -> held
    total_bytes = 8 * 1024 * 1024 * 1024
    clock_now = [100.0]

    gate = memory_headroom.MemoryAdmissionGate(
        requested=100,
        memory_bytes=total_bytes,
        reader=lambda: {
            "available_bytes": available_bytes[0],
            "total_bytes": total_bytes,
            "footprint_bytes": 100 * 1024 * 1024,
            "swapouts": None,
            "source": "test",
            "error": "",
        },
        clock=lambda: clock_now[0],
    )
    monkeypatch.setattr(memory_headroom, "_GATE", gate)

    pool = reset_managed_background_dispatch_pool_for_tests(max_workers=2, max_queued=8)
    dispatched: list[list[str]] = []
    done = threading.Event()

    def on_dispatch(_router, _cfg, *, params):
        dispatched.append(list(params.include_run_ids))
        done.set()
        return SimpleNamespace(summary="ok", records=[])

    manager, agent = _real_dispatch_agent(tmp_path, dispatch_fn=on_dispatch)
    task = manager.create_run(goal="memory headroom deferral")

    with capacity_profile.gateway_hosted_scope():
        # 直接调 _start_background_dispatch：抛带 reason_code="memory_headroom" 的异常并落 failed。
        with pytest.raises(BackgroundDispatchRejectedError) as exc_info:
            bg_dispatch._start_background_dispatch(agent, [task.id])
        assert exc_info.value.reason_code == memory_headroom.MEMORY_HOLD_REASON
        record = manager.load(task.id).attributes["background_start"]
        assert record["status"] == "failed"
        assert agent._background_subagent_dispatches[record["launch_id"]]["status"] == "failed"

        # 经 auto_start_tasks：透传 structured status=failed + reason_code=memory_headroom，仍不留 launching。
        receipt = bg_dispatch.auto_start_tasks(agent, [manager.load(task.id)], {})
        assert receipt["status"] == "failed"
        assert receipt["reason_code"] == memory_headroom.MEMORY_HOLD_REASON
        assert manager.load(task.id).attributes["background_start"]["status"] == "failed"
        assert pool.snapshot()["deferred_memory_headroom"] == 2
        assert dispatched == []

        # 内存余量恢复至放行水位以上且进入 open 后，下一次派工立即成功。
        available_bytes[0] = 6 * 1024 * 1024 * 1024
        for _ in range(8):
            clock_now[0] += memory_headroom.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS + 0.1
            gate.refresh()
        assert memory_headroom.foreground_memory_headroom_low() is False

        ok_receipt = bg_dispatch.auto_start_tasks(agent, [manager.load(task.id)], {})
        assert ok_receipt["status"] == "started"
        assert done.wait(5)
        assert pool.wait_idle(timeout=5)
        assert dispatched == [[task.id]]


# ---------------------------------------------------------------------------
# 6. Cooperative cancellation via register_interruptible & clean thread reuse
# ---------------------------------------------------------------------------


def test_cooperative_cancel_via_register_interruptible_and_clean_reuse(tmp_path) -> None:
    pool = reset_managed_background_dispatch_pool_for_tests(max_workers=1, max_queued=4)
    started_first = threading.Event()
    interrupted_caught = threading.Event()
    second_interrupt_flag: list[bool] = []
    second_done = threading.Event()

    def dispatch_subagents(_router, _cfg, *, params):
        if params.include_run_ids == [task1.id]:
            started_first.set()
            try:
                wait_interruptibly(5.0)
            except InterruptedError:
                interrupted_caught.set()
                raise
        else:
            second_interrupt_flag.append(is_interrupted())
            second_done.set()
        return SimpleNamespace(summary="ok", records=[])

    manager, agent = _real_dispatch_agent(tmp_path, dispatch_fn=dispatch_subagents)
    task1 = manager.create_run(goal="cancel me cooperatively")
    task2 = manager.create_run(goal="reuse worker cleanly")

    with capacity_profile.gateway_hosted_scope():
        first_receipt = bg_dispatch.auto_start_tasks(agent, [task1], {})
        assert first_receipt["status"] == "started"
        assert started_first.wait(5)
        thread_name = str(first_receipt["thread_name"])
        assert is_interruptible_registered(thread_name) is True
        assert interrupt_by_name(thread_name) is True
        assert interrupted_caught.wait(5)
        assert pool.wait_idle(timeout=5)
        assert manager.load(task1.id).attributes["background_start"]["status"] == "failed"
        assert is_interruptible_registered(thread_name) is False

        # 复用同一单工位线程运行下一批作业：中断标志必须已彻底清零。
        second_receipt = bg_dispatch.auto_start_tasks(agent, [task2], {})
        assert second_receipt["status"] == "started"
        assert second_done.wait(5)
        assert pool.wait_idle(timeout=5)
        assert second_interrupt_flag == [False]
        assert manager.load(task2.id).attributes["background_start"]["status"] == "finished"


# ---------------------------------------------------------------------------
# 7. Bounded shutdown hook, context isolation, weakref drop & health provider
# ---------------------------------------------------------------------------


def test_gateway_shutdown_hook_is_bounded_drops_queued_and_releases_refs() -> None:
    wedged_entered = threading.Event()
    wedged_release = threading.Event()
    queued_ran: list[int] = []

    class _Payload:
        pass

    payload = _Payload()
    payload_ref = weakref.ref(payload)

    try:
        with capacity_profile.gateway_hosted_scope():
            pool = reset_managed_background_dispatch_pool_for_tests(max_workers=1, max_queued=4)
            pool.submit(
                owner_key="local/main",
                launch_id="wedged-1",
                fn=lambda: (wedged_entered.set(), wedged_release.wait(timeout=5)),
            )
            assert wedged_entered.wait(5)

            sub1 = pool.submit(
                owner_key="local/main",
                launch_id="drop-1",
                fn=lambda item: queued_ran.append(id(item)),
                args=(payload,),
            )
            sub2 = pool.submit(
                owner_key="local/main",
                launch_id="drop-2",
                fn=lambda: queued_ran.append(2),
            )
            assert sub1.status == "queued" and sub2.status == "queued"
            del payload

            before = time.monotonic()
        elapsed = time.monotonic() - before

        assert elapsed < 0.3
        assert pool.is_shutdown is True
        snap = pool.snapshot()
        assert snap["queued"] == 0
        assert snap["dropped_on_shutdown"] == 2
        assert queued_ran == []
        gc.collect()
        assert payload_ref() is None
    finally:
        wedged_release.set()


def test_context_isolation_and_weakref_release_on_worker_reuse() -> None:
    var: ContextVar[str] = ContextVar("s7_1_dispatch_pool_test_var", default="clean")
    pool = ManagedBackgroundDispatchPool(max_workers=1, max_queued=4)
    seen: list[str] = []

    class _JobArg:
        pass

    arg_obj = _JobArg()
    arg_ref = weakref.ref(arg_obj)

    def job1(_arg: object) -> None:
        seen.append(var.get())
        var.set("mutated-by-job1")

    def job2() -> None:
        seen.append(var.get())

    try:
        token = var.set("caller-scope")
        try:
            pool.submit(owner_key="local/main", launch_id="ctx-1", fn=job1, args=(arg_obj,))
            del arg_obj
            assert pool.wait_idle(timeout=5)
            pool.submit(owner_key="local/main", launch_id="ctx-2", fn=job2)
            assert pool.wait_idle(timeout=5)
        finally:
            var.reset(token)
        assert seen == ["clean", "clean"]
        gc.collect()
        assert arg_ref() is None
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def test_health_provider_registered_under_health_metrics_subprocess_admission() -> None:
    pool = managed_background_dispatch_pool()
    snapshot_map = health_metrics.health_provider_snapshot("subprocess_admission")
    assert "background_dispatch_pool" in snapshot_map
    entry = snapshot_map["background_dispatch_pool"]
    for key in (
        "max_workers",
        "active",
        "queued",
        "by_owner_active",
        "deferred_memory_headroom",
        "submitted_total",
        "completed_total",
    ):
        assert key in entry
    assert entry["max_workers"] == pool.max_workers


# ---------------------------------------------------------------------------
# 8. runner_concurrency "auto" capacity mapping & runner/gate.py release
# ---------------------------------------------------------------------------


def test_runner_concurrency_auto_tracks_capacity_profile_and_preserves_explicit(monkeypatch) -> None:
    monkeypatch.setattr(capacity_profile, "_PROFILE", None)
    assert _runner_concurrency_setting("auto") == 8
    assert _runner_concurrency_setting("") == 8
    assert _runner_concurrency_setting(0) == 0
    assert _runner_concurrency_setting("0") == 0
    assert _runner_concurrency_setting("12") == 12
    assert _resolve_runner_concurrency("auto", 20) == 8
    assert _resolve_runner_concurrency(0, 20) == 20

    # 64C / 128 GiB Gateway：auto 放大到 64，显式整数和 0 语义不变。
    monkeypatch.setattr(
        capacity_profile,
        "_PROFILE",
        {"derived": {"subprocess_concurrency": {"value": 64, "bound": "cpu"}}},
    )
    assert _runner_concurrency_setting("auto") == 64
    assert _resolve_runner_concurrency("auto", 100) == 64
    assert _resolve_runner_concurrency("auto", 20) == 20
    assert _resolve_runner_concurrency(0, 100) == 100
    assert _resolve_runner_concurrency(5, 100) == 5

    # 忽略画像上下文（如默认配置缓存构造）保持默认 8。
    with capacity_profile.capacity_profile_ignored():
        assert _runner_concurrency_setting("auto") == 8

    # 32C / 12 GiB：内存派生 18，高于默认下限 8 -> 取 18。
    monkeypatch.setattr(
        capacity_profile,
        "_PROFILE",
        {"derived": {"subprocess_concurrency": {"value": 18, "bound": "memory"}}},
    )
    assert _runner_concurrency_setting("auto") == 18

    # 内存紧张宿主（16C / 2 GiB，memory bound = 3 < 8）：auto 收窄到 3。
    monkeypatch.setattr(
        capacity_profile,
        "_PROFILE",
        {"derived": {"subprocess_concurrency": {"value": 3, "bound": "memory"}}},
    )
    assert _runner_concurrency_setting("auto") == 3
    assert _resolve_runner_concurrency("auto", 20) == 3
    assert _resolve_runner_concurrency(12, 20) == 12
    assert _resolve_runner_concurrency(0, 20) == 20

    # 小核非内存受限宿主（4C / 16 GiB，cpu bound = 4 < 8）：保留下限 8。
    monkeypatch.setattr(
        capacity_profile,
        "_PROFILE",
        {"derived": {"subprocess_concurrency": {"value": 4, "bound": "cpu"}}},
    )
    assert _runner_concurrency_setting("auto") == 8


def test_run_concurrent_runners_keeps_explicit_concurrency_and_drops_completed_jobs(monkeypatch) -> None:
    from agent_py_agent.agent.agent_core.runner import dispatch as runner_dispatch

    peak = 0
    active = 0
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    class _TaskSnapshot:
        def __init__(self, run_id: str) -> None:
            self.id = run_id
            self.attributes: dict[str, object] = {}
            self.role = "worker"
            self.goal = ""
            self.plan: list[str] = []
            self.parent_id = "root"
            self.root_id = "root"

    def fake_worker(_params):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait(timeout=5)
        with lock:
            active -= 1
        return SimpleNamespace(ok=True, status="DONE")

    monkeypatch.setattr(runner_dispatch, "_run_subagent_worker", fake_worker)

    snaps = [_TaskSnapshot(f"r-{i}") for i in range(4)]
    refs = [weakref.ref(item) for item in snaps]
    after_obj = SimpleNamespace(status="DONE")
    agent = SimpleNamespace(
        config=SimpleNamespace(runner_timeout_seconds="off", runner_timeout_by_role={}),
        root="/tmp/my-agent-test",
        local_store=None,
        subagents=SimpleNamespace(load=lambda _run_id: after_obj),
    )
    pending_jobs = [(item.id, item, "") for item in snaps]
    expected_attempts = {item.id: f"att-{item.id}" for item in snaps}
    del snaps

    completed = run_concurrent_runners(
        ConcurrentRunnerParams(
            agent=agent,
            pending_jobs=pending_jobs,
            runner_concurrency=4,
            runner_timeout_seconds=0.0,
            instruction="",
            start_runners=True,
            max_cards=0,
            probe=False,
            expected_attempt_ids=expected_attempts,
        )
    )
    pending_jobs.clear()
    gc.collect()
    assert peak == 4
    assert set(completed) == {"r-0", "r-1", "r-2", "r-3"}
    assert all(ref() is None for ref in refs)
