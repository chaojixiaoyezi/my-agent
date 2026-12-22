"""G032: 停放连接池按库计数与逐出不随全进程库数线性扫描 _PARKED。"""
from __future__ import annotations

import os
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.tests.support.slice_clock import module_clock


class _CountingOrderedDict(OrderedDict):
    """记录 _PARKED 全表遍历时被扫描到的分组条数。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scanned_groups = 0

    def reset_scans(self) -> None:
        self.scanned_groups = 0

    def __iter__(self):
        for key in super().__iter__():
            self.scanned_groups += 1
            yield key

    def items(self):
        return _CountingView(super().items(), self)

    def keys(self):
        return _CountingView(super().keys(), self)

    def values(self):
        return _CountingView(super().values(), self)


class _CountingView:
    def __init__(self, view, owner: _CountingOrderedDict):
        self._view = view
        self._owner = owner

    def __iter__(self):
        for item in self._view:
            self._owner.scanned_groups += 1
            yield item

    def __len__(self):
        return len(self._view)


def _open_shareable_conn(db_path: Path, opener_tag: str = "opener-a") -> sqlite3.Connection:
    resolved = Path(os.path.abspath(db_path))
    resolved.parent.mkdir(parents=True, exist_ok=True)
    if not resolved.exists():
        conn = sqlite3.connect(str(resolved))
        conn.execute("CREATE TABLE IF NOT EXISTS t(id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

    def connect():
        return sqlite3.connect(str(resolved), check_same_thread=False)

    conn = recovery_guard.guarded_runtime_connect(resolved, connect, admission_wait_seconds=0)
    facts = recovery_guard.parked_runtime_facts(resolved)
    key = (resolved, False, opener_tag)
    assert recovery_guard.mark_runtime_connection_shareable(conn, key, opened_facts=facts)
    return conn


def _isolate_parked_state(monkeypatch, *, process_capacity: int = 1000) -> _CountingOrderedDict:
    counting = _CountingOrderedDict()
    monkeypatch.setattr(recovery_guard, "_PARKED", counting)
    monkeypatch.setattr(recovery_guard, "_PARKED_LRU", OrderedDict())
    monkeypatch.setattr(recovery_guard, "_PARKED_BY_PATH", {})
    monkeypatch.setattr(recovery_guard, "_PARKED_PATH_COUNTS", {})
    monkeypatch.setattr(recovery_guard, "_PARKED_EPOCHS", {})
    monkeypatch.setattr(recovery_guard, "_UNCLOSED_PARKED", [])
    monkeypatch.setattr(
        sqlite_pool,
        "_APPLIED_LIMITS",
        sqlite_pool._AppliedSqliteLimits(
            per_db=32,
            per_process=max(process_capacity * 2, 2000),
            cache_per_db=16,
            cache_per_process=process_capacity,
            fd_reserve=64,
            source="test_g032",
        ),
    )
    return counting


def _retire_all_parked(db_paths: list[Path]) -> None:
    for db_path in db_paths:
        recovery_guard.retire_parked_runtime_connections(Path(os.path.abspath(db_path)))


def _measure_groups_scanned_per_return(
    tmp_path: Path,
    monkeypatch,
    *,
    db_count: int,
    cycles: int = 200,
) -> float:
    counting = _isolate_parked_state(monkeypatch, process_capacity=max(db_count * 4, 500))
    db_paths = [tmp_path / f"db_{db_count}_{idx:03d}.sqlite" for idx in range(db_count)]
    try:
        for idx, db_path in enumerate(db_paths):
            conns_for_db = (idx % 3) + 1  # 每个库停放 1~3 条连接
            opened = [_open_shareable_conn(db_path, opener_tag=f"tag-{slot}") for slot in range(conns_for_db)]
            for conn in opened:
                assert recovery_guard.park_runtime_connection(conn) is True

        target_db = Path(os.path.abspath(db_paths[0]))
        target_key = (target_db, False, "tag-0")

        counting.reset_scans()
        for _ in range(cycles):
            conn = recovery_guard.checkout_parked_runtime_connection(target_key)
            assert conn is not None
            assert recovery_guard.park_runtime_connection(conn) is True
        return counting.scanned_groups / cycles
    finally:
        _retire_all_parked(db_paths)


def test_park_return_scanned_groups_constant_across_40_and_120_dbs(tmp_path: Path, monkeypatch) -> None:
    """40 库与 120 库下做 200 轮借还，单次归还扫描到的 _PARKED 分组数必须保持常数。"""
    per_return_40 = _measure_groups_scanned_per_return(tmp_path / "n40", monkeypatch, db_count=40, cycles=200)
    per_return_120 = _measure_groups_scanned_per_return(tmp_path / "n120", monkeypatch, db_count=120, cycles=200)

    assert per_return_40 <= 3.0 and per_return_120 <= 3.0, (
        f"40库每次归还遍历 {per_return_40:.2f} 个分组，120库每次归还遍历 {per_return_120:.2f} 个分组（应均为常数 <= 3）"
    )
    assert per_return_120 == pytest.approx(per_return_40, abs=1.0)


def test_per_db_evict_and_retire_do_not_scan_all_dbs(tmp_path: Path, monkeypatch) -> None:
    """120 库在池时，按单库逐出和按单库退役也不应遍历全进程 _PARKED。"""
    counting = _isolate_parked_state(monkeypatch, process_capacity=600)
    db_paths = [tmp_path / f"evict_db_{idx:03d}.sqlite" for idx in range(120)]
    try:
        for db_path in db_paths:
            conn_a = _open_shareable_conn(db_path, opener_tag="tag-a")
            conn_b = _open_shareable_conn(db_path, opener_tag="tag-b")
            assert recovery_guard.park_runtime_connection(conn_a) is True
            assert recovery_guard.park_runtime_connection(conn_b) is True

        target_evict = Path(os.path.abspath(db_paths[0]))
        counting.reset_scans()
        assert recovery_guard.evict_parked_runtime_connection(target_evict) is True
        evict_scans = counting.scanned_groups

        target_retire = Path(os.path.abspath(db_paths[1]))
        counting.reset_scans()
        assert recovery_guard.retire_parked_runtime_connections(target_retire) == 2
        retire_scans = counting.scanned_groups

        assert evict_scans <= 3, f"单库逐出扫描了 {evict_scans} 个全池分组（120 库）"
        assert retire_scans <= 3, f"单库退役扫描了 {retire_scans} 个全池分组（120 库）"
    finally:
        _retire_all_parked(db_paths)


def test_parking_limit_lru_order_and_per_db_eviction_unchanged(tmp_path: Path, monkeypatch) -> None:
    """单库停放上限、全局 LRU 逐出顺序与按库逐出目标保持与基线一致。"""
    _isolate_parked_state(monkeypatch, process_capacity=100)
    db_a = tmp_path / "db_a.sqlite"
    db_b = tmp_path / "db_b.sqlite"
    db_c = tmp_path / "db_c.sqlite"
    resolved_a = Path(os.path.abspath(db_a))
    resolved_b = Path(os.path.abspath(db_b))
    resolved_c = Path(os.path.abspath(db_c))

    clock = [100.0]

    def fake_monotonic() -> float:
        clock[0] += 1.0
        return clock[0]

    module_clock(monkeypatch, recovery_guard, monotonic=fake_monotonic)
    try:
        # 1. 单库停放上限为 SQLITE_PARKED_PER_DB_COUNT (3)，第 4 条不进入停放池而直接关闭
        a_conns = [_open_shareable_conn(db_a, opener_tag=f"tag-{i}") for i in range(4)]
        assert recovery_guard.park_runtime_connection(a_conns[0]) is True
        assert recovery_guard.park_runtime_connection(a_conns[1]) is True
        assert recovery_guard.park_runtime_connection(a_conns[2]) is True
        assert recovery_guard.park_runtime_connection(a_conns[3]) is False
        with pytest.raises(sqlite3.ProgrammingError):
            _ = a_conns[3].in_transaction

        # 2. 给 db_b 和 db_c 各停放 2 条，确认全局 LRU 顺序
        b1 = _open_shareable_conn(db_b, opener_tag="tag-b1")
        b2 = _open_shareable_conn(db_b, opener_tag="tag-b2")
        c1 = _open_shareable_conn(db_c, opener_tag="tag-c1")
        assert recovery_guard.park_runtime_connection(b1) is True
        assert recovery_guard.park_runtime_connection(b2) is True
        assert recovery_guard.park_runtime_connection(c1) is True

        # 全局逐出最早一条：应逐出 a_conns[0]
        assert recovery_guard.evict_parked_runtime_connection(None) is True
        with pytest.raises(sqlite3.ProgrammingError):
            _ = a_conns[0].in_transaction
        assert recovery_guard.checkout_parked_runtime_connection((resolved_a, False, "tag-0")) is None

        # 3. 按库逐出 db_b：应逐出 db_b 里最早的 b1，保留 b2 且不动 db_a/db_c
        assert recovery_guard.evict_parked_runtime_connection(resolved_b) is True
        with pytest.raises(sqlite3.ProgrammingError):
            _ = b1.in_transaction
        b2_back = recovery_guard.checkout_parked_runtime_connection((resolved_b, False, "tag-b2"))
        assert b2_back is b2
        assert recovery_guard.park_runtime_connection(b2_back) is True

        # db_a 剩余 tag-1、tag-2，db_c 剩余 tag-c1
        a1_back = recovery_guard.checkout_parked_runtime_connection((resolved_a, False, "tag-1"))
        assert a1_back is a_conns[1]
        assert recovery_guard.park_runtime_connection(a1_back) is True
        c1_back = recovery_guard.checkout_parked_runtime_connection((resolved_c, False, "tag-c1"))
        assert c1_back is c1
        assert recovery_guard.park_runtime_connection(c1_back) is True
    finally:
        monkeypatch.setattr(recovery_guard, "time", time)
        _retire_all_parked([db_a, db_b, db_c])
