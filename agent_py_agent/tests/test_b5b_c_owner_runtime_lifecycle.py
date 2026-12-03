# LLM: Batch 5B 复审接受项 C 组（T5B-02/03/04/22）的回归：内存压力下被提前复核保留的 owner 不再每拍占满名额，
#   压力下的堆归还不被常规归还挡一整个空闲周期；退役时借出中的连接走直接关闭、停放记录被逐出关闭后都删代次表项，
#   从未退役的库删表项不取锁；同一 runner 会话落终态后迟到的心跳不能改回 running；活跃登记本只删离表键、不整表重建。
#   全部用真实 owner 池、真实停放连接与真实子代理持久层；时钟、持久事实读与内存样本用替身。
# 模块用途: 回归 B5B-C 组修复。
from __future__ import annotations

import os
import random
import threading
import time
import types
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_scoped_pool
from agent_py_agent.agent.common import memory_headroom as mh
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.owner_retention import release_idle_owner_agents
from agent_py_agent.agent.owner_scoped_pool import (
    ActiveOwnerRegistry,
    OwnerScopedAgentPool,
    discovery_record_scope,
)
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_t4_r1_parking_review import (  # noqa: F401 - _drain_parked 是自动夹具
    _drain_parked,
    _parked,
    _seed,
    _start,
    _use,
)

GIB = 1024 ** 3
# 有效内存 100 GiB：暂停水位 5 GiB、放行水位 8 GiB；样本 7 GiB 即逼近预算（新工作照常放行）。
MEMORY = 100 * GIB
# 跨线程等待的上限（秒）：只作防挂死的兜底，正常路径靠事件推进。
_WAIT_SECONDS = 10.0


class _Reader:
    # 函数用途: 返回固定的内存样本（不读真实内存）。
    def __call__(self):
        return {"available_bytes": 7 * GIB, "total_bytes": MEMORY, "footprint_bytes": 1, "source": "test", "error": ""}


# LLM: 四个 owner 依次在 100/110/120/130 秒登记（user0 最冷），各有自己的家目录；owner_agent_idle_seconds=600，
#   测试期间常规回收从不触发，只看内存压力下的提前复核。持久事实读记下复核了谁，durable 里的视为有硬事实。
# 函数用途: 搭一套真实 owner 池与登记本，内存闸门已武装且逼近预算。
@pytest.fixture()
def pressure(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery

    clock = [100.0]
    monkeypatch.setattr(owner_scoped_pool.time, "monotonic", lambda: clock[0])
    durable, checked = set(), []

    def has_hard_facts(home):
        checked.append(Path(home).name)
        return Path(home).name in durable

    monkeypatch.setattr(owner_wake_discovery, "_owner_has_hard_facts", has_hard_facts)
    monkeypatch.setattr(owner_retention, "OWNER_MEMORY_PRESSURE_SCAN_COUNT", 2)
    config = AgentConfig(owner_agent_idle_seconds=600)
    pool = OwnerScopedAgentPool(config, tmp_path)
    pool._builder = lambda *args: SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path / args[2].owner_id))
    registry = ActiveOwnerRegistry()
    owners, agents = [], []
    for index, touched in enumerate((100.0, 110.0, 120.0, 130.0)):
        clock[0] = touched
        owner = OwnerIdentity.provider_user("test", f"user{index}")
        registry.record(owner)
        agents.append(pool.get(owner))
        owners.append(owner)
    supervisor = SimpleNamespace(
        _base_agent=SimpleNamespace(config=config), _owner_pool=pool, _registry=registry,
        _active_threads_for_owner=lambda _identity: 0, _curator_inflight={}, _owner_schedulers={},
    )
    gate = mh.MemoryAdmissionGate(requested=500, memory_bytes=MEMORY, reader=_Reader(), clock=lambda: 1000.0)
    monkeypatch.setattr(mh, "_GATE", gate)
    return SimpleNamespace(pool=pool, owners=owners, agents=agents, supervisor=supervisor, clock=clock,
                           durable=durable, checked=checked)


# 函数用途: 返回仍在池里的 owner 序号。
def _resident(world):
    return [index for index, owner in enumerate(world.owners) if world.pool.peek(owner) is world.agents[index]]


# LLM: 最冷的 user0/user1 有持久事实、被提前复核保留；下一拍名额（2）必须轮到 user2/user3，不能还是那两个保留者。
# 函数用途: 锁定被保留的 owner 在复核冷却期内不占提前复核名额。
def test_owners_kept_by_the_early_path_stop_crowding_out_evictable_ones(pressure):
    pressure.durable.update({"user0", "user1"})
    pressure.clock[0] = 150.0
    assert release_idle_owner_agents(pressure.supervisor) == 0
    assert pressure.checked == ["user0", "user1"]
    pressure.clock[0] = 155.0
    assert release_idle_owner_agents(pressure.supervisor) == 2, "撤修复：同两个保留者每拍重新占满名额"
    assert pressure.checked[2:] == ["user2", "user3"] and _resident(pressure) == [0, 1]


# LLM: 全部有持久事实：每个只在被保留后满 OWNER_MEMORY_PRESSURE_RECHECK_SECONDS 才再复核一次，保留表只含这四个。
# 函数用途: 锁定复核冷却到期后重新复核，且保留表有界。
def test_a_kept_owner_is_rechecked_once_its_cooldown_ends(pressure):
    pressure.durable.update({"user0", "user1", "user2", "user3"})
    recheck = owner_retention.OWNER_MEMORY_PRESSURE_RECHECK_SECONDS
    for now, expected in ((150.0, ["user0", "user1"]), (155.0, ["user2", "user3"]), (160.0, []),
                          (150.0 + recheck - 0.5, []), (150.0 + recheck, ["user0", "user1"])):
        pressure.clock[0] = now
        before = len(pressure.checked)
        assert release_idle_owner_agents(pressure.supervisor) == 0
        assert pressure.checked[before:] == expected, now
    assert len(pressure.supervisor._owner_pressure_kept) == 4
    assert _resident(pressure) == [0, 1, 2, 3]


# 函数用途: 记录 gc 与 malloc_trim 调用（只替换 owner_retention 引用的查找函数与 gc.collect）。
def _trim_probe(monkeypatch):
    trims = []
    monkeypatch.setattr(owner_retention.gc, "collect", lambda *_args: 0)
    monkeypatch.setattr(owner_retention, "_glibc_malloc_trim", lambda: trims.append)
    return trims


# LLM: 压力下每拍逐出一个：第一次逐出后归还一次；10 秒后再逐出不归还；距上次归还满 15 秒再逐出时再归还。
#   撤修复时第一次归还按 owner_agent_idle_seconds（600 秒）封住了之后的全部归还。
# 函数用途: 锁定有提前逐出的拍按更短的 OWNER_MEMORY_PRESSURE_TRIM_SECONDS 限频归还堆。
def test_pressure_evictions_trim_the_heap_on_their_own_interval(pressure, monkeypatch):
    trims = _trim_probe(monkeypatch)
    monkeypatch.setattr(owner_retention, "OWNER_MEMORY_PRESSURE_SCAN_COUNT", 1)
    interval = owner_retention.OWNER_MEMORY_PRESSURE_TRIM_SECONDS
    for now, resident, expected in ((150.0, [1, 2, 3], [0]), (160.0, [2, 3], [0]),
                                    (150.0 + interval, [3], [0, 0])):
        pressure.clock[0] = now
        assert release_idle_owner_agents(pressure.supervisor) == 1
        assert (_resident(pressure), trims) == (resident, expected), now


# LLM: 常规归还（按 600 秒周期限频）之后 16 秒来了一次压力归还，必须执行；再过 4 秒的常规归还仍被限频。
#   撤修复（存“下次可归还时刻”）时常规归还把压力归还挡到 600 秒之后。
# 函数用途: 锁定限频按上次归还时刻判，常规归还不会挡住压力下的归还。
def test_a_normal_trim_does_not_hold_off_a_pressure_trim(monkeypatch):
    trims = _trim_probe(monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(owner_retention.time, "monotonic", lambda: clock[0])
    supervisor = types.SimpleNamespace()
    owner_retention._trim_heap_after_release(supervisor, 600.0)
    clock[0] = 116.0
    owner_retention._trim_heap_after_release(supervisor, owner_retention.OWNER_MEMORY_PRESSURE_TRIM_SECONDS)
    clock[0] = 120.0
    owner_retention._trim_heap_after_release(supervisor, 600.0)
    assert trims == [0, 0]


class _BorrowFailed(Exception):
    pass


# LLM: 另一线程借出一条可停放连接并占着，返回结束函数：fail 为真时借用方抛错（归还走直接关闭），否则正常归还。
# 函数用途: 开始一次借用并返回结束它的函数。
def _borrow(path, *, fail):
    holding, release = threading.Event(), threading.Event()

    def body(conn):
        conn.execute("SELECT count(*) FROM proof").fetchone()
        holding.set()
        assert release.wait(_WAIT_SECONDS)
        if fail:
            raise _BorrowFailed("borrower failed")
        return "returned"

    thread, box = _start(lambda: _use(path, body))
    assert holding.wait(_WAIT_SECONDS)

    # LLM: 放行借用线程，等它归还或关闭连接后核对结局。
    # 函数用途: 结束这次借用。
    def finish():
        release.set()
        thread.join(_WAIT_SECONDS)
        assert not thread.is_alive()
        if fail:
            assert isinstance(box.get("error"), _BorrowFailed), box
        else:
            assert box.get("value") == "returned", box

    return finish


# LLM: 退役时唯一的连接借出中，借用方抛错，归还走 close_runtime_connection 的直接关闭；关闭确认后该库已无活连接，
#   代次表项随即删除。撤修复时只有停放出口删表项，这里一直留着。
# 函数用途: 锁定直接关闭的出口也删代次表项。
def test_a_borrow_closed_directly_after_retire_drops_the_epoch_entry(tmp_path):
    path = tmp_path / "busy.sqlite3"
    _seed(path)
    target = Path(os.path.abspath(path))
    finish = _borrow(path, fail=True)
    recovery_guard.retire_parked_runtime_connections(target)
    assert target in recovery_guard._PARKED_EPOCHS, "借出中的连接还活着，表项保留"
    finish()
    assert _parked(path) == []
    assert target not in recovery_guard._PARKED_EPOCHS, "撤修复：直接关闭的出口不删表项"


# LLM: 退役后新开的连接按新代次停放；退役前借出的那条归还时关闭，停放的那条还活着，表项保留；停放的这条被逐出关闭后
#   该库已无活连接，表项删除。撤修复时 _close_parked 确认关闭后不复核，表项一直留着。
# 函数用途: 锁定停放记录关闭后删代次表项。
def test_closing_the_last_parked_connection_drops_the_epoch_entry(tmp_path):
    path = tmp_path / "busy.sqlite3"
    _seed(path)
    target = Path(os.path.abspath(path))
    finish = _borrow(path, fail=False)
    recovery_guard.retire_parked_runtime_connections(target)
    assert _use(path) == 0 and len(_parked(path)) == 1, "退役后新开的连接按新代次停放"
    finish()
    assert len(_parked(path)) == 1 and target in recovery_guard._PARKED_EPOCHS, "停放的连接还活着，表项保留"
    assert recovery_guard.evict_parked_runtime_connection(target) is True
    assert _parked(path) == []
    assert target not in recovery_guard._PARKED_EPOCHS, "撤修复：停放记录关闭后不删表项"


class _CountingLock:
    def __init__(self, inner):
        self.inner, self.entered = inner, 0

    # 函数用途: 计数后进入被包装的锁。
    def __enter__(self):
        self.entered += 1
        return self.inner.__enter__()

    # 函数用途: 退出被包装的锁。
    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)


# LLM: 每次确认关闭都会复核代次表项；从未退役过的库不在表里，复核只能是一次字典成员查找，不取登记锁与停放锁。
# 函数用途: 锁定复核的常态快路径。
def test_pruning_a_never_retired_path_takes_no_lock(tmp_path, monkeypatch):
    held = _CountingLock(recovery_guard._HELD_LOCK)
    parked = _CountingLock(recovery_guard._PARKED_LOCK)
    monkeypatch.setattr(recovery_guard, "_HELD_LOCK", held)
    monkeypatch.setattr(recovery_guard, "_PARKED_LOCK", parked)
    recovery_guard._prune_parked_epoch(Path(os.path.abspath(tmp_path / "never-retired.sqlite3")))
    assert (held.entered, parked.entered) == (0, 0)


# LLM: stop(1.0) 超时后主线程写下终态，在途的一拍心跳随后才提交 running：必须作废，终态与结束时刻保留；
#   换一轮（新 attempt、新 session）照常写 running。
# 函数用途: 锁定同一 runner 会话的终态单调。
@pytest.mark.parametrize("terminal", ["completed", "failed"])
def test_a_late_running_heartbeat_never_reopens_a_finished_session(tmp_path, terminal):
    manager = SubAgentManager(tmp_path / "subagents")
    task = manager.create_run(goal="跑 worker", thought="会话终态单调。", plan=["启动", "完成"])
    task.runner_active_attempt_id = "attempt-1"
    manager.save(task)
    now = time.time()
    session = {"session_id": "session-1", "run_id": task.id, "attempt_id": "attempt-1", "status": "running",
               "heartbeat_at": now}
    assert manager.save_runner_session(task.id, session, now=now)
    assert manager.save_runner_session(task.id, {**session, "status": terminal, "ended_at": now + 1}, now=now + 1)
    assert manager.save_runner_session(task.id, {**session, "heartbeat_at": now + 2}, now=now + 2) is False
    stored = manager.load(task.id)
    assert (stored.attributes["runner_session"]["status"], stored.attributes["runner_session"]["ended_at"]) == (
        terminal, now + 1), "撤修复：迟到的心跳把终态改回 running"
    stored.runner_active_attempt_id = "attempt-2"
    manager.save(stored)
    following = {**session, "session_id": "session-2", "attempt_id": "attempt-2", "heartbeat_at": now + 3}
    assert manager.save_runner_session(task.id, following, now=now + 3)
    assert manager.load(task.id).attributes["runner_session"]["session_id"] == "session-2"


# LLM: B5B 之前的 record：每次开头按在表身份整表重建两张时刻表；其余逐字相同，作差分对照。
# 类用途: 原实现的对照登记本。
class _RebuildingRegistry(ActiveOwnerRegistry):
    # 函数用途: 原实现的 record。
    def record(self, owner, *, hard=True):
        key = (owner.provider, owner.owner_kind, owner.owner_id)
        with self._lock:
            self._recorded_at = {item: value for item, value in self._recorded_at.items()
                                 if item in self._hard or item in self._soft}
            self._recorded_at[key] = time.monotonic()
            self._activity_at = {item: value for item, value in self._activity_at.items()
                                 if item in self._hard or item in self._soft}
            if not owner_scoped_pool._DISCOVERY_RECORD_SCOPE.get():
                self._activity_at[key] = self._recorded_at[key]
            if hard:
                if self._hard.get(key) is not None:
                    self._hard.move_to_end(key)
                    return True
                self._soft.pop(key, None)
                self._hard[key] = owner
                self._hard.move_to_end(key)
                if len(self._hard) + len(self._soft) <= self._max_owners:
                    return True
                if self._soft:
                    self._soft.popitem(last=False)
                else:
                    self._hard.popitem(last=False)
                return True
            if self._soft.get(key) is not None:
                self._soft.move_to_end(key)
                return True
            if key in self._hard:
                self._hard.move_to_end(key)
                return True
            if len(self._hard) + len(self._soft) >= self._max_owners:
                return False
            self._soft[key] = owner
            self._soft.move_to_end(key)
            return True


# LLM: 随机交错硬/软登记（含后台发现作用域）、软满被拒、逐出与空闲摘除；每一步之后新旧两份登记本的分层次序、
#   返回值与两张时刻表必须逐项相同，且新实现原地修改时刻表、不整表重建。
# 函数用途: 锁定只删离表键与整表重建的结果完全一致。
def test_record_prunes_exactly_what_the_full_rebuild_pruned(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(owner_scoped_pool.time, "monotonic", lambda: clock[0])
    rng = random.Random(20261125)
    new, old = ActiveOwnerRegistry(max_owners=4), _RebuildingRegistry(max_owners=4)
    recorded, activity = new._recorded_at, new._activity_at
    owners = [OwnerIdentity.provider_user("test", f"user{index}") for index in range(9)]
    rejected = evicted = 0
    for step in range(3000):
        clock[0] = float(step)
        owner = rng.choice(owners)
        roll = rng.random()
        if roll < 0.15:
            key = (owner.provider, owner.owner_kind, owner.owner_id)
            touched = float(rng.randrange(step + 1))
            assert new.discard_idle(key, touched) == old.discard_idle(key, touched)
        else:
            with discovery_record_scope() if rng.random() < 0.3 else nullcontext():
                listed = new.record(owner, hard=roll < 0.5)
                assert listed == old.record(owner, hard=roll < 0.5)
            # 入表却留下离表键 = 这次逐出了别人；没入表 = 软满被拒。两种都要在序列里真实出现过。
            rejected += not listed
            evicted += bool(listed and new._unlisted)
        assert (list(new._hard), list(new._soft)) == (list(old._hard), list(old._soft)), step
        assert (new._recorded_at, new._activity_at) == (old._recorded_at, old._activity_at), step
    assert rejected and evicted, (rejected, evicted)
    assert new._recorded_at is recorded and new._activity_at is activity, "撤修复：每次 record 整表重建"
