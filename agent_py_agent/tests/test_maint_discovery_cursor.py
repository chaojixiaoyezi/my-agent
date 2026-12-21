"""ag19: owner 维护分页游标发现计数、顺序结果一致性与中途目录增删回归测试。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage import maintenance as local_maintenance
from agent_py_agent.agent.memory_store import retention_scan, retention_scan_budget
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

_NOW_DT = datetime(2027, 3, 25, 12, 0, tzinfo=timezone.utc)
_NOW_TS = _NOW_DT.timestamp()
_OLD_TS = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc).timestamp()
_RECENT_TS = datetime(2027, 3, 20, 12, 0, tzinfo=timezone.utc).timestamp()


def _write_retention_policy(home, *, audit_days: int = 90) -> None:
    policy = replace(MemoryRetentionPolicy(audit_days=audit_days))
    path = Path(home.owner_retention_json)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(policy.to_dict()), encoding="utf-8")


def _event_line(event_id: str, created_at: float) -> bytes:
    return json.dumps({"created_at": created_at, "event_id": event_id}, sort_keys=True).encode("utf-8") + b"\n"


def _seed_store(
    db_path: Path,
    tag: str,
    *,
    expired_derived: int = 1,
    fresh_derived: int = 1,
    old_events: int = 1,
    recent_events: int = 1,
) -> tuple[list[str], list[str]]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = LocalStore(db_path)
    expired_ids: list[str] = []
    fresh_ids: list[str] = []
    with store.connection_batch():
        with store._connection() as conn:
            if old_events:
                conn.executemany(
                    "INSERT INTO events(event_id, event_type, created_at) VALUES(?, ?, ?)",
                    [(f"{tag}-ev-old-{idx}", "maint_test", _OLD_TS) for idx in range(old_events)],
                )
            conn.commit()
        for idx in range(expired_derived):
            rec = store.upsert_record(
                source_type="subagent_run",
                source_id=f"{tag}-expired-{idx}",
                title=f"expired {tag} {idx}",
                content=f"expired derived content {tag} {idx}",
                metadata={"status": "done"},
            )
            expired_ids.append(rec.id)
        for idx in range(fresh_derived):
            rec = store.upsert_record(
                source_type="subagent_run",
                source_id=f"{tag}-fresh-{idx}",
                title=f"fresh {tag} {idx}",
                content=f"fresh derived content {tag} {idx}",
                metadata={"status": "done"},
            )
            fresh_ids.append(rec.id)
        with store._connection() as conn:
            if expired_ids:
                placeholders = ",".join("?" for _ in expired_ids)
                conn.execute(
                    f"UPDATE records SET created_at = ?, updated_at = ? WHERE id IN ({placeholders})",
                    (_OLD_TS, _OLD_TS, *expired_ids),
                )
            if fresh_ids:
                placeholders = ",".join("?" for _ in fresh_ids)
                conn.execute(
                    f"UPDATE records SET created_at = ?, updated_at = ? WHERE id IN ({placeholders})",
                    (_RECENT_TS, _RECENT_TS, *fresh_ids),
                )
            conn.execute(
                "UPDATE events SET created_at = ? WHERE event_type != 'maint_test'",
                (_RECENT_TS,),
            )
            if recent_events:
                conn.executemany(
                    "INSERT INTO events(event_id, event_type, created_at) VALUES(?, ?, ?)",
                    [(f"{tag}-ev-recent-{idx}", "maint_test", _RECENT_TS) for idx in range(recent_events)],
                )
            conn.commit()
    return expired_ids, fresh_ids


def _seed_segment_only_workspace(local_store_dir: Path, tag: str) -> tuple[Path, Path]:
    segments = local_store_dir / "events-daily"
    segments.mkdir(parents=True, exist_ok=True)
    expired = segments / "2026-10-01.jsonl"
    retained = segments / "2027-03-20.jsonl"
    expired.write_bytes(_event_line(f"{tag}-seg-old", _OLD_TS))
    retained.write_bytes(_event_line(f"{tag}-seg-recent", _RECENT_TS))
    return expired, retained


def _seed_event_jsonl_only_workspace(local_store_dir: Path, tag: str) -> Path:
    local_store_dir.mkdir(parents=True, exist_ok=True)
    events_jsonl = local_store_dir / "events.jsonl"
    events_jsonl.write_bytes(
        _event_line(f"{tag}-jsonl-old", _OLD_TS) + _event_line(f"{tag}-jsonl-recent", _RECENT_TS)
    )
    return events_jsonl


class _CountingScandirWrapper:
    def __init__(self, inner, counter: dict[str, int]) -> None:
        self._inner = inner
        self._counter = counter

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._inner)
        self._counter["dir_entries"] += 1
        return entry

    def close(self) -> None:
        self._inner.close()


@contextmanager
def _count_workspace_discovery(monkeypatch, workspaces_dir: Path):
    target_resolved = workspaces_dir.resolve()
    counts = {
        "dir_entries": 0,
        "existence_checks": 0,
        "derived_existence_checks": 0,
        "events_existence_checks": 0,
    }
    real_scandir = os.scandir
    real_exists = local_maintenance.local_store_candidate_exists

    def counting_scandir(path="."):
        inner = real_scandir(path)
        if isinstance(path, (str, bytes, os.PathLike)):
            candidate = Path(os.fsdecode(path))
            if candidate == workspaces_dir or candidate.resolve() == target_resolved:
                return _CountingScandirWrapper(inner, counts)
        return inner

    def counting_exists(home: Path, path: Path, *, include_event_files: bool, include_segment_only_dirs: bool = False) -> bool:
        counts["existence_checks"] += 1
        if not include_event_files and not include_segment_only_dirs:
            counts["derived_existence_checks"] += 1
        elif include_event_files and include_segment_only_dirs:
            counts["events_existence_checks"] += 1
        return real_exists(
            home,
            path,
            include_event_files=include_event_files,
            include_segment_only_dirs=include_segment_only_dirs,
        )

    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", counting_scandir)
        mp.setattr(local_maintenance, "local_store_candidate_exists", counting_exists)
        yield counts


def _baseline_expected_pages(
    owner_root: Path,
    candidate_paths: list[Path],
    *,
    pending_Slice_counts: dict[str, int],
    limit: int = 8,
) -> list[list[str]]:
    """按修前固定契约（Path 排序 + 相对路径 > after 每页 8 个 + pending 续作）计算期望每页顺序。"""
    pages: list[list[str]] = []
    remaining_slices = dict(pending_Slice_counts)
    ordered = sorted(candidate_paths)
    cursor: dict | None = None
    for _ in range(128):
        pos = dict(cursor or {})
        pending = set(pos.get("pending", ()))
        pool = [
            p for p in ordered
            if pos.get("mode") != "pending" or str(p.relative_to(owner_root)) in pending
        ]
        after = pos.get("after", "")
        rem = [p for p in pool if str(p.relative_to(owner_root)) > after]
        if not rem:
            rem = pool
        selected = rem[:limit]
        more = len(rem) > len(selected)
        page_refs: list[str] = []
        for path in selected:
            ref = str(path.relative_to(owner_root))
            page_refs.append(ref)
            left = remaining_slices.get(ref, 1) - 1
            remaining_slices[ref] = left
            if left > 0:
                pending.add(ref)
            else:
                pending.discard(ref)
        pages.append(page_refs)
        if not more:
            pos.update(after="", mode="pending")
        else:
            pos["after"] = str(selected[-1].relative_to(owner_root)) if selected else ""
        pos["pending"] = sorted(pending)
        if not (more or bool(pending)):
            break
        cursor = pos
    return pages


def test_discovery_counts_scale_with_w_plus_cd_on_feishu_scoped_owner(tmp_path, monkeypatch, capsys):
    """W=2000 个 workspace、D=40 个待处理库、每页 8 个：整轮目录条目访问和存在检查约为 W + c*D，而非 ceil(D/8)*W。"""
    W, D = 2000, 40
    base = ensure_my_agent_home(tmp_path / "home")
    feishu_owner = ensure_owner_home(base.root, OwnerIdentity.provider_user("feishu", "ou_maint_2000"))
    home = home_paths_with_owner(base, feishu_owner)
    _write_retention_policy(home)

    workspaces = home.owner_home_dir / "workspace" / "runtime" / "workspaces"
    workspaces.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(local_maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 4)
    monkeypatch.setattr(local_maintenance, "STEADY_STATE_EVENTS_MAX_DELETE", 5)
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_ENTRIES", 16384)
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_MS", 5000)

    active_indices = {idx * (W // D) + 7 for idx in range(D)}
    assert len(active_indices) == D
    segment_only_indices = sorted(active_indices)[-4:]
    backlog_indices = sorted(active_indices)[:3]

    db_stores: dict[int, tuple[Path, list[str], list[str]]] = {}
    segment_targets: list[tuple[Path, Path]] = []
    for idx in range(W):
        ws_dir = workspaces / f"ws-{idx:04d}"
        ws_dir.mkdir()
        if idx not in active_indices:
            continue
        ls_dir = ws_dir / "local_store"
        if idx in segment_only_indices:
            segment_targets.append(_seed_segment_only_workspace(ls_dir, f"ws-{idx:04d}"))
        else:
            old_events = 9 if idx in backlog_indices else 1
            db_path = ls_dir / "local.db"
            expired_ids, fresh_ids = _seed_store(
                db_path,
                f"ws-{idx:04d}",
                expired_derived=1,
                fresh_derived=1,
                old_events=old_events,
                recent_events=2,
            )
            db_stores[idx] = (db_path, expired_ids, fresh_ids)

    # 1) 事件维护整轮（含 36 个真实 DB + 4 个仅封存段目录 = 40 个目标，且 3 个积压库触发 pending 阶段续作）
    with _count_workspace_discovery(monkeypatch, workspaces) as event_counts:
        cursor = None
        event_slices = 0
        for _ in range(64):
            report = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=cursor)
            event_slices += 1
            if not report.get("partial"):
                assert report["executed"] is True
                break
            cursor = report["cursor"]
        else:
            pytest.fail("event maintenance round did not finish within bounded slices")

    assert event_slices >= 6  # 5 页发现（40 / 8）+ 至少 1 页 pending 续作
    for expired_seg, retained_seg in segment_targets:
        assert not expired_seg.exists()
        assert retained_seg.is_file()
    for _idx, (db_path, _exp, _fresh) in db_stores.items():
        with sqlite3.connect(db_path) as conn:
            remaining_events = [
                row[0] for row in conn.execute("SELECT event_id FROM events WHERE event_type = 'maint_test'")
            ]
            assert len(remaining_events) == 2
            assert all("recent" in ev_id for ev_id in remaining_events)

    # 再补齐 4 个真实库使派生记录裁剪同样具备 D=40 个真实数据库
    for idx in segment_only_indices:
        db_path = workspaces / f"ws-{idx:04d}" / "local_store" / "local.db"
        expired_ids, fresh_ids = _seed_store(
            db_path, f"ws-{idx:04d}-db", expired_derived=1, fresh_derived=1, old_events=0, recent_events=0
        )
        db_stores[idx] = (db_path, expired_ids, fresh_ids)
    assert len(db_stores) == D

    # 2) 派生记录裁剪整轮（D=40 个真实 local.db，每页 8 个）
    with _count_workspace_discovery(monkeypatch, workspaces) as derived_counts:
        cursor = None
        for _ in range(64):
            report = owner_maintenance._prune_local_store_derived_records(
                home.owner_home_dir, now=_NOW_DT, cursor=cursor
            )
            if not report.get("partial"):
                assert report["executed"] is True
                break
            cursor = report["cursor"]
        else:
            pytest.fail("derived record pruning round did not finish within bounded slices")

    for _idx, (db_path, expired_ids, fresh_ids) in db_stores.items():
        store = LocalStore(db_path)
        for rec_id in expired_ids:
            assert store.get_record(rec_id) is None
        for rec_id in fresh_ids:
            assert store.get_record(rec_id) is not None

    # 断言约等于 W + c*D（c <= 3），绝非 ceil(D/8)*W (= 5*2000 = 10000+)
    summary_msg = (
        f"events(dir={event_counts['dir_entries']}, exists={event_counts['events_existence_checks']}), "
        f"derived(dir={derived_counts['dir_entries']}, exists={derived_counts['derived_existence_checks']})"
    )
    with capsys.disabled():
        print(f" W={W} D={D} {summary_msg}", flush=True)
    assert W <= event_counts["dir_entries"] <= W + 2 * D, summary_msg
    assert W <= event_counts["events_existence_checks"] <= W + 3 * D, summary_msg
    assert W <= derived_counts["dir_entries"] <= W + 2 * D, summary_msg
    assert W <= derived_counts["derived_existence_checks"] <= W + 3 * D, summary_msg


def test_run_owner_retention_round_reuses_candidates_across_ticks_and_drops_after_round(tmp_path, monkeypatch, capsys):
    """通过真实 run_owner_retention_if_due 跨拍落盘回读 maintenance.json 跑完整轮，计数约 W+c*D 且轮次结束即丢。"""
    W, D = 300, 24
    home = ensure_my_agent_home(tmp_path / "home")
    _write_retention_policy(home)
    workspaces = home.owner_home_dir / "workspace" / "runtime" / "workspaces"
    workspaces.mkdir(parents=True, exist_ok=True)

    active_indices = {idx * (W // D) + 2 for idx in range(D)}
    assert len(active_indices) == D
    stores: list[tuple[Path, list[str], list[str]]] = []
    for idx in range(W):
        ws_dir = workspaces / f"ws-{idx:04d}"
        ws_dir.mkdir()
        if idx in active_indices:
            db_path = ws_dir / "local_store" / "local.db"
            expired_ids, fresh_ids = _seed_store(db_path, f"main-{idx:04d}")
            stores.append((db_path, expired_ids, fresh_ids))

    fast_scan_cfg = SimpleNamespace(
        retention_scan_slice_entries=4096,
        retention_scan_slice_bytes=16 * 1024 * 1024,
        retention_scan_slice_ms=1000,
    )
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_ENTRIES", 4096)
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_MS", 1000)
    monkeypatch.setattr(owner_maintenance, "retirement_due", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        owner_maintenance,
        "run_owner_storage_maintenance_slice",
        lambda *_a, **_kw: {
            "schema_generation": 1,
            "partial": False,
            "continuation_pending": False,
            "pending_kinds": [],
            "errors": [],
            "unbound_kinds": [],
        },
    )
    monkeypatch.setattr(
        owner_maintenance,
        "_deferred_quota_reconciliation",
        lambda *_a, **_kw: {
            "complete": True,
            "scanned_entries": 0,
            "used_bytes": 0,
            "inode_count": 0,
            "cursor": {"complete": True},
        },
    )
    state_path = home.owner_data_dir / "maintenance.json"

    with _count_workspace_discovery(monkeypatch, workspaces) as round1_counts:
        for tick in range(32):
            result = owner_maintenance.run_owner_retention_if_due(
                home,
                now=_NOW_TS + tick * 0.01,
                include_global_indexes=False,
                quota_max_entries=8192,
                quota_max_ms=1000,
                config=fast_scan_cfg,
            )
            assert result.ran is True
            marker = json.loads(state_path.read_text(encoding="utf-8"))
            for section_key in ("derived_records_pruned", "local_store_events_maintenance"):
                section = marker.get(section_key, {})
                if isinstance(section.get("cursor"), dict):
                    assert set(section["cursor"]).issubset({"after", "mode", "pending", "segment_cursors"})
            if not marker.get("maintenance_partial"):
                break
        else:
            pytest.fail("run_owner_retention_if_due did not settle within bounded ticks")

    for db_path, expired_ids, fresh_ids in stores:
        store = LocalStore(db_path)
        for rec_id in expired_ids:
            assert store.get_record(rec_id) is None
        for rec_id in fresh_ids:
            assert store.get_record(rec_id) is not None

    with capsys.disabled():
        print(f" W={W} D={D} owner_round={round1_counts}", flush=True)
    assert W <= round1_counts["dir_entries"] <= W + 2 * D, (
        f"round1 dir_entries={round1_counts['dir_entries']} expected <= {W + 2 * D}, got O(pages*W)"
    )
    assert W <= round1_counts["derived_existence_checks"] <= W + 3 * D, (
        f"round1 derived_existence_checks={round1_counts['derived_existence_checks']} expected <= {W + 3 * D}"
    )
    assert W <= round1_counts["events_existence_checks"] <= W + 3 * D, (
        f"round1 events_existence_checks={round1_counts['events_existence_checks']} expected <= {W + 3 * D}"
    )

    # 下一轮到期（+86401 秒）必须重新枚举目录，证明上一轮候选已在轮次结束时丢弃、无跨轮缓存
    late_ws = workspaces / "ws-0000-next-round"
    exp_next, _ = _seed_store(late_ws / "local_store" / "local.db", "next-round")
    with _count_workspace_discovery(monkeypatch, workspaces) as round2_counts:
        for tick in range(32):
            next_now = _NOW_TS + 86_401 + tick * 0.01
            result = owner_maintenance.run_owner_retention_if_due(
                home,
                now=next_now,
                include_global_indexes=False,
                quota_max_entries=8192,
                quota_max_ms=1000,
                config=fast_scan_cfg,
            )
            assert result.ran is True
            marker = json.loads(state_path.read_text(encoding="utf-8"))
            if not marker.get("maintenance_partial"):
                break
        else:
            pytest.fail("second retention round did not settle")

    assert round2_counts["dir_entries"] >= W + 1
    assert LocalStore(late_ws / "local_store" / "local.db").get_record(exp_next[0]) is None


def test_processed_store_set_order_and_results_match_baseline(tmp_path, monkeypatch):
    """处理到的库集合、每页顺序（含固定库、连字符前缀边界、JSONL/分段目录、pending 续作）和结果与修前一致。"""
    home = ensure_my_agent_home(tmp_path / "home")
    _write_retention_policy(home)
    owner_root = home.owner_home_dir
    workspaces = owner_root / "workspace" / "runtime" / "workspaces"
    workspaces.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(local_maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 4)
    monkeypatch.setattr(local_maintenance, "STEADY_STATE_EVENTS_MAX_DELETE", 5)
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_ENTRIES", 16384)
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_MS", 5000)

    # 3 个固定库候选 + 31 个真实 workspace local.db + 3 个 JSONL-only + 3 个 segment-only = 40 个事件目标（34 个派生库）
    fixed_paths = [
        owner_root / "data" / "local_store.sqlite3",
        owner_root / "data" / "local_store" / "local.db",
        owner_root / "local_store" / "local.db",
    ]
    special_ws_names = [
        "ws-001",
        "ws-002",
        "ws-003",
        "ws-004",
        "ws-005",  # 第 8 个候选（3 固定 + 5 workspace），恰好落在第 1 页末尾 after 边界
        "ws-005-sub",  # '-' (ASCII 45) < '/' (ASCII 47)，检验分页边界与修前严格一致
        "ws-005.2",    # '.' (ASCII 46) < '/' (ASCII 47)
        "ws-0050",     # '0' (ASCII 48) > '/' (ASCII 47)
    ]
    regular_ws_names = [*special_ws_names, *(f"ws-{idx:03d}" for idx in range(10, 33))]
    assert len(regular_ws_names) == 31
    jsonl_only_names = ["ws-101-jsonl", "ws-102-jsonl", "ws-103-jsonl"]
    segment_only_names = ["ws-201-seg", "ws-202-seg", "ws-203-seg"]

    # 插入若干空 workspace 与符号链接 workspace（符号链接必须被拒绝）
    for empty_idx in range(15):
        (workspaces / f"ws-empty-{empty_idx:02d}").mkdir()
    outside = tmp_path / "outside_store"
    _seed_store(outside / "local_store" / "local.db", "outside")
    (workspaces / "ws-000-symlink").symlink_to(outside, target_is_directory=True)

    derived_candidates: list[Path] = []
    event_candidates: list[Path] = []
    db_records: dict[Path, tuple[list[str], list[str]]] = {}
    backlog_refs: dict[str, int] = {}

    for idx, fixed_db in enumerate(fixed_paths):
        exp, fresh = _seed_store(fixed_db, f"fixed-{idx}", recent_events=2)
        derived_candidates.append(fixed_db)
        event_candidates.append(fixed_db)
        db_records[fixed_db] = (exp, fresh)

    for idx, name in enumerate(regular_ws_names):
        db_path = workspaces / name / "local_store" / "local.db"
        is_backlog = name in {"ws-002", "ws-020"}
        # keep_last=2, max_delete=5: 9 old + 4 recent -> slice 1 deletes 5 (partial=True), slice 2 deletes 4 (partial=False) -> 2 slices
        old_events = 9 if is_backlog else 1
        exp, fresh = _seed_store(db_path, name, old_events=old_events, recent_events=2)
        derived_candidates.append(db_path)
        event_candidates.append(db_path)
        db_records[db_path] = (exp, fresh)
        if is_backlog:
            backlog_refs[str(db_path.relative_to(owner_root))] = 2

    jsonl_targets: list[Path] = []
    for name in jsonl_only_names:
        ls_dir = workspaces / name / "local_store"
        jsonl_targets.append(_seed_event_jsonl_only_workspace(ls_dir, name))
        event_candidates.append(ls_dir / "local.db")

    seg_targets: list[tuple[Path, Path]] = []
    for name in segment_only_names:
        ls_dir = workspaces / name / "local_store"
        seg_targets.append(_seed_segment_only_workspace(ls_dir, name))
        event_candidates.append(ls_dir / "local.db")

    assert len(event_candidates) == 40
    assert len(derived_candidates) == 34

    # 跟踪事件维护每页实际访问顺序
    observed_event_pages: list[list[str]] = []
    current_event_page: list[str] = []
    real_maintain_event_store = owner_maintenance._maintain_event_store

    def tracked_maintain_event_store(directory: Path, **kwargs):
        db_target = kwargs.get("db_path") or (directory / "local.db")
        current_event_page.append(str(db_target.relative_to(owner_root)))
        return real_maintain_event_store(directory, **kwargs)

    monkeypatch.setattr(owner_maintenance, "_maintain_event_store", tracked_maintain_event_store)

    cursor = None
    for _ in range(32):
        current_event_page = []
        report = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=cursor)
        if current_event_page:
            observed_event_pages.append(current_event_page)
        if not report.get("partial"):
            assert report["executed"] is True
            break
        cursor = report["cursor"]
    else:
        pytest.fail("event maintenance consistency round did not settle")

    expected_event_pages = _baseline_expected_pages(
        owner_root, event_candidates, pending_Slice_counts=backlog_refs, limit=8
    )
    assert observed_event_pages == expected_event_pages

    # JSONL-only 工作区经事件维护恢复建库后，也会作为真实 local.db 参与后续派生记录裁剪
    expected_derived_candidates = [
        *derived_candidates,
        *(p.parent / "local.db" for p in jsonl_targets if (p.parent / "local.db").is_file()),
    ]
    observed_derived_pages: list[list[str]] = []
    current_derived_page: list[str] = []
    real_prune_derived_store = owner_maintenance._prune_derived_store

    def tracked_prune_derived_store(db_path: Path, **kwargs):
        current_derived_page.append(str(db_path.relative_to(owner_root)))
        return real_prune_derived_store(db_path, **kwargs)

    monkeypatch.setattr(owner_maintenance, "_prune_derived_store", tracked_prune_derived_store)

    cursor = None
    for _ in range(32):
        current_derived_page = []
        report = owner_maintenance._prune_local_store_derived_records(owner_root, now=_NOW_DT, cursor=cursor)
        if current_derived_page:
            observed_derived_pages.append(current_derived_page)
        if not report.get("partial"):
            assert report["executed"] is True
            break
        cursor = report["cursor"]
    else:
        pytest.fail("derived record consistency round did not settle")

    expected_derived_pages = _baseline_expected_pages(
        owner_root, expected_derived_candidates, pending_Slice_counts={}, limit=8
    )
    assert observed_derived_pages == expected_derived_pages

    visited_event_refs = {ref for page in expected_event_pages for ref in page}
    visited_derived_refs = {ref for page in expected_derived_pages for ref in page}

    # 校验所有库与分段的最终处理结果与修前完全一致，且外部符号链接目标未被触碰
    for db_path, (expired_ids, fresh_ids) in db_records.items():
        ref = str(db_path.relative_to(owner_root))
        store = LocalStore(db_path)
        for rec_id in expired_ids:
            if ref in visited_derived_refs:
                assert store.get_record(rec_id) is None
            else:
                assert store.get_record(rec_id) is not None
        for rec_id in fresh_ids:
            assert store.get_record(rec_id) is not None
        with sqlite3.connect(db_path) as conn:
            ev_ids = [
                row[0] for row in conn.execute("SELECT event_id FROM events WHERE event_type = 'maint_test'")
            ]
            if ref in visited_event_refs:
                assert len(ev_ids) == 2
                assert all("recent" in ev_id for ev_id in ev_ids)
            else:
                assert len(ev_ids) == 3

    for expired_seg, retained_seg in seg_targets:
        assert not expired_seg.exists()
        assert retained_seg.is_file()
        assert not (expired_seg.parent.parent / "local.db").exists()

    outside_store = LocalStore(outside / "local_store" / "local.db")
    assert outside_store.count_records() == 2


def test_mid_round_workspace_additions_and_deletions_handled_cleanly(tmp_path):
    """中途新增 workspace 能在本轮（> after）或下一轮（<= after）被处理，中途删除已处理或未处理 workspace 不报错。"""
    home = ensure_my_agent_home(tmp_path / "home")
    _write_retention_policy(home)
    owner_root = home.owner_home_dir
    workspaces = owner_root / "workspace" / "runtime" / "workspaces"
    workspaces.mkdir(parents=True, exist_ok=True)

    initial_names = [f"ws-{idx * 2:03d}" for idx in range(1, 21)]  # ws-002 .. ws-040 共 20 个库
    records_by_name: dict[str, tuple[Path, list[str], list[str]]] = {}
    for name in initial_names:
        db_path = workspaces / name / "local_store" / "local.db"
        exp, fresh = _seed_store(db_path, name)
        records_by_name[name] = (db_path, exp, fresh)

    # 先跑事件维护第 1 页（处理 ws-002 .. ws-016，游标停在 ws-016）
    first_event_page = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=None)
    assert first_event_page.get("partial") is True
    event_cursor = first_event_page["cursor"]
    assert event_cursor["after"].endswith("ws-016/local_store/local.db")

    # 中途变更目录成员：新增一个 > after 的库、新增一个 < after 的库、删除一个未处理库 ws-024 和一个已处理库 ws-004
    added_ahead_db = workspaces / "ws-025-added" / "local_store" / "local.db"
    ahead_exp, ahead_fresh = _seed_store(added_ahead_db, "ws-025-added")
    added_behind_db = workspaces / "ws-005-added" / "local_store" / "local.db"
    behind_exp, behind_fresh = _seed_store(added_behind_db, "ws-005-added")
    shutil.rmtree(workspaces / "ws-024")
    shutil.rmtree(workspaces / "ws-004")

    # 跑完本轮剩余事件维护页：删掉的不报错，且 > after 的 ws-025-added 在本轮即被处理
    for _ in range(16):
        step = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=event_cursor)
        if not step.get("partial"):
            assert step["executed"] is True
            break
        event_cursor = step["cursor"]
    else:
        pytest.fail("event maintenance did not finish after mid-round directory mutation")

    with sqlite3.connect(added_ahead_db) as conn:
        ahead_events = [
            row[0] for row in conn.execute("SELECT event_id FROM events WHERE event_type = 'maint_test'")
        ]
    assert ahead_events == ["ws-025-added-ev-recent-0"]

    # <= after 的 ws-005-added 在本轮或下一轮完成处理
    next_event_cursor = None
    for _ in range(16):
        step = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=next_event_cursor)
        if not step.get("partial"):
            assert step["executed"] is True
            break
        next_event_cursor = step["cursor"]
    with sqlite3.connect(added_behind_db) as conn:
        behind_events = [
            row[0] for row in conn.execute("SELECT event_id FROM events WHERE event_type = 'maint_test'")
        ]
    assert behind_events == ["ws-005-added-ev-recent-0"]

    # 对派生记录裁剪同样验证跨页中途新增与删除
    derived_cursor = None
    for _ in range(16):
        first_derived = owner_maintenance._prune_local_store_derived_records(
            owner_root, now=_NOW_DT, cursor=derived_cursor
        )
        derived_cursor = first_derived.get("cursor")
        if first_derived["executed"]:
            break
    assert first_derived.get("partial") is True and isinstance(derived_cursor, dict)

    added_ahead_db2 = workspaces / "ws-031-added" / "local_store" / "local.db"
    ahead_exp2, ahead_fresh2 = _seed_store(added_ahead_db2, "ws-031-added")
    added_behind_db2 = workspaces / "ws-001-added" / "local_store" / "local.db"
    behind_exp2, behind_fresh2 = _seed_store(added_behind_db2, "ws-001-added")
    shutil.rmtree(workspaces / "ws-032")

    for _ in range(24):
        step = owner_maintenance._prune_local_store_derived_records(
            owner_root, now=_NOW_DT, cursor=derived_cursor
        )
        if not step.get("partial"):
            assert step["executed"] is True
            break
        derived_cursor = step["cursor"]
    else:
        pytest.fail("derived pruning did not finish after mid-round directory mutation")

    ahead_store2 = LocalStore(added_ahead_db2)
    assert ahead_store2.get_record(ahead_exp2[0]) is None
    assert ahead_store2.get_record(ahead_fresh2[0]) is not None

    # 下一轮派生记录裁剪必须处理完 <= after 的新增 workspace
    derived_cursor = None
    for _ in range(24):
        step = owner_maintenance._prune_local_store_derived_records(
            owner_root, now=_NOW_DT, cursor=derived_cursor
        )
        if not step.get("partial"):
            assert step["executed"] is True
            break
        derived_cursor = step["cursor"]
    behind_store2 = LocalStore(added_behind_db2)
    assert behind_store2.get_record(behind_exp2[0]) is None
    assert behind_store2.get_record(behind_fresh2[0]) is not None


@pytest.fixture
def discovery_owner(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    _write_retention_policy(home)
    try:
        yield home
    finally:
        retention_scan.release_owner_pin_builds(home.owner_home_dir)


@pytest.mark.parametrize("page_end,leading", [("ws-X-sub", 6), ("ws-X.2", 5)])
@pytest.mark.parametrize("resume", ["live_cursor", "next_tick", "restart"])
def test_prefix_pages_match_full_scan_at_each_boundary(discovery_owner, page_end, leading, resume):
    home = discovery_owner
    owner = home.owner_home_dir
    workspaces = owner / "workspace/runtime/workspaces"
    names = [*(f"a{i}" for i in range(leading)), "ws-X", "ws-X-sub", "ws-X.2", "ws-Y", "ws-Z"]
    paths = [workspaces / name / "local_store/local.db" for name in names]
    for path, name in zip(paths, names, strict=True):
        _seed_store(path, name, expired_derived=0, fresh_derived=0)
    expected = _baseline_expected_pages(owner, paths, pending_Slice_counts={})
    assert Path(expected[0][-1]).parts[-3] == page_end
    assert Path(expected[1][0]).parts[-3] == "ws-X"

    retention_scan.current_retention_pins(home, (), [], now=_NOW_DT)
    first = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS)
    cursor = first["cursor"]
    if resume != "live_cursor":
        cursor = json.loads(json.dumps(cursor))
    if resume == "restart":
        retention_scan.release_owner_pin_builds(owner)
    second = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS + 1, cursor=cursor)
    assert not second["partial"]
    assert [[s["database"] for s in step["stores"]] for step in (first, second)] == expected


@pytest.mark.parametrize("selection", ["deferred_proof", "advanced_page"])
def test_new_database_in_existing_workspace_is_processed_at_next_eligible_page(discovery_owner, monkeypatch, selection):
    home = discovery_owner
    owner = home.owner_home_dir
    workspaces = owner / "workspace/runtime/workspaces"
    before = ["ws-010"] if selection == "deferred_proof" else [f"ws-{i:03d}" for i in range(3, 11)]
    for name in [*before, "ws-020", "ws-030"]:
        _seed_store(workspaces / name / "local_store/local.db", name)
    late = workspaces / "ws-015/local_store/local.db"
    late.parent.mkdir(parents=True)

    if selection == "deferred_proof":
        def pause_proof(*args):
            raise OSError("synthetic proof not ready")

        with monkeypatch.context() as mp:
            mp.setattr(owner_maintenance, "_derived_refs", pause_proof)
            first = owner_maintenance._prune_local_store_derived_records(owner, now=_NOW_DT)
        assert first["error_message"] == "synthetic proof not ready"
    else:
        first = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS)
    assert first["partial"]
    expired, fresh = _seed_store(late, "ws-015")

    if selection == "deferred_proof":
        step = owner_maintenance._prune_local_store_derived_records(owner, now=_NOW_DT, cursor=first["cursor"])
        assert [s["database"] for s in step["stores"]] == [
            str((workspaces / name / "local_store/local.db").relative_to(owner))
            for name in ("ws-010", "ws-015", "ws-020", "ws-030")
        ]
        store = LocalStore(late)
        assert store.get_record(expired[0]) is None and store.get_record(fresh[0]) is not None
    else:
        step = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS + 1, cursor=first["cursor"])
        assert [Path(s["database"]).parts[-3] for s in step["stores"]] == ["ws-015", "ws-020", "ws-030"]
        with sqlite3.connect(late) as conn:
            assert conn.execute("SELECT event_id FROM events WHERE event_type='maint_test'").fetchall() == [
                ("ws-015-ev-recent-0",)
            ]


@pytest.mark.parametrize("interrupt_at", ["discovering", "processing_derived", "processing_events", "before_marker"])
def test_interruption_detaches_local_store_round_without_retiring_needed_pins(discovery_owner, monkeypatch, interrupt_at):
    home = discovery_owner
    owner = home.owner_home_dir
    for n in range(10):
        _seed_store(owner / f"workspace/runtime/workspaces/w{n}/local_store/local.db", f"w{n}")
    retention_scan.current_retention_pins(home, (), [], now=_NOW_DT)
    interrupted = []

    def interrupt_once(*args, **kwargs):
        interrupted.append(retention_scan._CURRENT_PIN_BUILDS[owner])
        raise RuntimeError("synthetic maintenance interruption")

    if interrupt_at == "processing_events":
        monkeypatch.setattr(owner_maintenance, "_maintain_event_store", interrupt_once)
        result = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS)
        assert result == {"executed": False, "reason": "error", "error_type": "RuntimeError"}
    else:
        with pytest.raises(RuntimeError, match="^synthetic maintenance interruption$"):
            if interrupt_at == "before_marker":
                monkeypatch.setattr(owner_maintenance, "run_owner_storage_maintenance_slice", interrupt_once)
                owner_maintenance.run_owner_retention_if_due(home, now=_NOW_TS, include_global_indexes=False)
            else:
                target, name = ((local_maintenance, "local_store_candidate_exists") if interrupt_at == "discovering"
                                else (owner_maintenance, "_prune_derived_store"))
                monkeypatch.setattr(target, name, interrupt_once)
                owner_maintenance._prune_local_store_derived_records(owner, now=_NOW_DT)
    assert len(interrupted) == 1
    assert retention_scan._CURRENT_PIN_BUILDS[owner] is interrupted[0]
    assert vars(interrupted[0]).get("local_store_round") is None


def test_events_only_discovery_does_not_extend_pin_projection_lifetime(discovery_owner):
    home = discovery_owner
    owner = home.owner_home_dir
    retention_scan.current_retention_pins(home, (), [], now=_NOW_DT)
    projection = retention_scan._CURRENT_PIN_BUILDS[owner]
    owner_maintenance._maybe_release_owner_pins(owner, {
        "maintenance_partial": True,
        "local_store_events_maintenance": {"partial": True, "cursor": {"after": "ws", "pending": []}},
    })
    assert owner not in retention_scan._CURRENT_PIN_BUILDS
    assert projection.closed


def test_pending_segment_only_discovery_oserror_keeps_cursor_and_resumes(discovery_owner, monkeypatch):
    """最后一个 pending 的 segment-only 目录在发现时瞬态抛 OSError，应保留未验证原游标与 segment_cursors，并清除已确认不存在的 pending。"""
    home = discovery_owner
    owner = home.owner_home_dir
    workspaces = owner / "workspace" / "runtime" / "workspaces"
    seg_ls_dir = workspaces / "ws-seg-only" / "local_store"
    _seed_segment_only_workspace(seg_ls_dir, "ws-seg-only")
    seg_path = seg_ls_dir / "local.db"
    seg_ref = str(seg_path.relative_to(owner))
    gone_ref = str(Path("workspace", "runtime", "workspaces", "ws-gone", "local_store", "local.db"))
    saved_seg_cursor = {"after": "2026-10-01.jsonl"}

    real_exists = local_maintenance.local_store_candidate_exists
    failed_once = {"done": False}

    def flaky_exists(h: Path, path: Path, *, include_event_files: bool, include_segment_only_dirs: bool = False) -> bool:
        if path == seg_path and not failed_once["done"]:
            failed_once["done"] = True
            raise OSError("transient stat failure")
        return real_exists(
            h, path, include_event_files=include_event_files, include_segment_only_dirs=include_segment_only_dirs,
        )

    initial_cursor = {
        "after": "",
        "mode": "pending",
        "pending": [gone_ref, seg_ref],
        "segment_cursors": {gone_ref: {"after": "2026-09-01.jsonl"}, seg_ref: saved_seg_cursor},
    }

    with monkeypatch.context() as mp:
        mp.setattr(local_maintenance, "local_store_candidate_exists", flaky_exists)
        first = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=initial_cursor)

    assert failed_once["done"] is True
    assert first["executed"] is False
    assert first["reason"] == "error"
    assert first["counts_complete"] is False
    assert first["discovery_errors"] == [{"source": seg_ref, "error_type": "OSError"}]
    assert first.get("partial") is True
    assert first.get("cursor") == {
        "after": "",
        "mode": "pending",
        "pending": [seg_ref],
        "segment_cursors": {seg_ref: saved_seg_cursor},
    }

    observed_cursors = []
    real_maintain = owner_maintenance._maintain_event_store

    def spy_maintain(directory: Path, **kwargs):
        observed_cursors.append((directory, kwargs.get("segment_cursor")))
        return real_maintain(directory, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(owner_maintenance, "_maintain_event_store", spy_maintain)
        resumed = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS + 1, cursor=first["cursor"])

    assert resumed["executed"] is True
    assert not resumed.get("partial")
    assert observed_cursors == [(seg_ls_dir, saved_seg_cursor)]


@pytest.mark.parametrize("fail_target", ["parent_dir", "db_file"])
def test_pending_candidate_eio_stat_error_preserves_cursor_and_resumes(discovery_owner, monkeypatch, fail_target):
    """候选目录或库文件底层 stat/lstat 瞬态抛 EIO 时，不得误判为不存在而清空 pending 与 segment_cursors。"""
    import errno

    home = discovery_owner
    owner = home.owner_home_dir
    workspaces = owner / "workspace" / "runtime" / "workspaces"
    ls_dir = workspaces / "ws-eio" / "local_store"
    db_path = ls_dir / "local.db"
    if fail_target == "parent_dir":
        _seed_segment_only_workspace(ls_dir, "ws-eio")
        target = ls_dir
    else:
        _seed_store(db_path, "ws-eio", expired_derived=0, fresh_derived=0, old_events=1, recent_events=1)
        target = db_path
    ref = str(db_path.relative_to(owner))
    gone_ref = str(Path("workspace", "runtime", "workspaces", "ws-gone", "local_store", "local.db"))
    saved_seg_cursor = {"after": "2026-10-01.jsonl"}

    real_stat = os.stat
    real_lstat = os.lstat
    failed = {"count": 0}

    def maybe_raise_eio(path):
        if isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)) == target:
            failed["count"] += 1
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(target))

    def flaky_stat(path, *args, **kwargs):
        maybe_raise_eio(path)
        return real_stat(path, *args, **kwargs)

    def flaky_lstat(path, *args, **kwargs):
        maybe_raise_eio(path)
        return real_lstat(path, *args, **kwargs)

    initial_cursor = {
        "after": "",
        "mode": "pending",
        "pending": [gone_ref, ref],
        "segment_cursors": {gone_ref: {"after": "2026-09-01.jsonl"}, ref: saved_seg_cursor},
    }

    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", flaky_stat)
        mp.setattr(os, "lstat", flaky_lstat)
        first = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS, cursor=initial_cursor)

    assert failed["count"] >= 1
    assert first["executed"] is False
    assert first["reason"] == "error"
    assert first["counts_complete"] is False
    assert first["discovery_errors"] == [{"source": ref, "error_type": "OSError"}]
    assert first.get("partial") is True
    assert first.get("cursor") == {
        "after": "",
        "mode": "pending",
        "pending": [ref],
        "segment_cursors": {ref: saved_seg_cursor},
    }

    observed_cursors = []
    real_maintain = owner_maintenance._maintain_event_store

    def spy_maintain(directory: Path, **kwargs):
        observed_cursors.append((directory, kwargs.get("segment_cursor")))
        return real_maintain(directory, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(owner_maintenance, "_maintain_event_store", spy_maintain)
        resumed = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS + 1, cursor=first["cursor"])

    assert resumed["executed"] is True
    assert not resumed.get("partial")
    assert observed_cursors == [(ls_dir, saved_seg_cursor)]


