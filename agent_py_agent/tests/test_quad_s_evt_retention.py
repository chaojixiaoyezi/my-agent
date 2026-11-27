"""S-EVT 回归测试：Q-15（非协调者冻结复核）、Q-16（整段最大时间戳证明）、Q-17（隔离段 inode 核验）、
Q-22（无库事件目录扫描游标持久化）、Q-23（不可读与隔离失败回执准确计数及重验位置）。"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.local_storage import LocalStore, event_segment_proofs, maintenance
from agent_py_agent.agent.local_storage.event_segment_proofs import (
    EVENT_SEGMENT_QUARANTINE_DIRNAME,
    EVENT_SEGMENT_TAIL_WINDOW_BYTES,
    expire_legacy_event_segments_without_db,
    expire_quarantined_segments,
)
from agent_py_agent.agent.local_storage.events import (
    event_segment_manifest_path,
    event_segments_dir,
    rotate_event_jsonl_if_due_unlocked,
    write_event_segment_manifest_unlocked,
)
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)

_NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc).timestamp()
_OLD = datetime(2026, 6, 25, 12, tzinfo=timezone.utc).timestamp()
_RECENT = datetime(2026, 11, 20, 12, tzinfo=timezone.utc).timestamp()
_CUTOFF = _NOW - 90 * 86400.0


# 函数用途: 构造一条合法事件 JSONL 字节行。
def _event_line(event_id: str, created_at: float | str, *, padding: str = "") -> bytes:
    record = {"event_id": event_id, "created_at": created_at}
    if padding:
        record["padding"] = padding
    return json.dumps(record, sort_keys=True).encode("utf-8") + b"\n"


# 函数用途: 以原子替换发布本 owner 的保留策略 JSON。
def _write_policy(home, **overrides) -> None:
    policy = replace(MemoryRetentionPolicy(audit_days=90), **overrides)
    path = Path(home.owner_retention_json)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    os.replace(tmp, path)


# 函数用途: 在指定 owner 下创建旧工作区无库事件封存目录。
def _setup_no_db_workspace(tmp_path: Path, name: str = "owner", scope: str = "legacy-scope"):
    home = ensure_my_agent_home(tmp_path / name)
    _write_policy(home)
    directory = home.owner_home_dir / "workspace" / "runtime" / "workspaces" / scope / "local_store"
    segments = directory / "events-daily"
    segments.mkdir(parents=True, exist_ok=True)
    return home, directory, segments


# 函数用途: 生成超过 8 MiB 的非单调封存段（in-window 事件位于 8 MiB 之后，尾部已过期）。
def _build_over_slice_segment(events_path: Path, *, include_recent_after_slice: bool) -> Path:
    old_line = _event_line("old-pad", _OLD, padding="a" * 1000)
    prefix_count = (STORAGE_LANE_SLICE_BYTES // len(old_line)) + 16
    parts = [old_line * prefix_count]
    if include_recent_after_slice:
        parts.append(_event_line("recent-mid", _RECENT, padding="r" * 200))
    parts.append(_event_line("old-tail", _OLD, padding="z" * 200))
    payload = b"".join(parts)
    assert len(payload) > STORAGE_LANE_SLICE_BYTES
    events_path.parent.mkdir(parents=True, exist_ok=True)
    events_path.write_bytes(payload)
    with locked_json_path(events_path):
        sealed = rotate_event_jsonl_if_due_unlocked(events_path)
    assert sealed is not None
    return sealed


# ============================================================================
# Q-15: 非协调者路径提交前 legal_hold 策略复核
# ============================================================================


def test_q15_classic_no_db_rechecks_legal_hold_after_discovery_and_resumes(tmp_path, monkeypatch):
    """Q-15：普通非协调者路径在发现工作区后、物理删除前遇到 legal_hold 发布，必须停止删除并返回可续游标。"""
    home, _directory, segments = _setup_no_db_workspace(tmp_path)
    expired = segments / "2026-06-25.jsonl"
    expired.write_bytes(_event_line("old-1", _OLD))

    real_discover = owner_maintenance._local_store_database_paths
    discovered = threading.Event()
    hold_published = threading.Event()

    def publish_hold_worker():
        assert discovered.wait(5), "维护未到达发现后交错点"
        _write_policy(home, legal_hold=True)
        hold_published.set()

    def discover_with_hold_race(root, *, include_event_files=False, include_segment_only_dirs=False):
        result = real_discover(
            root,
            include_event_files=include_event_files,
            include_segment_only_dirs=include_segment_only_dirs,
        )
        discovered.set()
        assert hold_published.wait(5), "后台线程未完成 legal_hold 发布"
        return result

    monkeypatch.setattr(owner_maintenance, "_local_store_database_paths", discover_with_hold_race)
    worker = threading.Thread(target=publish_hold_worker)
    worker.start()
    try:
        receipt = owner_maintenance._maintain_local_store_events(home, now=_NOW)
    finally:
        worker.join(5)

    assert receipt["executed"] is False
    assert receipt["reason"] == "legal_hold"
    assert receipt.get("partial") is True
    assert isinstance(receipt.get("cursor"), dict) and receipt["cursor"].get("pending")
    assert expired.is_file(), "legal_hold 生效后不得删除事件段"

    # 解除 legal_hold 后沿返回的游标继续，原段正常删除。
    monkeypatch.setattr(owner_maintenance, "_local_store_database_paths", real_discover)
    _write_policy(home, legal_hold=False)
    resumed = owner_maintenance._maintain_local_store_events(home, now=_NOW, cursor=receipt["cursor"])
    assert resumed["executed"] is True
    assert resumed["removed_segments"] == 1
    assert not expired.exists()


    # 1. 在无库路径上测试“第 1 段删除后、第 2 段 unlink 前发布 legal_hold”，后续删除立即中止。
    seg1 = segments / "2026-06-24.jsonl"
    seg2 = segments / "2026-06-25.jsonl"
    seg1.write_bytes(_event_line("old-a", _OLD))
    seg2.write_bytes(_event_line("old-b", _OLD))
    real_unlink = event_segment_proofs.unlink_file_beneath

    def unlink_then_hold(root, parts):
        res = real_unlink(root, parts)
        if parts == (seg1.name,):
            _write_policy(home, legal_hold=True)
        return res

    monkeypatch.setattr(event_segment_proofs, "unlink_file_beneath", unlink_then_hold)
    mid_receipt = owner_maintenance._maintain_local_store_events(home, now=_NOW)
    assert mid_receipt["executed"] is False
    assert mid_receipt["reason"] == "legal_hold"
    assert mid_receipt.get("partial") is True
    assert not seg1.exists()
    assert seg2.is_file(), "第 1 段删完后发布 legal_hold，第 2 段绝不能再被删除"

    # 解除 legal_hold 后沿游标续作，仅补删 seg2。
    monkeypatch.setattr(event_segment_proofs, "unlink_file_beneath", real_unlink)
    _write_policy(home, legal_hold=False)
    resumed2 = owner_maintenance._maintain_local_store_events(home, now=_NOW, cursor=mid_receipt["cursor"])
    assert resumed2["executed"] is True
    assert resumed2["removed_segments"] == 1
    assert not seg2.exists()


def test_q15_classic_db_and_lane_recheck_legal_hold_before_destructive_commit(tmp_path, monkeypatch):
    """Q-15：普通有库路径（日维护及 storage lane）在发现后、SQL/段删除前发布 legal_hold，零行零段被删。"""
    home = ensure_my_agent_home(tmp_path / "owner-db")
    _write_policy(home)
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    with store._connection() as conn:
        conn.executemany(
            "INSERT INTO events(event_id, event_type, created_at) VALUES(?, 'q15', ?)",
            [("aged-1", _OLD), ("aged-2", _OLD), ("fresh-1", _RECENT)],
        )
        conn.commit()
    seg_dir = event_segments_dir(store.events_path)
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg = seg_dir / "2026-06-25.jsonl"
    seg.write_bytes(_event_line("seg-old", _OLD))
    write_event_segment_manifest_unlocked(seg, store._events_db_identity)

    # 1. 非协调者日维护路径：在 _local_store_database_paths 返回后立刻发布 legal_hold。
    real_discover = owner_maintenance._local_store_database_paths

    def discover_then_hold(root, *, include_event_files=False, include_segment_only_dirs=False):
        res = real_discover(
            root,
            include_event_files=include_event_files,
            include_segment_only_dirs=include_segment_only_dirs,
        )
        _write_policy(home, legal_hold=True)
        return res

    monkeypatch.setattr(owner_maintenance, "_local_store_database_paths", discover_then_hold)
    receipt = owner_maintenance._maintain_local_store_events(home, now=_NOW)
    assert receipt["executed"] is False
    assert receipt["reason"] == "legal_hold"
    assert seg.is_file()
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3

    # 2. 非协调者 storage lane 路径：在 _local_events_precheck 后发布 legal_hold。
    monkeypatch.setattr(owner_maintenance, "_local_store_database_paths", real_discover)
    _write_policy(home, legal_hold=False)
    real_precheck = maintenance._local_events_precheck

    def precheck_then_hold(db_path, age_before=None):
        snap = real_precheck(db_path, age_before)
        _write_policy(home, legal_hold=True)
        return snap

    monkeypatch.setattr(maintenance, "_local_events_precheck", precheck_then_hold)
    req = StorageLaneRequest(
        kind="local_events",
        home=home,
        now=_NOW,
        cursor={},
        budget=StorageLaneBudget(None, None, None),
        legal_hold=False,
        coordinator=False,
        pressure=None,
        commit=None,
    )
    lane_receipt = validate_lane_receipt(maintenance.maintain_local_events_lane(req))
    assert lane_receipt["deferred_reason"] == "legal_hold"
    assert seg.is_file()
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3


def test_q15_policy_tightening_mid_round_vetoes_with_retention_refused(tmp_path, monkeypatch):
    """Q-15：发现后策略收紧（audit_days 延长或关闭 maintenance_enabled），提交前复读必须拒删。"""
    home, _directory, segments = _setup_no_db_workspace(tmp_path)
    seg = segments / "2026-06-25.jsonl"
    seg.write_bytes(_event_line("old-1", _OLD))

    real_discover = owner_maintenance._local_store_database_paths

    def discover_then_tighten(root, *, include_event_files=False, include_segment_only_dirs=False):
        res = real_discover(
            root,
            include_event_files=include_event_files,
            include_segment_only_dirs=include_segment_only_dirs,
        )
        _write_policy(home, audit_days=365)
        return res

    monkeypatch.setattr(owner_maintenance, "_local_store_database_paths", discover_then_tighten)
    receipt = owner_maintenance._maintain_local_store_events(home, now=_NOW)
    assert receipt["executed"] is False
    assert receipt["reason"] == "retention_refused"
    assert receipt.get("partial") is True
    assert seg.is_file()


def test_q15_coordinator_path_preserves_existing_commit_behavior(tmp_path):
    """Q-15：协调者路径继续沿既有 commit_transition 提交校验，不被普通路径写门改动。"""
    home, _directory, segments = _setup_no_db_workspace(tmp_path)
    seg = segments / "2026-06-25.jsonl"
    seg.write_bytes(_event_line("old-1", _OLD))
    commits = []

    def coordinator_commit(operation):
        commits.append(operation)
        return operation()

    receipt = owner_maintenance._maintain_local_store_events(
        home, now=_NOW, commit_transition=coordinator_commit,
    )
    assert receipt["executed"] is True
    assert receipt["removed_segments"] == 1
    assert len(commits) >= 1
    assert not seg.exists()


# ============================================================================
# Q-16: 段尾在窗口内即保留；段尾已过期须在维护车道续扫整段证明（封段写路径不扫整段）
# ============================================================================


# 函数用途: 写三个名字已过期的封存段：尾在窗口内的大段、中间有窗口内事件而尾已过期的段、全过期段；另返回后两段字节和。
def _q16_segments(seg_dir: Path):
    seg_dir.mkdir(parents=True, exist_ok=True)
    tail_recent = seg_dir / "2026-06-20.jsonl"
    tail_recent.write_bytes(_event_line("old-pad", _OLD, padding="o" * 1000) * 100 + _event_line("recent-tail", _RECENT))
    middle_recent = seg_dir / "2026-06-21.jsonl"
    middle_recent.write_bytes(_event_line("m-1", _OLD) + _event_line("m-recent", _RECENT) + _event_line("m-tail", _OLD))
    all_old = seg_dir / "2026-06-22.jsonl"
    all_old.write_bytes(_event_line("a-1", _OLD - 10) + _event_line("a-2", _OLD))
    assert tail_recent.stat().st_size > EVENT_SEGMENT_TAIL_WINDOW_BYTES
    return tail_recent, middle_recent, all_old, middle_recent.stat().st_size + all_old.stat().st_size


@pytest.mark.parametrize("backed_by_db", [False, True])
def test_q16_tail_in_window_keeps_on_the_tail_read_and_an_old_tail_needs_the_whole_segment(tmp_path, backed_by_db):
    """Q-16：段尾在窗口内只读尾窗即保留；尾已过期时续扫整段，中间有窗口内事件就保留，全部过期才删。"""
    if backed_by_db:
        store = LocalStore(tmp_path / "local.db", enable_fts=False)
        tail_recent, middle_recent, all_old, small_bytes = _q16_segments(event_segments_dir(store.events_path))
        res = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES, age_before=_CUTOFF)
    else:
        _home, _directory, seg_dir = _setup_no_db_workspace(tmp_path)
        tail_recent, middle_recent, all_old, small_bytes = _q16_segments(seg_dir)
        res = expire_legacy_event_segments_without_db(seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES)
    assert (res["complete"], res["removed_segments"]) == (True, 1)
    assert tail_recent.is_file() and middle_recent.is_file() and not all_old.exists()
    # 尾在窗口内的大段只读一个尾窗；不大于尾窗的两个小段直接整段扫描，各只读一遍。
    assert res["scanned_bytes"] == EVENT_SEGMENT_TAIL_WINDOW_BYTES + small_bytes


@pytest.mark.parametrize("backed_by_db", [False, True])
def test_q16_whole_segment_proof_advances_on_a_budget_no_larger_than_the_tail_window(tmp_path, backed_by_db):
    """Q-16：预算只够读尾窗时，首拍读尾窗不删；之后从游标续扫、不再重读尾窗，有限拍内证毕删除。"""
    budget = EVENT_SEGMENT_TAIL_WINDOW_BYTES
    if backed_by_db:
        store = LocalStore(tmp_path / "local.db", enable_fts=False)
        seg_dir = event_segments_dir(store.events_path)

        # 函数用途: 有库路径推进一拍，游标存在库内。
        def step(_cursor):
            return maintenance._expire_event_segments(store, budget, age_before=_CUTOFF)
    else:
        _home, _directory, seg_dir = _setup_no_db_workspace(tmp_path)

        # 函数用途: 无库路径推进一拍，游标由调用方带回。
        def step(cursor):
            return expire_legacy_event_segments_without_db(seg_dir, age_before=_CUTOFF, max_bytes=budget, cursor=cursor)
    seg_dir.mkdir(parents=True, exist_ok=True)
    segment = seg_dir / "2026-06-20.jsonl"
    segment.write_bytes(_event_line("old-pad", _OLD, padding="o" * 1000) * 300)
    rounds, cursor = [], None
    while segment.exists() and len(rounds) < 12:
        res = step(cursor)
        rounds.append((res["removed_segments"], res["scanned_bytes"]))
        cursor = res["cursor"]
    assert rounds[0] == (0, budget)
    assert not segment.exists() and rounds[-1][0] == 1, rounds


def test_q16_over_8mib_legacy_nonmonotonic_segment_defers_and_retains_without_tail_shortcut(tmp_path):
    """Q-16：>8 MiB 无 manifest 旧段，未过期事件位于 8 MiB 之后、尾部已过期；第 1 轮预算耗尽延期，第 2 轮续扫发现并保留。"""
    _home, directory, seg_dir = _setup_no_db_workspace(tmp_path)
    sealed = _build_over_slice_segment(directory / "events.jsonl", include_recent_after_slice=True)
    assert sealed.parent == seg_dir
    assert not event_segment_manifest_path(sealed).exists()
    assert sealed.stat().st_size > STORAGE_LANE_SLICE_BYTES

    # 第 1 轮：8 MiB 预算读不完整段，绝不能按尾行删段，必须保存段内游标延期。
    round1 = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES,
    )
    assert round1["ok"] is True
    assert round1["complete"] is False
    assert round1["removed_segments"] == 0
    assert round1["scanned_bytes"] == STORAGE_LANE_SLICE_BYTES
    assert sealed.is_file(), "预算不足时绝不允许回退到尾行删除"
    cursor1 = round1.get("cursor")
    assert isinstance(cursor1, dict) and cursor1.get("segment_scan", {}).get("offset", 0) > 0

    # 第 2 轮：从游标续扫剩余尾部，扫描量远小于 8 MiB，发现未过期行后保留整段并完成。
    round2 = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES, cursor=cursor1,
    )
    assert round2["ok"] is True
    assert round2["complete"] is True
    assert round2["removed_segments"] == 0
    assert 0 < round2["scanned_bytes"] < 1024 * 1024
    assert sealed.is_file(), "段内存在未过期事件，整段必须保留"


def test_q16_over_8mib_legacy_all_expired_segment_resumes_and_deletes_after_identity_check(tmp_path):
    """Q-16：>8 MiB 全过期旧段跨两轮续扫证毕，核对 dev/ino/size/mtime 一致后才删除；中途换文件则重扫不误删。"""
    _home, directory, seg_dir = _setup_no_db_workspace(tmp_path)
    sealed = _build_over_slice_segment(directory / "events.jsonl", include_recent_after_slice=False)

    r1 = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES,
    )
    assert r1["complete"] is False and r1["removed_segments"] == 0 and sealed.is_file()

    r2 = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES, cursor=r1["cursor"],
    )
    assert r2["complete"] is True and r2["removed_segments"] == 1 and not sealed.exists()

    # 有库路径同样遵守：>8 MiB 非单调无 manifest 旧段不会按尾行删除。
    store = LocalStore(tmp_path / "db_case" / "local.db", enable_fts=False)
    sealed_db = _build_over_slice_segment(store.events_path, include_recent_after_slice=True)
    step1 = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES, age_before=_CUTOFF)
    assert step1["complete"] is False and step1["removed_segments"] == 0 and sealed_db.is_file()
    # 尾窗与整段续扫共用同一份预算，不超读。
    assert step1["scanned_bytes"] == STORAGE_LANE_SLICE_BYTES
    step2 = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES, age_before=_CUTOFF)
    assert step2["complete"] is True and step2["removed_segments"] == 0 and sealed_db.is_file()

    # 跨轮续扫期间若文件被替换为含新事件的同名段，旧段游标必须失效重扫且保留新段。
    _home2, directory2, seg_dir2 = _setup_no_db_workspace(tmp_path, name="owner-swap")
    sealed2 = _build_over_slice_segment(directory2 / "events.jsonl", include_recent_after_slice=False)
    p1 = expire_legacy_event_segments_without_db(
        seg_dir2, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES,
    )
    assert p1["complete"] is False and p1["removed_segments"] == 0
    replacement = seg_dir2 / ".swap.tmp"
    replacement.write_bytes(_event_line("fresh-replacement", _RECENT) + _event_line("old-tail", _OLD))
    os.replace(replacement, sealed2)
    p2 = expire_legacy_event_segments_without_db(
        seg_dir2, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES, cursor=p1["cursor"],
    )
    assert p2["removed_segments"] == 0
    assert sealed2.is_file()


# ============================================================================
# Q-17: expire_quarantined_segments 写门内 (st_dev, st_ino) 核验
# ============================================================================


def test_q17_quarantine_expiry_preserves_same_owner_atomic_restore_in_0700_dir(tmp_path):
    """Q-17：0700 私有隔离目录中，列目录后、unlink 前同 owner 原子恢复同名新文件，写门核对 (dev, ino) 不一致并保留新文件。"""
    seg_dir = tmp_path / "events-daily"
    quarantine = seg_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
    quarantine.mkdir(parents=True, mode=0o700)
    os.chmod(seg_dir, 0o700)
    os.chmod(quarantine, 0o700)

    target = quarantine / "2026-06-20.jsonl"
    target.write_bytes(_event_line("old-corrupt", _OLD))
    manifest = event_segment_manifest_path(target)
    manifest.write_text('{"old": true}', encoding="utf-8")
    qrecord = quarantine / "2026-06-20.quarantine.json"
    qrecord.write_text('{"segment": "2026-06-20.jsonl"}', encoding="utf-8")

    restored_bytes = _event_line("restored-fresh", _RECENT)
    restored_manifest = '{"restored": true}'
    gate_entered = threading.Event()
    restore_done = threading.Event()
    restored_once = False

    def restore_worker():
        if not gate_entered.wait(5):
            return
        if not restored_once:
            return
        tmp_file = quarantine / ".restore-tmp"
        tmp_file.write_bytes(restored_bytes)
        os.replace(tmp_file, target)
        tmp_manifest = quarantine / ".restore-manifest-tmp"
        tmp_manifest.write_text(restored_manifest, encoding="utf-8")
        os.replace(tmp_manifest, manifest)
        restore_done.set()

    def write_gate(operation):
        nonlocal restored_once
        if not restored_once:
            restored_once = True
            gate_entered.set()
            assert restore_done.wait(5), "后台恢复线程未完成"
        return operation()

    worker = threading.Thread(target=restore_worker)
    worker.start()
    try:
        details: dict = {}
        removed, removed_bytes = expire_quarantined_segments(seg_dir, _CUTOFF, write_gate, details=details)
    finally:
        gate_entered.set()
        worker.join(5)

    assert removed == 0 and removed_bytes == 0
    assert details.get("status") == "changed"
    assert details.get("deferred") is True
    assert target.name in details.get("changed", [])
    assert target.read_bytes() == restored_bytes, "同 owner 新恢复的隔离段正文必须完整保留"
    assert manifest.read_text(encoding="utf-8") == restored_manifest, "同代新伴随 manifest 不得被误删"
    assert qrecord.is_file(), "目标身份变更后不应删除旧意图里的任何伴随文件"


def test_q17_no_db_receipt_reports_deferred_on_quarantine_identity_change(tmp_path):
    """Q-17：无库清理调用 expire_quarantined_segments 遭遇恢复替换时，回执计数与磁盘一致并标记未完成。"""
    seg_dir = tmp_path / "events-daily"
    quarantine = seg_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
    quarantine.mkdir(parents=True, mode=0o700)
    target = quarantine / "2026-06-20.jsonl"
    target.write_bytes(_event_line("old-q", _OLD))
    restored = _event_line("new-restored", _RECENT)
    swapped = False

    def swap_in_gate(operation):
        nonlocal swapped
        if not swapped:
            swapped = True
            tmp = quarantine / ".atomic-new"
            tmp.write_bytes(restored)
            os.replace(tmp, target)
        return operation()

    result = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES, write=swap_in_gate,
    )
    assert result["removed_segments"] == 0
    assert result["complete"] is False
    assert target.read_bytes() == restored


def test_q17_quarantine_companion_inode_change_defers_without_deleting_new_companion(tmp_path):
    """Q-17：仅伴随文件（.quarantine.json）被替换时，同样中止删除并保留新伴随文件与目标段。"""
    seg_dir = tmp_path / "events-daily"
    quarantine = seg_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
    quarantine.mkdir(parents=True, mode=0o700)
    target = quarantine / "2026-06-20.jsonl"
    target.write_bytes(_event_line("old-q", _OLD))
    qrecord = quarantine / "2026-06-20.quarantine.json"
    qrecord.write_text('{"old": 1}', encoding="utf-8")
    updated_record = '{"restored": 2}'
    swapped = False

    def swap_companion(operation):
        nonlocal swapped
        if not swapped:
            swapped = True
            tmp = quarantine / ".rec-new"
            tmp.write_text(updated_record, encoding="utf-8")
            os.replace(tmp, qrecord)
        return operation()

    details: dict = {}
    removed, removed_bytes = expire_quarantined_segments(seg_dir, _CUTOFF, swap_companion, details=details)
    assert removed == 0 and removed_bytes == 0
    assert details.get("status") == "changed" and details.get("deferred") is True
    assert target.is_file()
    assert qrecord.read_text(encoding="utf-8") == updated_record


# ============================================================================
# Q-22: 无库事件目录有界扫描游标持久化与公平轮转
# ============================================================================


def test_q22_128_prefix_segments_rotate_with_persisted_cursor_and_reach_tail_within_8mib(tmp_path):
    """Q-22：128 个名字过期但尾在保留窗内的前缀段 + 1 个应删尾段，经维护状态持久游标按 8 MiB 预算轮转，最终删掉尾段。"""
    home, _directory, seg_dir = _setup_no_db_workspace(tmp_path, name="q22-owner")
    # 构造 128 个前缀段，每段约 212 KiB（总计 ~27 MiB > 3 * 8 MiB），前部过期、尾部未过期。
    old_pad = _event_line("pad-old", _OLD, padding="p" * 4000)
    recent_tail = _event_line("tail-recent", _RECENT, padding="t" * 100)
    prefix_payload = old_pad * 52 + recent_tail
    assert len(prefix_payload) > 200 * 1024

    prefix_paths = []
    for idx in range(128):
        suffix = f".{idx}" if idx else ""
        p = seg_dir / f"2026-06-01{suffix}.jsonl"
        p.write_bytes(prefix_payload)
        prefix_paths.append(p)
    assert sum(p.stat().st_size for p in prefix_paths) > 3 * STORAGE_LANE_SLICE_BYTES

    # 第 129 个段排在所有 128 个前缀段之后，整段过期，应该被最终访问并删除。
    tail_expired = seg_dir / "2026-06-02.jsonl"
    tail_expired.write_bytes(_event_line("tail-expired", _OLD))

    # 1. 验证经 run_owner_retention_if_due 持久化到 maintenance.json 的多轮推进。
    rounds = 0
    state_path = home.owner_data_dir / "maintenance.json"
    for tick in range(32):
        res = owner_maintenance.run_owner_retention_if_due(
            home, now=_NOW + tick, include_global_indexes=False,
        )
        assert res.ran
        rounds += 1
        marker = json.loads(state_path.read_text(encoding="utf-8"))
        evt = marker["local_store_events_maintenance"]
        assert evt.get("scanned_bytes", 0) <= STORAGE_LANE_SLICE_BYTES
        if tick == 0:
            # 第 1 轮：前缀段的尾都在窗口内，各只读一个尾窗，128 个尾窗正好用完 8 MiB；尾段留给下轮，游标必须持久化。
            assert evt.get("partial") is True
            assert evt.get("scanned_bytes") == 128 * EVENT_SEGMENT_TAIL_WINDOW_BYTES
            assert tail_expired.is_file()
            assert evt["cursor"].get("segment_cursors")
        if not tail_expired.exists():
            break
    else:
        pytest.fail("128 个前缀段下，持久游标未在有界轮次内到达并删除尾部合格段")

    assert rounds == 2, f"第 2 轮应按持久游标直达尾段，实际跑了 {rounds} 轮"
    assert not tail_expired.exists()
    assert all(p.is_file() for p in prefix_paths), "128 个含未过期尾的前缀段必须全部保留"


# ============================================================================
# Q-23: 不可读段与隔离失败段的回执准确性及重验位置
# ============================================================================


def test_q23_unreadable_and_quarantine_failed_receipts_and_healthy_recovery(tmp_path, monkeypatch):
    """Q-23：不可读段与隔离失败段均置 complete=False、分开计数并保留重验位置；恢复后下轮补做无重复删除。"""
    seg_dir = tmp_path / "events-daily"
    seg_dir.mkdir(parents=True)

    unreadable = seg_dir / "2026-06-20.jsonl"
    unreadable.write_bytes(_event_line("u-1", _OLD))
    healthy = seg_dir / "2026-06-21.jsonl"
    healthy.write_bytes(_event_line("h-1", _OLD))
    corrupt_fail = seg_dir / "2026-06-22.jsonl"
    corrupt_fail.write_bytes(b"{broken-fail\n")
    corrupt_ok = seg_dir / "2026-06-23.jsonl"
    corrupt_ok.write_bytes(b"{broken-ok\n")

    real_open = event_segment_proofs.open_segment
    real_quarantine = event_segment_proofs.quarantine_segment
    deny_read = True
    deny_quarantine = True

    def gated_open(path):
        if deny_read and path == unreadable:
            raise PermissionError("simulated unreadable segment")
        return real_open(path)

    def gated_quarantine(segment, reason, write):
        if deny_quarantine and segment == corrupt_fail:
            raise PermissionError("simulated quarantine rename permission error")
        return real_quarantine(segment, reason, write)

    monkeypatch.setattr(event_segment_proofs, "open_segment", gated_open)
    monkeypatch.setattr(event_segment_proofs, "quarantine_segment", gated_quarantine)

    r1 = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES,
    )
    # 与有库分支对齐：孤立的读/隔离失败 ok=True，但 complete=False 且与成功隔离严格分开计数。
    assert r1["ok"] is True
    assert r1["complete"] is False
    assert r1["removed_segments"] == 1 and not healthy.exists()
    assert r1["quarantined_segments"] == 1 and not corrupt_ok.exists()
    assert r1["failed_segments"] == 2
    codes = {(err["code"], err["path"]) for err in r1["errors"]}
    assert ("event_segment_unreadable", unreadable.name) in codes
    assert ("event_segment_quarantine_failed", corrupt_fail.name) in codes
    assert ("event_segment_quarantined", corrupt_ok.name) in codes
    retry_list = r1["cursor"].get("retry_segments", [])
    assert unreadable.name in retry_list and corrupt_fail.name in retry_list
    assert unreadable.is_file() and corrupt_fail.is_file()

    # 恢复权限后进入下一健康轮次：补删 unreadable、补隔离 corrupt_fail，且不重复删除 healthy。
    deny_read = False
    deny_quarantine = False
    r2 = expire_legacy_event_segments_without_db(
        seg_dir, age_before=_CUTOFF, max_bytes=STORAGE_LANE_SLICE_BYTES, cursor=r1["cursor"],
    )
    assert r2["ok"] is True
    assert r2["complete"] is True
    assert r2["failed_segments"] == 0
    assert r2["quarantined_segments"] == 1
    # r2 先按龄清理上一轮隔离的 corrupt_ok（1 个）+ 本轮补删 unreadable（1 个）= 2。
    assert r2["removed_segments"] == 2
    assert not unreadable.exists()
    assert not corrupt_fail.exists()
    assert (seg_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME / corrupt_fail.name).is_file()


def test_q23_db_backed_branch_matches_ok_and_complete_convention(tmp_path, monkeypatch):
    """Q-23：有库分支与无库分支在不可读/隔离失败时保持同一 ok=True、complete=False 与分开计数口径。"""
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    seg_dir = event_segments_dir(store.events_path)
    seg_dir.mkdir(parents=True, exist_ok=True)
    unreadable = seg_dir / "2026-06-20.jsonl"
    unreadable.write_bytes(_event_line("db-u", _OLD))
    corrupt_fail = seg_dir / "2026-06-21.jsonl"
    corrupt_fail.write_bytes(b"{broken-db\n")

    real_open = event_segment_proofs.open_segment
    real_quarantine = maintenance.quarantine_segment

    def fail_open(path):
        if path == unreadable:
            raise PermissionError("simulated db segment unreadable")
        return real_open(path)

    deny_quarantine = True

    def fail_quarantine(segment, reason, write):
        if deny_quarantine and segment == corrupt_fail:
            raise PermissionError("simulated db quarantine failed")
        return real_quarantine(segment, reason, write)

    monkeypatch.setattr(event_segment_proofs, "open_segment", fail_open)
    monkeypatch.setattr(maintenance, "quarantine_segment", fail_quarantine)

    step = store.prune_events_step(before=_NOW, max_bytes=STORAGE_LANE_SLICE_BYTES, age_before=_CUTOFF)
    assert step["ok"] is True
    assert step["partial"] is True
    assert step["quarantined_segments"] == 0
    assert step["failed_segments"] == 2
    codes = {(err["code"], err["path"]) for err in step["errors"]}
    assert ("event_segment_unreadable", unreadable.name) in codes
    assert ("event_segment_quarantine_failed", corrupt_fail.name) in codes
    assert unreadable.name in step["cursor"].get("retry_segments", [])
    assert corrupt_fail.name in step["cursor"].get("retry_segments", [])

    # 隔离恢复后只剩读不出的段：它自己也必须让本拍未完成并留重验位置。
    deny_quarantine = False
    step = store.prune_events_step(before=_NOW, max_bytes=STORAGE_LANE_SLICE_BYTES, age_before=_CUTOFF)
    assert (step["ok"], step["partial"], step["quarantined_segments"], step["failed_segments"]) == (True, True, 1, 1)
    assert step["cursor"].get("retry_segments") == [unreadable.name]


def test_q16_db_unlink_rechecks_the_proven_file_identity_inside_the_write_gate(tmp_path):
    """Q-16：整段证毕之后、写门内删除之前段被换成含新事件的同名文件时，拒绝删除并保留新文件。"""
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    seg_dir = event_segments_dir(store.events_path)
    seg_dir.mkdir(parents=True, exist_ok=True)
    segment = seg_dir / "2026-06-20.jsonl"
    segment.write_bytes(_event_line("old-a", _OLD) + _event_line("old-b", _OLD))
    fresh = _event_line("fresh", _RECENT)

    # 函数用途: 写门内先把段换成含新事件的同名文件，再执行删除。
    def swapping_gate(operation):
        replacement = seg_dir / ".swap.tmp"
        replacement.write_bytes(fresh)
        os.replace(replacement, segment)
        return operation()

    with pytest.raises(OSError, match="changed before unlink"):
        maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES, age_before=_CUTOFF, commit_gate=swapping_gate)
    assert segment.read_bytes() == fresh
