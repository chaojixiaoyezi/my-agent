"""双渠道 owner 续扫的真实锁、持久化游标和到期提示回归。"""
from __future__ import annotations

import fcntl
import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_store import candidate_page_index, retention_scan_budget
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.scheduler import timer_service
from agent_py_agent.agent.user_space import owner_maintenance, owner_quota
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_memory_candidates import candidate

START = 1_800_000_000.0
CONFIG = SimpleNamespace(
    owner_maintenance_scan_interval_seconds=600,
    storage_migration_cpu_budget_percent=0,
    retention_scan_slice_entries=128,
    retention_scan_slice_ms=5000,
)


@pytest.fixture(params=["tui", "feishu"])
def owner_homes(tmp_path, request):
    base = ensure_my_agent_home(tmp_path / "home")
    if request.param == "tui":
        return base, base, ("local", "main", "main")
    identity = OwnerIdentity.provider_user("feishu", "ou-b37b")
    scoped = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    return base, scoped, (identity.provider, identity.owner_kind, identity.owner_id)


def _marker(path):
    return json.loads(path.read_bytes())


def _snapshot(path):
    raw = path.read_bytes()
    return raw, path.stat().st_mtime_ns, json.loads(raw)["maintenance_epoch"]


@contextmanager
def _busy_file(anchor):
    lock_path = anchor.with_name(anchor.name + ".lock")
    with lock_path.open("a+b") as lock:
        lock_path.chmod(0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _drive_maintenance_once(monkeypatch, controller):
    # 等待层由测试驱动，保留真实提示消费、owner 轮转、存储入口和 deadline 写入。
    summaries = []
    with monkeypatch.context() as drive:
        drive.setattr(gateway_loops, "_run_loop_with_backoff", lambda _stop, tick, _site: summaries.append(tick()))
        controller.run(threading.Event())
    summary, = summaries
    assert summary["failed"] == 0
    return summary


def test_quota_cooldown_arms_original_owner_timer_and_retries(owner_homes, monkeypatch):
    base, home, key = owner_homes
    wall = START
    clock = SimpleNamespace(**vars(time))
    clock.time = lambda: wall
    clock.monotonic = lambda: 1000 + (wall - START)
    monkeypatch.setattr(gateway_loops, "time", clock)
    monkeypatch.setattr(timer_service, "time", clock)
    context = SimpleNamespace(agent=SimpleNamespace(config=CONFIG, home_paths=base))
    controller = gateway_loops._GatewayOwnerMaintenanceController(context)
    hints = gateway_loops._OwnerWakeHints(context)
    hints.bind_controller("maintenance", controller)
    quota_root = home.owner_home_dir
    marker = home.owner_data_dir / "maintenance.json"
    quota_policy = quota_root / "quota.json"
    try:
        wall += gateway_loops.STARTUP_GRACE_WINDOW_SECONDS + 1
        _drive_maintenance_once(monkeypatch, controller)
        daily_attempt = _marker(marker)["last_attempt_at"]
        quota_policy.write_text(json.dumps({**_marker(quota_policy), "max_disk_mb": 64}))
        seeded = owner_quota.reconcile_owner_quota_slice(quota_root, max_entries=1, max_ms=5000)
        # 841 的基线复跑中两类 owner 的首个单项片都恰好收尾旧盘点；需要给定时器的是一个真正未完成的新盘点。
        if seeded["complete"]:
            seeded = owner_quota.reconcile_owner_quota_slice(quota_root, max_entries=1, max_ms=5000)
        assert seeded["complete"] is False
        assert owner_quota.owner_quota_reconcile_pending(quota_root, require_ledger=True)

        # 机器快时上一轮已把各通道全部做完，新欠账要由下一次按间隔的抽查看到；没做完时下一拍就会续上。都从抽查那一拍数起。
        wall += CONFIG.owner_maintenance_scan_interval_seconds
        with _busy_file(quota_root / owner_quota._QUOTA_LOCK_BASENAME):
            for _ in range(12):
                wall += 1
                _drive_maintenance_once(monkeypatch, controller)
                stalled = _marker(marker)
                if stalled["maintenance_partial_stalled"]:
                    break
            else:
                pytest.fail("配额持续忙碌后没有进入冷却")
            assert stalled["last_attempt_at"] == daily_attempt
            assert stalled["maintenance_partial_attempt_at"] == wall
            assert "quota_busy" in json.dumps(stalled["storage_maintenance"])
            frozen = _snapshot(marker)
            retry_at = wall + 300
            assert hints.index.row(key)["next_maintenance_at"] == retry_at
            timer_key = (key, "maintenance")
            with hints.timer._condition:
                due, generation = hints.timer._heap.get(timer_key)
                assert due == retry_at
            assert key not in controller._priority

        # 锁已经释放。发现页本轮不覆盖目标，只有原期限可唤醒该 Feishu owner。
        monkeypatch.setattr(controller, "_discover_maintenance_owners", lambda *_args: 0)
        maintenance_event = hints.events["maintenance"]
        maintenance_event.clear()
        wall = retry_at - 1
        with hints.timer._condition:
            early = hints.timer._take_due_locked(clock.monotonic())
        assert not any(ready_key == timer_key for ready_key, _generation in early)
        assert not maintenance_event.is_set()
        assert _snapshot(marker) == frozen

        wall = retry_at
        with hints.timer._condition:
            ready = hints.timer._take_due_locked(clock.monotonic())
        assert (timer_key, generation) in ready
        hints.timer._dispatch(ready)
        assert maintenance_event.is_set()
        _drive_maintenance_once(monkeypatch, controller)
        retried = _marker(marker)
        assert retried["maintenance_epoch"] == frozen[2] + 1
        assert retried["maintenance_partial_attempt_at"] == retry_at
        assert "quota_busy" not in json.dumps(retried["storage_maintenance"])
        ledger = _marker(quota_root / owner_quota._QUOTA_LEDGER)
        assert ledger["reconcile_cursor"] != seeded["cursor"]
    finally:
        hints.close()


def _watermark(database):
    with closing(sqlite3.connect(database)) as reader:
        return reader.execute("SELECT offset, complete FROM watermark").fetchone()


@contextmanager
def _busy_candidate_index(database, contention):
    if contention == "flock":
        with _busy_file(database):
            yield
    else:
        with closing(sqlite3.connect(database, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            yield


@pytest.mark.parametrize("contention", ["flock", "sqlite"])
def test_candidate_contention_paces_only_uncommitted_pages(owner_homes, monkeypatch, contention):
    _base, home, _key = owner_homes
    marker = home.owner_data_dir / "maintenance.json"
    assert owner_maintenance.run_owner_retention_if_due(home, now=START, config=CONFIG).ran

    source = home.owner_memory_candidates_jsonl
    source.write_text("".join(json.dumps(candidate(i).to_record()) + "\n" for i in range(1025)))
    database = candidate_page_index.legacy_projection_path(source)
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    budget = retention_scan_budget.RetentionScanBudget.default(CONFIG)
    assert not CandidateService(source).advance_read_index(budget=budget)
    first = _watermark(database)
    assert 0 < first[0] < source.stat().st_size and first[1] == 0

    # 从已停放 pin 扫描的持久状态启动，避免无关游标掩盖候选索引是否推进。
    parked = _marker(marker)
    parked.update(
        retention_scan_partial=True,
        retention_pin_pacing={"pin_only": True, "parked": True, "retries": 2, "candidate_pending": False},
        maintenance_partial=True,
    )
    parked["storage_maintenance"].update(continuation_pending=True, candidate_read_index={"pending": True})
    marker.write_text(json.dumps(parked))

    with _busy_candidate_index(database, contention):
        for tick in range(1, 13):
            current = START + tick
            assert owner_maintenance.run_owner_retention_if_due(home, now=current, config=CONFIG).ran
            stalled = _marker(marker)
            assert stalled["storage_maintenance"]["candidate_read_index"]["pending"] is True
            assert _watermark(database) == first
            if stalled["maintenance_partial_stalled"]:
                break
        else:
            pytest.fail("候选索引持续无提交后没有进入冷却")
        retry_at = current + 300
        frozen = _snapshot(marker)
        assert not owner_maintenance.run_owner_retention_if_due(home, now=current + 1, config=CONFIG).ran
        assert _snapshot(marker) == frozen

    assert not owner_maintenance.run_owner_retention_if_due(home, now=retry_at - 1, config=CONFIG).ran
    assert _snapshot(marker) == frozen
    assert _watermark(database) == first

    assert owner_maintenance.run_owner_retention_if_due(home, now=retry_at, config=CONFIG).ran
    second = _watermark(database)
    assert second[0] > first[0] and second[1] == 0
    progressed = _marker(marker)
    assert progressed["maintenance_epoch"] == frozen[2] + 1
    assert progressed["maintenance_partial_stalled"] is False
    assert progressed["storage_maintenance"]["candidate_read_index"]["pending"] is True
    assert owner_maintenance.run_owner_retention_if_due(home, now=retry_at + 1, config=CONFIG).ran
    third = _watermark(database)
    assert third[0] > second[0] and third[1] == 0
    assert _marker(marker)["maintenance_partial_stalled"] is False
