"""Wave V9B 的迁移轮转节拍和 owner 维护提示回归。"""

import json
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.user_space import storage_migration
from agent_py_agent.agent.user_space.owner_maintenance import _maintenance_state_path
from agent_py_agent.cli import gateway_loops as loops

TUI = ("local", "main", "main")
FEISHU = ("feishu", "user", "ou-wave-v9b")


class _ObserveSleep:
    def __init__(self, idle_seconds):
        self.idle_seconds = idle_seconds
        self.delays = []
        self.iterations = 0

    def is_set(self):
        self.iterations += 1
        # 旧实现可能直接跳过 wait(0)，所以迭代数也必须独立封顶。
        return self.iterations > 32 or any(delay >= self.idle_seconds for delay in self.delays)

    def wait(self, delay):
        self.delays.append(delay)
        return False


def _context(root):
    settings = SimpleNamespace(owner_maintenance_scan_interval_seconds=60,
                               retention_scan_slice_ms=75, retention_scan_slice_entries=16,
                               retention_scan_slice_bytes=1 << 20, storage_migration_cpu_budget_percent=25,
                               owner_agent_pool_max_agents=8, background_owner_workers=4)
    owners = root / "owners"
    home = SimpleNamespace(root=root, owners_dir=owners, global_index_dir=root / "global_index",
                           owner_home_dir=owners / "local/main")
    scoped = owners / "providers/feishu/users/ou-wave-v9b"
    home.owner_home_dir.mkdir(parents=True)
    scoped.mkdir(parents=True)
    due_index = SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3")
    agent = SimpleNamespace(config=settings, home_paths=home, scheduler_repository=SimpleNamespace(due_index=due_index))
    return SimpleNamespace(agent=agent), (home.owner_home_dir, scoped)


def _write_scheduler_history(owner, *, count):
    path = owner / "data/scheduler/history.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps({"run_id": f"run-{index}", "ended_at": 1735689600 + index}) + "\n"
                            for index in range(count)), encoding="utf-8")
    return path


def _observe_receipts(monkeypatch, *, on_receipt=None):
    receipts = []
    run = storage_migration.run_storage_migration_slice

    def observe(owner, *, max_rows, max_bytes, slice_seconds, cpu_budget, cold_segment_period, cold_segment_max_bytes):
        receipt = run(owner, max_rows=max_rows, max_bytes=max_bytes, slice_seconds=slice_seconds,
                      cpu_budget=cpu_budget, cold_segment_period=cold_segment_period,
                      cold_segment_max_bytes=cold_segment_max_bytes)
        receipts.append((owner, receipt))
        if on_receipt is not None:
            on_receipt(receipt, max_rows, cpu_budget)
        return receipt

    monkeypatch.setattr(storage_migration, "run_storage_migration_slice", observe)
    return receipts


def test_caught_up_tui_and_feishu_slots_wait_until_the_whole_pass_is_idle(tmp_path, monkeypatch):
    context, homes = _context(tmp_path)
    controller = loops._GatewayStorageMigrationController(context)
    for home in homes:
        _write_scheduler_history(home, count=32)
        # 每个真实域均已追平，之后只读取安静片回执。
        for _ in range(3 * len(storage_migration.DOMAIN_ORDER)):
            storage_migration.run_storage_migration_slice(
                home, max_rows=16, max_bytes=1 << 20, slice_seconds=0.075, cpu_budget=1.0)
        manifest = storage_migration.read_manifest(home)
        assert set(manifest["domains"]) == set(storage_migration.DOMAIN_ORDER)
        assert all(item["state"] == "verified" for item in manifest["domains"].values())
    before = [storage_migration.manifest_path(home).read_bytes() for home in homes]
    clock = SimpleNamespace(wall=100.0, cpu=2.0)
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock.wall))
    monkeypatch.setattr(loops, "_thread_time", lambda: clock.cpu)

    def account(receipt, limit, cpu_budget):
        clock.wall += 0.03
        clock.cpu += 0.008

    receipts = _observe_receipts(monkeypatch, on_receipt=account)
    stop = _ObserveSleep(controller._idle_seconds)
    controller._run_cold_slices(stop)

    assert Counter(owner for owner, _ in receipts) == {home: len(storage_migration.DOMAIN_ORDER) for home in homes}
    assert all(receipt["complete"] and not any(receipt.get(key) for key in ("rows", "segments", "retired", "yielded"))
               for _, receipt in receipts)
    assert stop.delays[:-1] == pytest.approx([controller._budget["slice_seconds"]] * 2)
    assert stop.delays[-1] == 60
    assert [storage_migration.manifest_path(home).read_bytes() for home in homes] == before


def test_migration_keeps_bounded_real_archive_work_and_pays_cpu_debt(tmp_path, monkeypatch):
    context, homes = _context(tmp_path)
    controller = loops._GatewayStorageMigrationController(context)
    sources = {home: _write_scheduler_history(home, count=32) for home in homes}
    before = {home: source.read_bytes() for home, source in sources.items()}
    clock = SimpleNamespace(wall=100.0, cpu=2.0)
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock.wall))
    monkeypatch.setattr(loops, "_thread_time", lambda: clock.cpu)

    def account(receipt, limit, cpu_budget):
        assert limit == 16 and cpu_budget == 0.25
        if receipt.get("rows"):
            clock.wall += 0.05
            clock.cpu += 0.04

    receipts = _observe_receipts(monkeypatch, on_receipt=account)
    progressed = Counter()
    for _ in range(48):
        old_count = len(receipts)
        assert controller.tick()
        if len(receipts) == old_count:
            continue
        owner, receipt = receipts[-1]
        if not receipt.get("rows"):
            continue
        assert 0 < receipt["rows"] <= 16
        assert controller._pack_pause == pytest.approx(0.11)
        progressed[owner] += receipt["rows"]
        if progressed == dict.fromkeys(homes, 32):
            break
    assert progressed == dict.fromkeys(homes, 32)
    for home, source in sources.items():
        state = storage_migration.read_manifest(home)["domains"]["scheduler"]
        assert state["source_highwater"] == state["snapshot_end"] == source.stat().st_size
        assert sum(segment["rows"] for segment in state["sealed_segments"]) == 32
        assert source.read_bytes() == before[home]


def _marker(now, *, epoch, projected, empty):
    return {
        "schema_generation": 1,
        "maintenance_epoch": epoch,
        "last_attempt_at": now,
        "maintenance_partial": True,
        "maintenance_partial_stalled": False,
        "maintenance_partial_attempt_at": now,
        "storage_maintenance": {
            "schema_generation": 1,
            "maintenance_epoch": epoch,
            "pending_kinds": ["local_store_events", "thread_index"],
            "projection_check_pending": ["thread_index"] if projected else [],
            "cursors": {
                "local_store_events": {"after": epoch},
                "thread_index": {"next": epoch, "last_checked_at": now},
            },
            "lane_reports": {
                "local_store_events": {"complete": False, "deferred_reason": "below_threshold", "items": 0, "bytes": 0},
                "thread_index": {"complete": False, "items": 0 if empty else 2, "bytes": 0},
            },
        },
    }


@pytest.mark.parametrize(("projected", "empty"), [(True, False), (False, True)], ids=["check-only", "zero-work"])
def test_owner_hints_leave_passive_projection_and_below_threshold_to_backstop(tmp_path, monkeypatch, projected, empty):
    context, homes = _context(tmp_path)
    now = SimpleNamespace(value=1_800_000_000.0)
    monkeypatch.setattr(loops, "time", SimpleNamespace(time=lambda: now.value, monotonic=time.monotonic))
    hints = loops._OwnerWakeHints(context)
    try:
        hints._continuation_pause = 6
        assert hints.backstop == 60
        for home in homes:
            (home / "retention.json").write_text(
                json.dumps({"maintenance_enabled": True, "maintenance_interval_seconds": 86400}), encoding="utf-8")
            _maintenance_state_path(home).parent.mkdir(exist_ok=True)
        for epoch in range(1, 5):
            for key, home in zip((TUI, FEISHU), homes, strict=True):
                marker = _marker(now.value, epoch=epoch, projected=projected, empty=empty)
                _maintenance_state_path(home).write_text(json.dumps(marker), encoding="utf-8")
                hints.note_maintenance(key, home)
                assert hints._armed.get((key, "maintenance"), now.value) <= now.value
                _, backlog = loops._backlog_lanes(marker)
                assert backlog == frozenset()
            now.value += 6
    finally:
        hints.close()


def test_owner_hints_still_accelerate_actual_budget_backlog(tmp_path):
    context, _ = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    try:
        hints._continuation_pause = 6
        for key in (TUI, FEISHU):
            marker = _marker(100.0, epoch=1, projected=False, empty=False)
            storage = marker["storage_maintenance"]
            storage["lane_reports"]["thread_index"]["deferred_reason"] = "budget_exhausted"
            assert hints._continuation_due(key, marker, 100.0) == 106.0
            marker["maintenance_epoch"] = storage["maintenance_epoch"] = 2
            storage["cursors"]["local_store_events"]["after"] += 1
            storage["cursors"]["thread_index"]["last_checked_at"] += 1
            assert hints._continuation_due(key, marker, 106.0) is None
            marker["maintenance_epoch"] = storage["maintenance_epoch"] = 3
            storage["cursors"]["thread_index"]["next"] += 1
            assert hints._continuation_due(key, marker, 112.0) == 118.0
    finally:
        hints.close()
