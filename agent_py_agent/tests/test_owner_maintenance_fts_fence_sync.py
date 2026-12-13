"""FTS 投影写者与 storage_maintenance 同轮发表；旧版落后快照自愈且不续旧游标；并发写者与非法快照仍按围栏拒绝。

TUI（local/main）与飞书 scoped owner 两侧走同一真实入口；领域通道只绑定一个按游标删文件的探针通道，
用来观察"是否按旧续点执行删除"，其余通道保持未接线的原保留回执。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import fts_upgrade
from agent_py_agent.agent.user_space import owner_maintenance, owner_quota
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_issues_w1_lane_framework import _bind_lane, _missing_lanes

START = 1_800_000_000.0
# 现场两个飞书 owner 的真实落后形状：u-1 top=32730/storage=32644，ou_4e9d top=32728/storage=32723。
WEDGED_TOP, WEDGED_STORAGE, WEDGED_DECISION = 32730, 32644, 32629
LANE = "compact_checkpoints"
VICTIM = "compact/stale-cursor-victim.json"
CONFIG = SimpleNamespace(
    owner_maintenance_scan_interval_seconds=600,
    storage_migration_cpu_budget_percent=0,
    retention_scan_slice_entries=128,
    retention_scan_slice_ms=5000,
)
# 各到期来源的触发时刻：停滞 partial 的重试点、配额欠账（FTS 同时到期）与日周期。
TRIGGER_AT = {"partial_retry": START + 301, "quota_pending": START + 61, "daily": START + 86_401}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, doc):
    path.write_text(json.dumps(doc), encoding="utf-8")


def _fences(doc):
    storage = doc.get("storage_maintenance")
    return doc["maintenance_epoch"], storage.get("maintenance_epoch") if isinstance(storage, dict) else None


# 函数用途: 建一个真实 owner home（TUI 主 owner 或飞书 scoped owner），绑定探针通道后跑一次真实完整维护作为前像。
def _make_owner(base, channel):
    if channel == "tui":
        home = base
    else:
        identity = OwnerIdentity.provider_user("feishu", "u-1")
        home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    # 现场 owner 都有 workspace 目录；夹具让FTS冷发现每 60 秒到期一次（无库时 complete 恒为 False），作围栏序列的载体。
    (home.owner_home_dir / "workspace" / "runtime" / "workspaces").mkdir(parents=True, exist_ok=True)
    seeded = owner_maintenance.run_owner_retention_if_due(home, now=START, config=CONFIG)
    assert seeded.ran and seeded.apply_outcome == "applied"
    path = home.owner_data_dir / "maintenance.json"
    doc = _read(path)
    assert doc["retention_scan_partial"] is False
    assert doc["local_store_fts_upgrade"]["complete"] is False
    assert _fences(doc)[0] == _fences(doc)[1]
    return SimpleNamespace(home=home, path=path, channel=channel)


# 函数用途: 探针通道按游标里的 delete_next 删除 owner 下文件，记录每次收到的游标。
def _bind_probe_lane(monkeypatch):
    seen = []

    def lane(request):
        cursor = dict(request.cursor)
        seen.append(cursor)
        target = cursor.get("delete_next")
        if isinstance(target, str):
            (request.home.owner_home_dir / target).unlink(missing_ok=True)
        return {"cursor": {"after": "fresh-page"}, "complete": True, "items": 1, "bytes": 0}

    _missing_lanes(monkeypatch)
    _bind_lane(monkeypatch, lane, kind=LANE)
    return seen


@pytest.fixture(params=["tui", "feishu"])
def owner(tmp_path, monkeypatch, request):
    # 空闲退避外的原60秒冷发现节拍只作本文件围栏序列的写者载体；退避本身由test_r5_idle_fts_discovery覆盖。
    monkeypatch.setattr(fts_upgrade, "FTS_UPGRADE_IDLE_DISCOVERY_SECONDS", fts_upgrade.FTS_UPGRADE_INTERVAL_SECONDS)
    seen = _bind_probe_lane(monkeypatch)
    fixture = _make_owner(ensure_my_agent_home(tmp_path / "home"), request.param)
    fixture.lane_cursors = seen
    return fixture


# 函数用途: 打开有限配额并留下一轮未走完的配额账，复现现场 u-1 的"配额欠账到期、日周期未到"。
def _seed_quota_pending(home):
    quota_policy = home.owner_home_dir / "quota.json"
    _write(quota_policy, {**_read(quota_policy), "max_disk_mb": 64})
    # 前像那一拍按时间额度对账，可能停在一轮末尾；单项片先把它走完，再开出一轮必然未完的新对账。
    for _ in range(3):
        sliced = owner_quota.reconcile_owner_quota_slice(home.owner_home_dir, max_entries=1, max_ms=5000)
        if sliced["complete"] is False:
            break
    assert owner_quota.owner_quota_reconcile_pending(home.owner_home_dir, require_ledger=True)


# 函数用途: 把前像改成现场落后形状：top 已被只推进 top-level 的写者抬高，storage 快照仍带旧删除续点与旧待续集合。
def _wedge(fixture, *, trigger, top=WEDGED_TOP, storage_epoch=WEDGED_STORAGE, storage_generation=1):
    doc = _read(fixture.path)
    storage = doc["storage_maintenance"]
    storage.update(maintenance_epoch=storage_epoch, pending_kinds=[LANE], next_kind=LANE, partial=True,
                   continuation_pending=True, retention_deletion_safe=True)
    if storage_generation is None:
        storage.pop("schema_generation")
    else:
        storage["schema_generation"] = storage_generation
    storage.setdefault("cursors", {})[LANE] = {"delete_next": VICTIM}
    doc.update(maintenance_epoch=top, retention_decision_epoch=WEDGED_DECISION, maintenance_partial=False,
               local_store_fts_upgrade={**doc["local_store_fts_upgrade"], "complete": False, "status": "discovery"})
    if trigger == "partial_retry":
        doc.update(maintenance_partial=True, maintenance_partial_stalled=True, maintenance_partial_attempt_at=START)
    _write(fixture.path, doc)
    if trigger == "quota_pending":
        _seed_quota_pending(fixture.home)
    victim = fixture.home.owner_home_dir / VICTIM
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_text("{}", encoding="utf-8")
    return victim


# 函数用途: 记录真实配额续片与保留服务是否被调用，原实现照常执行。
def _spy(monkeypatch, name):
    calls = []
    original = getattr(owner_maintenance, name)

    def wrapper(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner_maintenance, name, wrapper)
    return calls


# 函数用途: 逐拍续作到 partial 维护停滞退避（现场 ou_4e9d 的形状），返回退避后的重试时刻。
def _stall(fixture):
    current = START
    for _ in range(12):
        doc = _read(fixture.path)
        if doc["maintenance_partial"] is True and doc["maintenance_partial_stalled"] is True:
            return max(doc["last_attempt_at"], doc["maintenance_partial_attempt_at"]) + 300
        current += 1
        owner_maintenance.run_owner_retention_if_due(fixture.home, now=current, config=CONFIG)
    pytest.fail("前像维护没有在有限拍内进入停滞退避")


# Test 1：FTS 投影写者推进 top-level 时同步推进同轮 storage 快照，紧接着的配额续片不再撞围栏。
def test_fts_projection_advances_storage_fence_and_quota_slice_follows(owner):
    previous = _read(owner.path)
    epoch = previous["maintenance_epoch"]
    projection = {**previous["local_store_fts_upgrade"], "next_at": START + 120}
    with owner_maintenance.locked_json_path(owner.path):
        written = owner_maintenance._write_local_fts_projection(owner.path, previous, projection)
    assert written.ran and written.status == "index_maintenance"
    after = _read(owner.path)
    assert _fences(after) == (epoch + 1, epoch + 1)
    assert after["storage_maintenance"]["schema_generation"] == after["schema_generation"] == 1
    unchanged = {key: value for key, value in previous["storage_maintenance"].items() if key != "maintenance_epoch"}
    assert {key: value for key, value in after["storage_maintenance"].items() if key != "maintenance_epoch"} == unchanged
    with owner_maintenance.locked_json_path(owner.path):
        carried = owner_maintenance._run_quota_continuation_slice(
            owner.path, owner.home, after, START + 2, quota_max_ms=25, quota_max_entries=4,
            include_global_indexes=False)
    assert carried.ran and carried.carried
    assert _fences(_read(owner.path)) == (epoch + 2, epoch + 2)


# Test 1（入口复现）：现场序列——partial 停滞退避期间 FTS 每 60 秒到期只写投影，退避到点后走配额续片；
#   修复前 FTS 写者只推进 top-level，重试拍 MAINTENANCE_FENCE_CONFLICT 且此后每拍同样失败。
def test_live_sequence_fts_ticks_then_quota_continuation_never_conflicts(owner, monkeypatch):
    retry_at = _stall(owner)
    epoch = _fences(_read(owner.path))[0]
    fts_ticks = [current for current in (START + 61, START + 122, START + 183) if current < retry_at]
    assert fts_ticks
    for offset, current in enumerate(fts_ticks, start=1):
        fts_tick = owner_maintenance.run_owner_retention_if_due(owner.home, now=current, config=CONFIG)
        assert fts_tick.ran and fts_tick.status == "index_maintenance"
        assert _fences(_read(owner.path)) == (epoch + offset, epoch + offset)

    epoch += len(fts_ticks)
    continuation = _spy(monkeypatch, "_run_quota_continuation_slice")
    quota_tick = owner_maintenance.run_owner_retention_if_due(owner.home, now=retry_at, config=CONFIG)
    assert quota_tick.ran and quota_tick.carried and len(continuation) == 1
    assert _fences(_read(owner.path)) == (epoch + 1, epoch + 1)
    for tick in range(1, 4):
        owner_maintenance.run_owner_retention_if_due(owner.home, now=retry_at + tick * 61, config=CONFIG)
        top, storage = _fences(_read(owner.path))
        assert top == storage


# Test 2：现场已落后的 maintenance.json 在下一拍自愈：丢弃旧 storage 快照、重新判定保留、通道从头开新一轮，
#   旧续点不触发删除；之后每拍 top 与 storage 同轮。三种到期来源分别对应现场 ou_4e9d、u-1 与日周期。
@pytest.mark.parametrize("trigger", sorted(TRIGGER_AT))
def test_wedged_snapshot_self_heals_without_stale_cursor_deletions(owner, monkeypatch, trigger):
    victim = _wedge(owner, trigger=trigger)
    current = TRIGGER_AT[trigger]
    assert owner_maintenance.owner_maintenance_due(owner.home.owner_home_dir, now=current)
    assert owner_maintenance.owner_retention_maintenance_at(owner.home.owner_home_dir, now=current) == current
    continuation = _spy(monkeypatch, "_run_quota_continuation_slice")
    decisions = _spy(monkeypatch, "apply_owner_retention")
    owner.lane_cursors.clear()

    healed = owner_maintenance.run_owner_retention_if_due(owner.home, now=current, config=CONFIG)

    assert healed.ran and not healed.carried and healed.epoch == WEDGED_TOP + 1
    assert continuation == [] and len(decisions) == 1
    assert victim.exists(), "旧 storage 续点不能驱动删除"
    assert owner.lane_cursors and all("delete_next" not in cursor for cursor in owner.lane_cursors)
    doc = _read(owner.path)
    assert _fences(doc) == (WEDGED_TOP + 1, WEDGED_TOP + 1)
    assert doc["retention_decision_epoch"] == WEDGED_TOP + 1
    assert "delete_next" not in json.dumps(doc["storage_maintenance"])
    assert doc["storage_maintenance"]["pass_started_at"] == current

    for tick in range(1, 6):
        owner_maintenance.run_owner_retention_if_due(owner.home, now=current + tick * 61, config=CONFIG)
        top, storage = _fences(_read(owner.path))
        assert top == storage
    assert victim.exists()


# Test 2（策略）：owner 关闭留存维护时不为自愈强跑保留；FTS-only 写者整份丢弃落后快照，不留不同轮的 storage。
def test_disabled_retention_drops_lagging_snapshot_without_running_retention(owner, monkeypatch):
    victim = _wedge(owner, trigger="partial_retry")
    policy = owner.home.owner_home_dir / "retention.json"
    _write(policy, {**_read(policy), "maintenance_enabled": False})
    current = TRIGGER_AT["partial_retry"]
    assert owner_maintenance.owner_retention_maintenance_at(owner.home.owner_home_dir, now=current) is None
    decisions = _spy(monkeypatch, "apply_owner_retention")

    result = owner_maintenance.run_owner_retention_if_due(owner.home, now=current, config=CONFIG)

    assert result.ran and result.status == "index_maintenance" and decisions == []
    doc = _read(owner.path)
    assert doc["maintenance_epoch"] == WEDGED_TOP + 1 and "storage_maintenance" not in doc
    assert victim.exists()


# Test 3：读后写前 canonical 文件被另一写者推进时，FTS 投影写者、自愈完整维护与配额续片都仍拒绝且不覆盖对方结果。
@pytest.mark.parametrize("writer", ["fts_projection", "self_heal", "quota_continuation"])
def test_concurrent_writer_still_raises_fence_conflict(owner, monkeypatch, writer):
    if writer == "self_heal":
        victim = _wedge(owner, trigger="partial_retry")
    previous = _read(owner.path)
    top = previous["maintenance_epoch"]
    foreign = {**previous, "maintenance_epoch": top + 5,
               "storage_maintenance": {**previous["storage_maintenance"], "maintenance_epoch": top + 5}}

    def foreign_write():
        _write(owner.path, foreign)
        return owner.path.read_bytes()

    with pytest.raises(ValueError, match="MAINTENANCE_FENCE_CONFLICT"):
        if writer == "fts_projection":
            expected = foreign_write()
            with owner_maintenance.locked_json_path(owner.path):
                owner_maintenance._write_local_fts_projection(
                    owner.path, previous, {**previous["local_store_fts_upgrade"], "next_at": START + 120})
        elif writer == "quota_continuation":
            expected = foreign_write()
            with owner_maintenance.locked_json_path(owner.path):
                owner_maintenance._run_quota_continuation_slice(
                    owner.path, owner.home, previous, START + 2, quota_max_ms=25, quota_max_entries=4,
                    include_global_indexes=False)
        else:
            original = owner_maintenance.apply_owner_retention
            observed = {}

            def racing_retention(*args, **kwargs):
                observed["bytes"] = foreign_write()
                return original(*args, **kwargs)

            monkeypatch.setattr(owner_maintenance, "apply_owner_retention", racing_retention)
            try:
                owner_maintenance.run_owner_retention_if_due(
                    owner.home, now=TRIGGER_AT["partial_retry"], config=CONFIG)
            finally:
                expected = observed.get("bytes")
    assert owner.path.read_bytes() == expected
    if writer == "self_heal":
        assert victim.exists()


# Test 4：storage 轮次超前或代际不符不是"落后"，不走自愈；配额续片入口与直接续片照旧 MAINTENANCE_FENCE_CONFLICT。
@pytest.mark.parametrize("shape", ["future_epoch", "generation_mismatch"])
def test_future_or_mismatched_storage_fence_stays_strict(owner, monkeypatch, shape):
    if shape == "future_epoch":
        _wedge(owner, trigger="partial_retry", storage_epoch=WEDGED_TOP + 1)
    else:
        _wedge(owner, trigger="partial_retry", storage_generation=None)
    before = owner.path.read_bytes()
    current = TRIGGER_AT["partial_retry"]
    decisions = _spy(monkeypatch, "apply_owner_retention")

    with pytest.raises(ValueError, match="MAINTENANCE_FENCE_CONFLICT"):
        owner_maintenance.run_owner_retention_if_due(owner.home, now=current, config=CONFIG)
    assert owner.path.read_bytes() == before and decisions == []
    with pytest.raises(ValueError, match="MAINTENANCE_FENCE_CONFLICT"), \
            owner_maintenance.locked_json_path(owner.path):
        owner_maintenance._run_quota_continuation_slice(
            owner.path, owner.home, _read(owner.path), current, quota_max_ms=25, quota_max_entries=4,
            include_global_indexes=False)
    assert owner.path.read_bytes() == before


# 现场入口：同一 Gateway 维护拍里 base owner（TUI）与发现到的飞书 owner 都已落后，一拍内两侧自愈、零 gateway-loop-error。
def test_gateway_tick_heals_wedged_tui_and_feishu_owners_without_loop_errors(tmp_path, monkeypatch, capsys):
    import time

    seen = _bind_probe_lane(monkeypatch)
    base = ensure_my_agent_home(tmp_path / "home")
    owners = [_make_owner(base, channel) for channel in ("tui", "feishu")]
    victims = [_wedge(fixture, trigger="partial_retry") for fixture in owners]
    wall = TRIGGER_AT["partial_retry"]
    clock = SimpleNamespace(**vars(time))
    clock.time = lambda: wall
    clock.monotonic = lambda: 1000 + (wall - START)
    monkeypatch.setattr(gateway_loops, "time", clock)
    controller = gateway_loops._GatewayOwnerMaintenanceController(
        SimpleNamespace(agent=SimpleNamespace(config=CONFIG, home_paths=base)))
    wall += gateway_loops.STARTUP_GRACE_WINDOW_SECONDS + 1
    seen.clear()
    capsys.readouterr()

    # 循环与退避层不在本例范围；直接跑控制器的一拍（与 _run_loop_with_backoff 每次调用的是同一 tick）。
    summary = controller.tick()

    captured = capsys.readouterr()
    assert "[gateway-loop-error]" not in captured.err + captured.out
    assert summary["ran"] >= 2 and summary["failed"] == 0
    for fixture, victim in zip(owners, victims, strict=True):
        doc = _read(fixture.path)
        assert _fences(doc) == (WEDGED_TOP + 1, WEDGED_TOP + 1), fixture.channel
        assert victim.exists(), fixture.channel
    assert seen and all("delete_next" not in cursor for cursor in seen)
