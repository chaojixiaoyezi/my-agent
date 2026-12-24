"""第 4 批三方盲审 R2：维护车道的唤醒与空载上限。

- T4-01：派发侧记过一次扫描后不会再报同一目录变化。就绪索引车道正在跑步时到来的提示不能丢（步后按平常节拍再跑
  一步、不进退避）；原写入抛错、认领搬运在登记提交后没搬成时，脏行对派发不可见，同样立即唤醒车道。
- T4-08：读视图维护的 owner 标记表容得下 5,000 owner 的整轮轮转，否则每轮都有 owner 变成首访、空载证明永远凑不齐。
- T4-15：有事件中心时对账车道仍登记回执写前唤醒（回执写入不发布 hub("input")），退避中本进程写回执立即唤醒。
- T4-16：本进程有停放连接时控制回执退役车道的空载等待有上限（外部恢复意图要等它扫到才关停放连接）。
- T4-18：hub 终态提示提前唤醒投影车道时，终态投影段自己的空载档位一并复位。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import owner_conversation_store, request_worker
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_event_hub import (
    RequestEventHub,
    bind_hub,
    unbind_hub,
)
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    move_pending_request,
    pending_ready_change,
    register_ready_dirty_waker,
)
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneContinue, LaneIdle

TAG = "t4-r2-test"


@pytest.fixture(autouse=True)
def _drain_parked():
    _retire_all_parked()
    yield
    _retire_all_parked()


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(IdleBackoff, "next_wait", lambda self, idle: 30.0)


# 函数用途: 退役本进程全部停放连接，让“有没有停放连接”的断言不受同进程其他用例影响。
def _retire_all_parked():
    for path in {key[0] for key in tuple(getattr(recovery_guard, "_PARKED", {}))}:
        recovery_guard.retire_parked_runtime_connections(path)


def _paths(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(paths)
    return paths


def _payload(name):
    return {"id": name, "kind": "ask", "status": "pending", "user_id": name, "created_at": 1.0, "not_before_at": 0.0}


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _hub():
    return RequestEventHub(ring_events=64, topic_capacity=8, subscribers_per_topic=4, idle_seconds=60)


# 函数用途: 在守护线程里跑一条车道，返回线程；调用方负责 stop + join。
def _start_lane(lanes, site, step):
    worker = threading.Thread(target=lanes._run, args=(site, step), daemon=True)
    worker.start()
    return worker


def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


# T4-01：车道退避中，派发侧的目录提示唤醒它；这一步之后没有新提示就回到退避（唤醒它的那条提示已被这一步读到，不再
#   多跑一步）。下一次唤醒的那一步跑到中途，派发侧又看到一次目录变化（之后不会再报）：步后按平常节拍再跑一步，
#   而不是睡满 30 s 退避。
def test_a_directory_hint_during_a_step_keeps_the_ready_lane_on_cadence(quiet):
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=None))
    steps = []

    def step():
        steps.append(time.monotonic())
        if len(steps) == 3:
            lanes._note_inbox_changed()
        return LaneIdle(0.7, 30.0)

    worker = _start_lane(lanes, gateway_loops._READY_INDEX_SITE, step)
    try:
        assert _until(lambda: len(steps) == 1 and lanes._ready_backed_off), "首步空载后进入退避"
        lanes._note_inbox_changed()
        assert _until(lambda: len(steps) == 2 and lanes._ready_backed_off), "退避中的提示立即唤醒，步后回到退避"
        time.sleep(1.0)
        assert len(steps) == 2, "唤醒它的提示已被那一步读到，不再按平常节拍多跑一步"
        lanes._note_inbox_changed()
        assert _until(lambda: len(steps) >= 4), "步内到来的提示不能丢：步后按平常节拍再跑一步"
        assert steps[3] - steps[2] < 2.0
    finally:
        lanes.stop(5)
        worker.join(5)
    assert not worker.is_alive()


# T4-01：步内提示把等待改回平常节拍时同时清空空载档位；没有提示时照常退避。
def test_a_step_hint_resets_the_idle_streak_and_is_consumed_once():
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=None))
    idle = IdleBackoff()
    for _ in range(5):
        idle.next_wait(LaneIdle(0.7))
    assert lanes._ready_wait_after_step(30.0, 0.7, 0.2, idle) == 30.0 and lanes._ready_backed_off
    lanes._ready_backed_off = False
    lanes._note_inbox_changed()
    assert not lanes._ready_wake.is_set(), "步内（未退避）只记提示，不加唤醒"
    assert lanes._ready_wait_after_step(30.0, 0.7, 0.2, idle) == 0.7
    assert not lanes._ready_backed_off and idle.idle_streak == 0
    assert lanes._ready_wait_after_step(30.0, 0.7, 0.2, idle) == 30.0 and lanes._ready_backed_off, "提示只用一次"


# T4-01：原写入在登记之后抛错，脏行已提交、对派发不可见：立即唤醒就绪索引车道再原样上抛；正常写完不额外唤醒。
def test_a_failed_write_inside_pending_ready_change_wakes_the_ready_lane(tmp_path):
    with kept_files.writable_process_scope(False):
        paths = _paths(tmp_path)
        calls = []
        unregister = register_ready_dirty_waker(paths.inbox, lambda: calls.append("wake"))
        try:
            with pending_ready_change(paths.inbox / "fine.json", _payload("fine")):
                _write(paths.inbox / "fine.json", _payload("fine"))
            assert calls == []
            with pytest.raises(RuntimeError, match="torn"):
                with pending_ready_change(paths.inbox / "torn.json", _payload("torn")):
                    _write(paths.inbox / "torn.json", _payload("torn"))
                    raise RuntimeError("torn write")
            assert calls == ["wake"]
        finally:
            unregister()


# T4-01：认领搬运先提交脏行再 rename；rename 失败（处理目录不见了）时请求仍在待派发目录里而索引行是脏的，上抛之前
#   立即唤醒车道。搬成了不唤醒（请求已离开待派发目录，脏行隐藏它正是对的）。
def test_a_claimed_move_that_fails_after_committing_wakes_the_ready_lane(tmp_path):
    with kept_files.writable_process_scope(False):
        paths = _paths(tmp_path)
        calls = []
        unregister = register_ready_dirty_waker(paths.inbox, lambda: calls.append("wake"))
        try:
            for name in ("moved", "stuck"):
                with pending_ready_change(paths.inbox / f"{name}.json", _payload(name)):
                    _write(paths.inbox / f"{name}.json", _payload(name))
            move_pending_request(paths.inbox / "moved.json", paths.processing / "moved.json")
            assert (paths.processing / "moved.json").is_file() and calls == []
            (paths.processing / "moved.json").unlink()
            paths.processing.rmdir()
            with pytest.raises(FileNotFoundError):
                move_pending_request(paths.inbox / "stuck.json", paths.processing / "stuck.json")
            assert (paths.inbox / "stuck.json").is_file()
            assert calls == ["wake"]
        finally:
            unregister()


# T4-15：绑定了事件中心的对账车道（等待走 hub("input") 信号）在空载退避中，本进程写回执的写前登记仍立即唤醒它；
#   车道退出后注销钩子。
def test_reconcile_lane_with_an_event_hub_still_wakes_on_receipt_writes(tmp_path, quiet):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.root.mkdir(parents=True)
    hub = _hub()
    bind_hub(paths, hub)
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=paths))
    steps = []
    worker = _start_lane(lanes, gateway_loops._RECONCILE_SITE, lambda: steps.append(time.monotonic()) or LaneIdle(0.75))
    try:
        assert _until(lambda: len(steps) == 1)
        time.sleep(0.4)
        written = time.monotonic()
        pending.record_canonical_change(paths.root / "input_receipts" / "fresh.json")
        assert _until(lambda: len(steps) >= 2), "回执写前登记应唤醒退避中的对账车道"
        assert steps[1] - written < 2.0
    finally:
        lanes.stop(5)
        worker.join(5)
        unbind_hub(paths, hub)
        hub.close()
    assert not worker.is_alive()
    assert not pending._CHANGE_WAKERS.get((str(paths.root), "receipt")), "车道退出后注销唤醒钩子"


# T4-18：hub 终态提示提前唤醒投影车道时，复位派发器上终态投影段自己的空载档位（步返回的推迟秒数来自它）。
def test_a_terminal_hub_wake_runs_the_projection_step_and_keeps_its_idle_streak(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.root.mkdir(parents=True)
    hub = _hub()
    bind_hub(paths, hub)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher._projection_idle_backoff = idle = IdleBackoff()
    for _ in range(4):
        idle.next_wait(LaneIdle(0.75))
    lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
    steps = []
    worker = _start_lane(lanes, gateway_loops._PROJECTION_SITE, lambda: steps.append(time.monotonic()) or 30.0)
    try:
        assert _until(lambda: len(steps) == 1)
        time.sleep(0.3)
        assert idle.idle_streak == 4
        assert hub.publish(("terminal",), "terminal", "req-1", {}) > 0
        assert _until(lambda: len(steps) >= 2), "终态提示唤醒投影车道"
        assert idle.idle_streak == 4, "终态在库里：提示来时这一步就看得到全部，有没有新欠账由它自己判断，档位不凭提示复位"
    finally:
        lanes.stop(5)
        worker.join(5)
        unbind_hub(paths, hub)
        hub.close()
    assert not worker.is_alive()


# T4-18：复位只动已有的档位，不凭空建档；之后终态目录未变的一拍从平常节拍重新倍增。
def test_projection_woken_note_restarts_the_idle_delay_from_cadence(tmp_path):
    paths = _paths(tmp_path)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher._note_projection_woken()
    assert "_projection_idle_backoff" not in dispatcher.__dict__
    dispatcher._projection_page_active = False
    assert dispatcher._projection_idle_delay() == 0.0, "首拍只记目录戳"
    delays = [dispatcher._projection_idle_delay() for _ in range(4)]
    assert delays[0] == 0.75 and delays[-1] > 0.75 * 2
    dispatcher._note_projection_woken()
    assert dispatcher._projection_idle_delay() == 0.75


def _seed(path):
    with sqlite3.connect(path) as seed:
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("CREATE TABLE IF NOT EXISTS proof(value INTEGER)")
    seed.close()


# 函数用途: 在新线程里借一条可停放的投影连接用一次，线程结束前归还（归还即停放）。
def _park_one(path):
    errors = []

    def run():
        try:
            # 大批次共享进程可能已占满闲置缓存；走普通车道的实际回收口，不能伪造停放状态。
            if not sqlite_pool.sqlite_cache_has_room(path):
                assert sqlite_pool.reclaim_scope_cache_slot(path)
            assert sqlite_pool.sqlite_cache_has_room(path)

            def opener():
                return sqlite_scope.connect_projection_sqlite(path, read_only=False, timeout=0)

            with sqlite_scope.scoped_connection(path, False, opener, shared=TAG) as conn:
                assert conn.execute("SELECT count(*) FROM proof").fetchone()[0] == 0
        except Exception as exc:
            errors.append(exc)

    # 线程独立借还，避免继承外层执行段的保留容量上下文；在线程退出后将异常回传主线程。
    thread = threading.Thread(target=Context().run, args=(run,))
    thread.start()
    thread.join(30)
    assert not thread.is_alive()
    if errors:
        raise errors[0]


def _retention_dispatcher(result):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._retain_control_operations_once = lambda: result
    dispatcher._run_segment = lambda _site, _backoff, operation, lane=False: operation() or 0.0
    return dispatcher


# T4-16：控制回执退役车道扫到目录尾时声明空载；本进程有停放连接时空载等待不超过停放恢复扫的上限，没有时照旧。
def test_retention_lane_caps_its_idle_wait_only_while_connections_are_parked(tmp_path):
    dispatcher = _retention_dispatcher({"complete": True})
    assert not recovery_guard.parked_runtime_connections_present()
    result = dispatcher._retention_lane_step()
    assert isinstance(result, LaneIdle) and result.due_seconds is None, "无停放连接：空载封顶照旧"
    path = tmp_path / "parked.sqlite3"
    _seed(path)
    _park_one(path)
    with recovery_guard._PARKED_LOCK:
        assert len(recovery_guard._PARKED[(Path(os.path.abspath(path)), False, TAG)]) == 1
    assert recovery_guard.parked_runtime_connections_present()
    result = dispatcher._retention_lane_step()
    assert isinstance(result, LaneIdle)
    assert result.due_seconds == gateway_loops.GATEWAY_PARKED_RECOVERY_SWEEP_SECONDS
    idle = IdleBackoff()
    for _ in range(10):
        idle.next_wait(LaneIdle(0.2))
    assert idle.next_wait(result) <= gateway_loops.GATEWAY_PARKED_RECOVERY_SWEEP_SECONDS, "退避再深也不越过上限"
    assert isinstance(_retention_dispatcher({"budget_exhausted": True})._retention_lane_step(), LaneContinue)
    recovery_guard.retire_parked_runtime_connections(Path(os.path.abspath(path)))
    assert not recovery_guard.parked_runtime_connections_present()
    assert dispatcher._retention_lane_step().due_seconds is None


# T4-08：5,000 个 owner 轮转两整轮：第二轮每个 owner 都与上次标记相同，全部证明无事（上限 4,096 时每轮中途整表清空，
#   一部分 owner 永远是首访）。
def test_view_marks_hold_a_full_rotation_of_the_owner_target(tmp_path, monkeypatch):
    views = object.__new__(gateway_loops._GatewayViewMaintenance)
    views.config = None
    views.control = None
    views._view_marks = OrderedDict()
    monkeypatch.setattr(gateway_loops, "_commit_gateway_background", lambda _control, operation, **_k: operation())

    def refresh(_store, *, config, run_slice, stop_requested):
        run_slice(lambda: {"coverage": "complete", "generation": 1, "publication_position": 7})

    monkeypatch.setattr(owner_conversation_store, "refresh_owner_conversation_views", refresh)
    stop = threading.Event()
    owners = [f"owner-{index}" for index in range(5000)]
    stores = {owner: SimpleNamespace(storage=SimpleNamespace(root=tmp_path / owner)) for owner in owners}
    assert not any(views._refresh_store(stores[owner], owner, stop) for owner in owners), "首轮都是首访"
    assert all(views._refresh_store(stores[owner], owner, stop) for owner in owners), "第二轮整轮证明无事"
