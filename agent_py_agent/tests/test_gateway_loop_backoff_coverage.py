"""Gateway 全部后台循环的退避/限流/记账覆盖，以及包装异常按原因链归类。

09-29 ENOSPC 真机验收里，scheduler_due 的 tick 在磁盘写满时打了 `SchedulerDueIndexError` 且被归为 programmer_bug；
盘点后发现只有派发循环和后台主循环接了 LoopErrorBackoff。本文件锁定：
1. 维护循环、调度器到期循环、孤儿恢复循环、心跳循环持续出错时：线程不死、打印限流、次数按 loop id 进 loop_health；
   出错等待永远不比循环自己的间隔快（max(interval, 退避)），心跳循环不退避只限流；
2. 派发 tick 的四个段都进同一份账本与限流；只有派发段失败（没请求可派时）让循环退避，恢复/终态投影/输入回执调和
   三个后台修复段失败只推迟各自的下次到期，派发轮询保持 0.2 秒（一张坏回执不能让新消息等 30 秒才被认领）；
3. runtime_error_report 对包装异常只沿显式 __cause__ 找环境类根因（OSError、sqlite3.OperationalError），category 不变
   （programmer_bug），另加 cause_type/cause_category 给循环错误打印和账本用；except/finally 里顺带发生的程序错误不沿
   __context__ 误归；取消工具的"确实不存在"只认 FileNotFoundError，不再把 category == "io" 当不存在。
撤修复即 FAIL，见各用例注释；全部确定性构造。
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.loop_health import loop_health
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.runtime_errors import runtime_error_report
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex, SchedulerDueIndexError
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import LoopErrorBackoff
from agent_py_agent.tests.test_gateway_admission_wait import _paths
from agent_py_agent.tests.test_gateway_dispatcher_resilience import (
    _enqueue,
    _FailingStderr,
    _RecordingStop,
    _stub_dispatcher,
)

_ELEVEN_ERRORS_FROM_0_2 = [0.2, 0.4, 0.8, 1.6, 3.2, 6.4, 12.8, 25.6, 30.0, 30.0, 30.0]


@pytest.fixture(autouse=True)
def _fresh_loop_health():
    loop_health.reset()
    yield
    loop_health.reset()


# LLM: 数打印次数不能靠 fixture 里替换 sys.stderr——pytest 在 call 阶段恢复捕获时会把 sys.stderr 换回自己的文件，
#   setup 阶段的替换会被覆盖；这里包一层真实打印入口，既计数又照常打印到 pytest 捕获的 stderr。
# 函数用途: 记录每次真的走到 _print_gateway_loop_error 的上下文。
@pytest.fixture()
def printed(monkeypatch) -> list[str]:
    calls: list[str] = []
    real = gateway_loops._print_gateway_loop_error

    def record(context: str, worker_id: str, exc: BaseException) -> None:
        calls.append(context)
        real(context, worker_id, exc)

    monkeypatch.setattr(gateway_loops, "_print_gateway_loop_error", record)
    return calls


def _always_failing(calls: dict):
    def tick(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("tick keeps failing")

    return tick


@pytest.mark.parametrize("cursor_state", ["missing", "none", "invalid"])
def test_owner_maintenance_loop_never_retries_faster_than_its_interval(printed, cursor_state) -> None:
    controller = object.__new__(gateway_loops._GatewayOwnerMaintenanceController)
    controller.interval = 60.0
    if cursor_state != "missing":
        controller._idle_compact_cursor = None if cursor_state == "none" else []
    calls = {"n": 0}
    controller.tick = _always_failing(calls)
    stop = _RecordingStop(limit=11)

    controller.run(stop)  # 撤修复：RuntimeError 从这里炸出，或等待变成 0.2 秒重试

    assert calls["n"] == 11 and stop.waits == [60.0] * 11, "退避只能放慢，不能把 60 秒一次的维护变成 0.2 秒重试"
    assert len(printed) == 2, loop_health.snapshot()  # 第 1 次与第 10 次
    assert loop_health.snapshot()["loop_error_counts"] == {"owner-maintenance": 11}
    assert loop_health.snapshot()["last_loop_errors"]["owner-maintenance"]["context"] == "gateway_owner_maintenance.tick"


@pytest.mark.parametrize("cursor_state", ["missing", "none", "invalid"])
def test_owner_maintenance_tick_recovers_and_reuses_its_idle_cursor(tmp_path, monkeypatch, cursor_state) -> None:
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.tests.test_gateway_owner_maintenance import _controller_for

    controller = _controller_for(ensure_my_agent_home(tmp_path), monkeypatch)
    assert isinstance(controller._idle_compact_cursor, dict)
    if cursor_state == "missing":
        del controller._idle_compact_cursor
    else:
        controller._idle_compact_cursor = None if cursor_state == "none" else []
    controller._startup_started_at -= gateway_loops.STARTUP_GRACE_WINDOW_SECONDS + 1

    try:
        assert controller.tick(now=200_000)["failed"] == 0
        cursor = controller._idle_compact_cursor
        assert isinstance(cursor, dict)
        assert controller.tick(now=200_001)["failed"] == 0
        assert controller._idle_compact_cursor is cursor
    finally:
        stop = threading.Event()
        stop.set()
        controller.run(stop)


def test_scheduler_due_loop_backs_off_and_throttles_prints(printed) -> None:
    controller = object.__new__(gateway_loops._GatewaySchedulerDueController)
    controller.interval = 0.2
    controller._due_index = SimpleNamespace(repair_legacy_owner_ledgers=lambda owners_dir: {"scanned": 0, "errors": 0})
    controller._base_agent = SimpleNamespace(home_paths=SimpleNamespace(owners_dir="unused"))
    calls = {"n": 0}
    controller.tick = _always_failing(calls)
    stop = _RecordingStop(limit=11)

    controller.run(stop)  # 撤修复：每 0.2 秒打一条，或异常炸出

    assert calls["n"] == 11 and stop.waits == _ELEVEN_ERRORS_FROM_0_2
    assert len(printed) == 2, loop_health.snapshot()
    assert loop_health.snapshot()["loop_error_counts"] == {"scheduler-due": 11}
    assert loop_health.snapshot()["dispatch_tick_errors"] == 0, "调度器的错误不混进派发计数"


def test_orphan_reconcile_loop_backs_off_and_releases_executors(printed) -> None:
    config = SimpleNamespace(orphan_supervision_interval_seconds=2.0, background_owner_workers=1)
    reconciler = gateway_loops._GatewayOrphanReconciler(SimpleNamespace(agent=SimpleNamespace(config=config)))
    calls = {"n": 0}
    fail = _always_failing(calls)
    workers = []

    def failing_tick():
        if not workers:
            for executor in (reconciler._base_executor, reconciler._owner_executor):
                assert executor is not None
                worker = executor.submit(threading.current_thread).result(timeout=5)
                workers.append((executor, worker))
        fail()

    reconciler._async_tick = failing_tick
    stop = _RecordingStop(limit=11)
    reconciler.run(stop)

    assert calls["n"] == 11 and stop.waits == _ELEVEN_ERRORS_FROM_0_2
    assert len(printed) == 2, loop_health.snapshot()
    assert loop_health.snapshot()["loop_error_counts"] == {"orphan-reconcile": 11}
    assert reconciler._base_executor is None and reconciler._owner_executor is None
    assert [worker.name.split("_", 1)[0] for _, worker in workers] == ["orphan-base", "orphan-owner"]
    for executor, worker in workers:
        with pytest.raises(RuntimeError, match="cannot schedule new futures after shutdown"):
            executor.submit(threading.current_thread)
        worker.join(timeout=5)
        assert not worker.is_alive()


def test_heartbeat_loop_keeps_cadence_but_throttles_prints(printed, monkeypatch, tmp_path) -> None:
    calls = {"n": 0}
    monkeypatch.setattr(gateway_loops, "_write_gateway_heartbeat", lambda paths, agent, *, status, pid, context, queue_stats: _always_failing(calls)())
    monkeypatch.setattr(gateway_loops, "GATEWAY_HEARTBEAT_INTERVAL_SECONDS", 5.0)
    paths = _paths(tmp_path)
    ensure_gateway_folders(paths)
    context = SimpleNamespace(paths=paths, agent=SimpleNamespace(config=SimpleNamespace()))
    stop = _RecordingStop(limit=11)

    gateway_loops._gateway_heartbeat_loop(context, stop)  # 撤修复：每 5 秒打一条不限流

    assert calls["n"] == 11 and stop.waits == [5.0] * 11, "心跳不退避：节奏本身就是限流，退避只会推迟恢复被看见"
    assert len(printed) == 2, loop_health.snapshot()
    assert loop_health.snapshot()["loop_error_counts"] == {"heartbeat": 11}


def test_dispatcher_segment_errors_back_off_when_idle_and_count(printed, monkeypatch, tmp_path) -> None:
    paths = _paths(tmp_path)
    admission = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", admission)
    monkeypatch.setattr(gateway_loops, "admission", admission)
    dispatcher = _stub_dispatcher(paths, [], threading.Event())
    calls = {"n": 0}
    monkeypatch.setattr(gateway_loops, "dispatch_pending_requests", lambda *args, **kwargs: _always_failing(calls)())
    stop = _RecordingStop(limit=11)

    gateway_loops._run_request_dispatch(dispatcher, stop)  # 撤修复：段内错误每 0.2 秒打一条且不退避

    assert calls["n"] == 11 and stop.waits == _ELEVEN_ERRORS_FROM_0_2
    assert len(printed) == 2, loop_health.snapshot()
    snapshot = loop_health.snapshot()
    assert snapshot["dispatch_tick_errors"] == 11 and snapshot["loop_error_counts"] == {"dispatcher": 11}
    assert snapshot["last_dispatch_tick_error"]["context"] == "gateway_request_dispatch.iteration"
    assert snapshot["dispatch_tick_count"] == 11, "段内出错的 tick 照样记起止"


def test_dispatcher_tick_never_runs_lock_sidecar_cleanup(monkeypatch, tmp_path) -> None:
    """60-TUI 实测：整轮锁清扫在派发线程上跑了 775 秒。清扫已移到独立线程，派发 tick 不得再碰锁目录。"""
    paths = _paths(tmp_path)
    admission = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", admission)
    monkeypatch.setattr(gateway_loops, "admission", admission)
    dispatcher = _stub_dispatcher(paths, [], threading.Event())
    monkeypatch.setattr(gateway_loops, "dispatch_pending_requests", lambda *args, **kwargs: 0)
    swept: list = []
    monkeypatch.setattr(gateway_loops, "sweep_orphan_lock_name",
                        lambda directory, name, *, current: swept.append(name) or (False, None))

    dispatcher.tick()
    dispatcher.tick()
    assert swept == [], "派发 tick 不再同步清扫锁 sidecar"


# 函数用途: 建好登记目录并让清扫者只扫这些目录。
def _sweep_dirs(monkeypatch, *directories):
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(gateway_loops, "gateway_lock_sidecar_dirs", lambda paths_: directories)


def test_lock_sidecar_sweeper_full_pass_then_waits_an_hour(monkeypatch, tmp_path) -> None:
    """独立清扫线程：一轮按分片扫完全部登记目录，下一轮按 1 小时节拍再来。"""
    dirs = (tmp_path / "inbox", tmp_path / "processing")
    _sweep_dirs(monkeypatch, *dirs)
    for directory in dirs:
        (directory / "a.lock").write_bytes(b"")
    swept: list = []
    monkeypatch.setattr(gateway_loops, "sweep_orphan_lock_name",
                        lambda directory, name, *, current: swept.append((directory, name)) or (False, None))
    sweeper = gateway_loops._LockSidecarSweeper(_paths(tmp_path))
    interval = gateway_loops._LOCK_SIDECAR_CLEANUP_INTERVAL_SECONDS

    assert sweeper.tick(now=1000.0) is False
    assert swept == [(dirs[0], "a.lock"), (dirs[1], "a.lock")] and sweeper.passes_completed == 1
    swept.clear()
    assert sweeper.tick(now=1000.0 + interval - 1) is False
    assert swept == [], "整轮扫完后按小时节拍等待，紧接着的下一片不再枚举目录"
    assert sweeper.tick(now=1000.0 + interval) is False
    assert len(swept) == 2 and sweeper.passes_completed == 2


def test_lock_sidecar_sweeper_bounds_enumeration_per_slice_and_resumes(monkeypatch, tmp_path) -> None:
    """单片枚举受条数预算约束（非锁条目也计数），下一片沿同一个目录迭代器续读，不重新列目录。"""
    directory = tmp_path / "turn_transitions"
    _sweep_dirs(monkeypatch, directory)
    names = sorted([f"{index:05d}.transition.lock" for index in range(300)]
                   + [f"{index:05d}.transition" for index in range(300)])
    for name in names:
        (directory / name).write_bytes(b"")
    visited: list[str] = []
    monkeypatch.setattr(gateway_loops, "sweep_orphan_lock_name",
                        lambda _directory, name, *, current: visited.append(name) or (False, None))
    opened: list = []
    real_open = gateway_loops._LockSidecarSweeper._open_scan
    monkeypatch.setattr(gateway_loops._LockSidecarSweeper, "_open_scan",
                        staticmethod(lambda path: opened.append(path) or real_open(path)))
    sweeper = gateway_loops._LockSidecarSweeper(_paths(tmp_path))
    budget = gateway_loops._LOCK_SIDECAR_SLICE_ENTRIES

    assert sweeper.tick() is True and len(visited) == budget
    assert sweeper.tick() is True and len(visited) == 2 * budget
    assert sweeper.tick() is False
    assert sorted(visited) == names and opened == [directory]


def test_lock_sidecar_sweeper_resumes_from_persisted_cursor_after_restart(monkeypatch, tmp_path) -> None:
    """重启续扫：游标落盘后新清扫者跳过已读条数接着扫，已处理过的名字不重扫；整轮结束后游标记下一轮时刻。"""
    directory = tmp_path / "input_receipts"
    _sweep_dirs(monkeypatch, directory)
    names = sorted(f"{index:05d}.json.lock" for index in range(600))
    for name in names:
        (directory / name).write_bytes(b"")
    visited: list[str] = []
    monkeypatch.setattr(gateway_loops, "sweep_orphan_lock_name",
                        lambda _directory, name, *, current: visited.append(name) or (False, None))
    paths = _paths(tmp_path)
    first = gateway_loops._LockSidecarSweeper(paths)
    assert first.tick() is True
    first.close()
    done = list(visited)
    visited.clear()

    second = gateway_loops._LockSidecarSweeper(paths)
    while second.tick():
        pass
    assert not set(done) & set(visited), "已扫过的名字不重扫"
    assert sorted(done + visited) == names and second.passes_completed == 1
    cursor = json.loads((paths.root / "projection_state" / "lock_sidecar_sweep.json").read_text(encoding="utf-8"))
    assert cursor["dirs"] == [] and cursor["next_pass_at"] > time.time() + 3000


def test_young_orphan_schedules_the_next_pass_at_its_retention_age(tmp_path) -> None:
    """未到 24h 宽限的孤儿候选：下一轮在它到龄时开始，到龄后按原合同删除；数据仍在的锁不算候选、不提前排期。"""
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    receipts = paths.root / "input_receipts"
    receipts.mkdir(parents=True)
    now, min_age = time.time(), gateway_io._ORPHAN_LOCK_MIN_AGE_SECONDS
    young_orphan, live_lock, live_data = (receipts / name for name in ("young.json.lock", "live.json.lock", "live.json"))
    for path in (young_orphan, live_lock, live_data):
        path.write_bytes(b"")
    young_mtime = now - min_age + 600
    os.utime(young_orphan, (young_mtime, young_mtime))
    live_mtime = now - min_age + 120
    os.utime(live_lock, (live_mtime, live_mtime))

    sweeper = gateway_loops._LockSidecarSweeper(paths)
    while sweeper.tick(now=now):
        pass
    assert young_orphan.exists() and sweeper.passes_completed == 1
    assert sweeper._next_pass_at == pytest.approx(young_mtime + min_age)
    assert sweeper.tick(now=young_mtime + min_age - 1) is False and sweeper.passes_completed == 1
    while sweeper.tick(now=young_mtime + min_age + 1):
        pass
    assert not young_orphan.exists() and live_lock.exists() and live_data.exists()
    assert sweeper.removed_total == 1 and sweeper.passes_completed == 2


def test_young_orphan_revisit_never_comes_sooner_than_the_minimum_gap(monkeypatch, tmp_path) -> None:
    directory = tmp_path / "terminal"
    _sweep_dirs(monkeypatch, directory)
    (directory / "a.lock").write_bytes(b"")
    monkeypatch.setattr(gateway_loops, "sweep_orphan_lock_name", lambda _d, _name, *, current: (False, current + 1.0))
    sweeper = gateway_loops._LockSidecarSweeper(_paths(tmp_path))
    assert sweeper.tick(now=500.0) is False
    assert sweeper._next_pass_at == 500.0 + gateway_loops._LOCK_SIDECAR_REVISIT_MIN_GAP_SECONDS


def test_sweep_keeps_an_old_orphan_lock_held_by_a_live_holder(tmp_path) -> None:
    """单名判定保留原活锁与身份检查：有人持锁的旧孤儿锁不删，释放后才删。"""
    lock_path = tmp_path / "gone.json.lock"
    lock_path.write_bytes(b"")
    old = time.time() - 3 * 24 * 3600
    os.utime(lock_path, (old, old))
    handle = os.fdopen(gateway_io._open_private_lock_descriptor(lock_path), "a+", encoding="utf-8")
    gateway_io._flock_exclusive(handle)
    try:
        assert gateway_io.sweep_orphan_lock_name(tmp_path, lock_path.name, current=time.time()) == (False, None)
        assert lock_path.exists()
    finally:
        handle.close()
    assert gateway_io.sweep_orphan_lock_name(tmp_path, lock_path.name, current=time.time()) == (True, None)
    assert not lock_path.exists()


def test_lock_sidecar_sweeper_removes_only_old_orphans(tmp_path) -> None:
    """真实文件：只删“数据文件已不在且超过 24 小时”的孤儿锁；数据仍在或宽限内的锁保留。"""
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    receipts = paths.root / "input_receipts"
    receipts.mkdir(parents=True)
    old = time.time() - 3 * 24 * 3600
    orphan = receipts / "gone.json.lock"
    live_data = receipts / "live.json"
    live_lock = receipts / "live.json.lock"
    young_orphan = receipts / "young.json.lock"
    for path in (orphan, live_data, live_lock, young_orphan):
        path.write_bytes(b"")
    for path in (orphan, live_data, live_lock):
        os.utime(path, (old, old))

    sweeper = gateway_loops._LockSidecarSweeper(paths)
    while sweeper.tick() or sweeper.passes_completed == 0:
        pass

    assert not orphan.exists()
    assert live_lock.exists() and young_orphan.exists() and live_data.exists()
    assert sweeper.removed_total == 1


def test_recovery_segment_failures_never_slow_dispatch_polling(printed, monkeypatch, tmp_path) -> None:
    paths = _paths(tmp_path)
    admission = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", admission)
    monkeypatch.setattr(gateway_loops, "admission", admission)
    claims: list[str] = []
    dispatcher = _stub_dispatcher(paths, claims, threading.Event())
    deferred: list[float] = []
    dispatcher._recover_throttle = SimpleNamespace(due=lambda: True, defer=deferred.append)  # 恢复段每拍都跑、每拍都失败
    dispatcher.bootstrap_agent = SimpleNamespace(
        config=SimpleNamespace(gateway_request_max_attempts=3, gateway_processing_timeout_seconds=120.0)
    )
    for index in range(3):
        _enqueue(paths, f"req-flow-{index}", f"user-{index}")
    calls = {"n": 0}
    dispatcher._processing_recovery_scan = gateway_loops.ProcessingRecoveryScan()
    monkeypatch.setattr(gateway_loops, "recover_gateway_processing_slice", lambda *a, **k: _always_failing(calls)())

    waits = [gateway_loops._guarded_dispatch_tick(dispatcher) for _ in range(3)]

    assert claims == ["req-flow-0", "req-flow-1", "req-flow-2"] and calls["n"] == 3
    assert waits == [0.0, 0.2, 0.2], "恢复段失败只推迟恢复自己：派发轮询仍是 0.2 秒；撤修复：后两拍 0.4/0.8"
    assert deferred == [0.2, 0.4, 0.8], "恢复段自己的下次到期按该段退避推迟"
    assert loop_health.snapshot()["dispatch_tick_errors"] == 3
    assert len(printed) == 1, loop_health.snapshot()


def test_projection_segment_failures_never_slow_dispatch_polling(printed, monkeypatch, tmp_path) -> None:
    paths = _paths(tmp_path)
    dispatcher = _stub_dispatcher(paths, [], threading.Event())
    clock = {"t": 100.0}
    monkeypatch.setattr(gateway_loops.time, "monotonic", lambda: clock["t"])
    calls = {"n": 0}
    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", lambda *a, **k: _always_failing(calls)())
    dispatcher._next_terminal_projection_at = 0.0

    waits, due_gaps = [], []
    for _ in range(6):
        clock["t"] += 1.0
        waits.append(gateway_loops._guarded_dispatch_tick(dispatcher))
        due_gaps.append(round(dispatcher._next_terminal_projection_at - clock["t"], 6))

    assert waits == [0.2] * 6, "一张坏回执让投影段每次都失败，派发轮询仍是 0.2 秒；撤修复：0.2/0.4/0.8…"
    assert calls["n"] == 5 and due_gaps == [0.75, 0.75, 0.8, 1.6, 0.6, 3.2], "投影段只推迟自己：max(0.75, 该段退避)"
    assert loop_health.snapshot()["dispatch_tick_errors"] == 5 and len(printed) == 1


def test_loop_site_and_wait_after_error_floor() -> None:
    backoff = LoopErrorBackoff()
    assert gateway_loops._wait_after_loop_error(backoff, 1.0) == 1.0
    for _ in range(4):
        backoff.record_failure("k")
    assert backoff.delay() == 1.6 and gateway_loops._wait_after_loop_error(backoff, 1.0) == 1.6
    assert gateway_loops._wait_after_loop_error(backoff, 60.0) == 60.0


def _wrapped(cause: BaseException | None) -> SchedulerDueIndexError:
    try:
        if cause is not None:
            raise cause
        raise SchedulerDueIndexError("scheduler due index claim failed")
    except SchedulerDueIndexError as direct:
        return direct
    except BaseException as exc:
        try:
            raise SchedulerDueIndexError("scheduler due index claim failed") from exc
        except SchedulerDueIndexError as wrapped:
            return wrapped


def test_wrapped_environment_causes_keep_category_and_add_cause_fields() -> None:
    enospc = _wrapped(OSError(errno.ENOSPC, "No space left on device"))
    report = runtime_error_report(enospc, context="gateway_scheduler_due.tick")
    assert report["category"] == "programmer_bug" and report["error_type"] == "SchedulerDueIndexError"  # category 不变
    assert report["cause_type"] == "OSError" and report["cause_category"] == "io"  # 撤修复：没有归因字段

    permission = _wrapped(PermissionError(errno.EACCES, "Permission denied"))  # 不特判 ENOSPC，任何 OSError 都算
    assert runtime_error_report(permission, context="x")["cause_category"] == "io"

    disk_full = _wrapped(sqlite3.OperationalError("database or disk is full"))
    report = runtime_error_report(disk_full, context="gateway_scheduler_due.tick")
    assert report["cause_type"] == "OperationalError" and report["cause_category"] == "io"

    logic = _wrapped(ValueError("bad row"))
    report = runtime_error_report(logic, context="x")
    assert report["category"] == "programmer_bug" and "cause_type" not in report and "cause_category" not in report

    plain = _wrapped(None)
    assert "cause_type" not in runtime_error_report(plain, context="x")


def _raised_in_except_branch() -> BaseException:
    try:
        try:
            raise FileNotFoundError("ledger missing")
        except OSError:
            return {}["fallback"]  # except 分支里的程序错误：__context__ 是那个 OSError，__cause__ 为空
    except KeyError as exc:
        return exc


def _raised_in_finally() -> BaseException:
    try:
        try:
            raise FileNotFoundError("ledger missing")
        finally:
            None.attribute  # noqa: B018 - finally 里的程序错误，__context__ 是前面的 OSError
    except AttributeError as exc:
        return exc


def test_context_only_environment_errors_are_not_attributed() -> None:
    for exc in (_raised_in_except_branch(), _raised_in_finally()):
        assert isinstance(exc.__context__, OSError) and exc.__cause__ is None
        report = runtime_error_report(exc, context="x")  # 撤修复（沿 __context__）：这里会带 cause_category=io
        assert report["category"] == "programmer_bug" and "cause_category" not in report and "cause_type" not in report


def test_cancel_absent_target_only_trusts_file_not_found() -> None:
    from agent_py_agent.agent.agent_core.orchestration.tools import cancel as cancel_tool
    from agent_py_agent.tests.test_tool_scope_resolution import _cancel_agent

    assert cancel_tool._explicit_target_is_absent(_cancel_agent([]), "ghost") is True  # 真的不存在：FileNotFoundError
    locked = _wrapped(sqlite3.OperationalError("database is locked"))
    assert cancel_tool._explicit_target_is_absent(_cancel_agent([], load_error=locked), "child-1") is False
    denied = PermissionError(errno.EACCES, "Permission denied")  # category 是 io，但 run 存在；撤修复：判成不存在
    assert cancel_tool._explicit_target_is_absent(_cancel_agent([], load_error=denied), "child-1") is False


def test_real_due_index_failure_keeps_cause_chain_and_classifies_io(tmp_path) -> None:
    directory_as_db = tmp_path / "scheduler_due.sqlite3"
    directory_as_db.mkdir()
    with pytest.raises(SchedulerDueIndexError) as info:
        SchedulerDueIndex(directory_as_db)  # 库文件路径是个目录：真实的 sqlite 环境错误（root 下也一样），不注入
    assert isinstance(info.value.__cause__, sqlite3.OperationalError)
    report = runtime_error_report(info.value, context="gateway_scheduler_due.initialize")
    assert report["category"] == "programmer_bug" and report["cause_category"] == "io"
    assert report["cause_type"] == "OperationalError"
    assert loop_health.snapshot()["loop_error_counts"] == {}
    loop_health.note_loop_error("scheduler-due", "gateway_scheduler_due.initialize", info.value)
    assert loop_health.snapshot()["last_loop_errors"]["scheduler-due"]["cause_category"] == "io"  # 账本也带归因
