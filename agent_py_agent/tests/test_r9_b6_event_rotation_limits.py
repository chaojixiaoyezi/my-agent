"""R9-B6 回归测试：超 64 KiB 事件轮转、突破 128 同日段上限与保守 manifest 保留安全。"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore, maintenance
from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage.event_segment_proofs import (
    read_segment_manifest,
    segment_day,
    segment_tail_facts,
    segment_tail_precheck,
)
from agent_py_agent.agent.local_storage.events import (
    EVENT_JSONL_SAME_DAY_ROTATE_BYTES,
    event_segment_manifest_path,
    event_segments_dir,
    iter_event_jsonl_paths,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
)


def _line(event_id: str, created_at: float | str, payload: object) -> bytes:
    record = {
        "event_id": event_id,
        "event_type": "audit_detail",
        "record_id": "",
        "payload": payload,
        "created_at": created_at,
    }
    return (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _read_events(paths: list[Path]) -> list[dict]:
    records: list[dict] = []
    for path in paths:
        with path.open("rb") as handle:
            for raw in handle:
                if raw.strip():
                    records.append(json.loads(raw))
    return records


def test_large_96kib_events_rotate_at_64mib_and_preserve_chronological_readability(tmp_path):
    """复现 Astra long_events 探针：900 条 96 KiB 合法事件在 64 MiB 处真实轮转且全量可读可证可删。"""
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    payload = {"detail": "p" * (96 * 1024)}
    recorded_ids: list[str] = []
    sealed_at_checkpoint = 0

    # 复用生产批次连接；每条仍走原 SQLite 提交、JSONL 追加和真轮转。
    with store.connection_batch():
        for idx in range(900):
            event = store.record_event("audit_detail", payload=payload)
            recorded_ids.append(event.event_id)
            if idx == 699:
                sealed_at_checkpoint = len(iter_event_jsonl_paths(store.events_path)) - 1

        followup_1 = store.record_event("short_followup", payload={"phase": 1})
        followup_2 = store.record_event("short_followup", payload={"phase": 2})
    recorded_ids.extend([followup_1.event_id, followup_2.event_id])

    assert sealed_at_checkpoint >= 1
    assert store.events_path.stat().st_size < EVENT_JSONL_SAME_DAY_ROTATE_BYTES

    paths = iter_event_jsonl_paths(store.events_path)
    sealed_paths = [p for p in paths if p != store.events_path]
    assert len(sealed_paths) >= 1

    # 所有事件在封存段 + 活动文件里按时间/写入序完整保留，与 SQLite 1:1 一致。
    all_records = _read_events(paths)
    all_records.sort(key=lambda row: row["created_at"])
    with store._connection() as conn:
        sql_ids = [row[0] for row in conn.execute("SELECT event_id FROM events ORDER BY seq").fetchall()]
    assert sql_ids == recorded_ids
    assert [row["event_id"] for row in all_records] == recorded_ids

    # 96 KiB 边界行落在有界读窗内，manifest 完整且在事件仍存活时不被误删。
    sealed = sealed_paths[0]
    manifest = read_segment_manifest(sealed)
    assert manifest is not None
    assert manifest["db_identity"] == store._events_db_identity
    assert manifest["first_event_id"] == recorded_ids[0]
    assert maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES)["removed_segments"] == 0
    assert sealed.exists()

    # 从 SQLite 删掉该段内的所有事件后，按量证明能正常证毕并清理该段（保留活动文件）。
    sealed_ids = [row["event_id"] for row in _read_events([sealed])]
    with store._connection() as conn:
        conn.executemany("DELETE FROM events WHERE event_id = ?", [(eid,) for eid in sealed_ids])
        conn.commit()
    active_before = store.events_path.read_bytes()
    for _ in range(16):
        res = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES)
        if not sealed.exists():
            break
    assert not sealed.exists() and not event_segment_manifest_path(sealed).exists()
    assert res["quarantined_segments"] == 0
    assert store.events_path.read_bytes() == active_before


def test_large_tail_segment_age_check_and_unproven_manifest_conservative_retention(tmp_path, monkeypatch):
    """超过 64 KiB 尾行的段在预算不足时保守延期而非误隔离；不可证边界轮转时不猜时间戳也不误删。"""
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    old_ts = now - 200 * 86400.0
    cutoff = now - 90 * 86400.0
    seg_dir = event_segments_dir(store.events_path)
    seg_dir.mkdir(parents=True, exist_ok=True)

    # 1. 96 KiB 尾行段：64 KiB 预算下不误报坏段；足额预算下识别真实时间戳。
    #    Perf3 #13c（R2-03）：预检读不完尾行时原先返回 partial 并让调用方留原游标，每拍重读同一尾窗、永不前进；
    #    现改为 scan，转入可续的整段扫描（续读长行、整行读完才裁决），"不误隔离"的原意不变。
    recent_large = seg_dir / "2020-01-01.jsonl"
    recent_large.write_bytes(
        _line("e-old", old_ts, {"p": "a" * 1024})
        + _line("e-recent-big", now, {"p": "b" * (96 * 1024)})
    )
    facts, scanned = segment_tail_facts(recent_large, 64 * 1024)
    assert facts is None and scanned == 64 * 1024
    pre_state, pre_scanned = segment_tail_precheck(
        recent_large, recent_large.stat(), 64 * 1024, cutoff, resuming=False,
    )
    assert pre_state == "scan" and pre_scanned == 64 * 1024

    pre_ok, pre_ok_scanned = segment_tail_precheck(
        recent_large, recent_large.stat(), STORAGE_LANE_SLICE_BYTES, cutoff, resuming=False,
    )
    assert pre_ok == "retained" and pre_ok_scanned > 64 * 1024
    # 即使执行完整年龄维护也不会误隔离或误删未过期大尾段。
    age_res = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES, age_before=cutoff)
    assert age_res["quarantined_segments"] == 0 and age_res["removed_segments"] == 0 and recent_large.exists()

    # 2. 当活动文件达到同日阈值且尾行不可解析（无有效时间戳/超大残行）时，仍必须轮转，
    #    且不落盘伪造 manifest（保持 manifest 缺失 -> age_only 保守路径），绝不允许按量删除误删它。
    same_day_threshold = STORAGE_LANE_SLICE_BYTES + 4096
    monkeypatch.setattr(events_module, "EVENT_JSONL_SAME_DAY_ROTATE_BYTES", same_day_threshold)
    valid_head = _line("head-ok", now, {"p": "x" * 1024})
    # 尾部写一个有效结构但无有效 created_at 的超大行，使 _event_line_day 返回 None。
    unproven_tail = (json.dumps({"event_id": "tail-no-ts", "payload": "z" * same_day_threshold}) + "\n").encode()
    store.events_path.write_bytes(valid_head + unproven_tail)

    after = store.record_event("after_unproven_rotation")
    assert store.events_path.stat().st_size < same_day_threshold
    assert json.loads(store.events_path.read_text(encoding="utf-8"))["event_id"] == after.event_id

    sealed_candidates = [p for p in iter_event_jsonl_paths(store.events_path)
                         if p not in {store.events_path, recent_large}]
    assert len(sealed_candidates) == 1
    sealed_unproven = sealed_candidates[0]
    assert not event_segment_manifest_path(sealed_unproven).exists()
    assert read_segment_manifest(sealed_unproven) is None

    # 未证明边界的段走保守路径：按量维护绝不删除。
    count_res = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES)
    assert count_res["removed_segments"] == 0 and sealed_unproven.exists()


def test_same_day_rotation_continues_past_128_segments_without_dir_scan_or_overwrite(tmp_path, monkeypatch):
    """复现 Astra rotation_slots 探针：129 个同日段占满后继续 O(log N) 无扫描轮转到 .129+ 且不覆盖旧段。"""
    fixed_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(events_module, "time", SimpleNamespace(time=lambda: fixed_now))
    with events_module._EVENT_FIRST_DAY_CACHE_LOCK:
        events_module._event_first_day_cache = {}

    same_day_threshold = STORAGE_LANE_SLICE_BYTES + 4096
    monkeypatch.setattr(events_module, "EVENT_JSONL_SAME_DAY_ROTATE_BYTES", same_day_threshold)

    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    seg_dir = event_segments_dir(store.events_path)
    seg_dir.mkdir(mode=0o700, parents=True)

    day = "2026-12-01"
    existing_markers: dict[Path, bytes] = {}
    for num in range(STORAGE_LANE_SLICE_ENTRIES + 1):
        suffix = f".{num}" if num else ""
        path = seg_dir / f"{day}{suffix}.jsonl"
        marker = _line(f"pre-{num:03d}", fixed_now, {"slot": num})
        path.write_bytes(marker)
        existing_markers[path] = marker

    # 预先插入一个不在 DB 的大段以验证新封存段也能走完按量证明并删除。
    probe_counts: list[int] = []
    actual_lexists = os.path.lexists

    def tracked_lexists(path):
        if Path(path).parent == seg_dir:
            probe_counts[-1] += 1
        return actual_lexists(path)

    def forbidden_scandir(*args, **kwargs):
        raise AssertionError("轮转热路径不得调用 os.scandir 枚举历史目录")

    monkeypatch.setattr(events_module.os.path, "lexists", tracked_lexists)
    monkeypatch.setattr(events_module.os, "scandir", forbidden_scandir)

    new_events = []
    half_pad = "k" * ((same_day_threshold // 2) + 512)
    for rot_idx in range(5):
        seed_first = f"rot-seed-{rot_idx}-a"
        seed_last = f"rot-seed-{rot_idx}-b"
        store.events_path.write_bytes(
            _line(seed_first, fixed_now, {"pad": half_pad})
            + _line(seed_last, fixed_now, {"pad": half_pad})
        )
        probe_counts.append(0)
        ev = store.record_event("slot_overflow", payload={"idx": rot_idx})
        new_events.append((seed_first, seed_last, ev.event_id))

    # 129 个前序槽位绝不能被覆盖；新增 5 个段落在 .129..133 且全部有有效 manifest 与合法段名日期。
    for path, marker in existing_markers.items():
        assert path.read_bytes() == marker

    extra_segments = [seg_dir / f"{day}.{STORAGE_LANE_SLICE_ENTRIES + 1 + i}.jsonl" for i in range(5)]
    for seg in extra_segments:
        assert seg.exists()
        assert segment_day(seg.name) == date(2026, 12, 1)
        manifest = read_segment_manifest(seg)
        assert manifest is not None and manifest["db_identity"] == store._events_db_identity

    # 每次突破 128 后的探测次数保持对数级有界（基础 129 + <= 12 次指数/二分探测）。
    assert all(count <= STORAGE_LANE_SLICE_ENTRIES + 15 for count in probe_counts), probe_counts

    # 验证所有已有与新增段均可通过 iter_event_jsonl_paths 枚举（临时恢复 scandir）。
    monkeypatch.undo()
    all_paths = iter_event_jsonl_paths(store.events_path)
    assert len(all_paths) == STORAGE_LANE_SLICE_ENTRIES + 1 + 5 + 1

    # 对其中一个带真实已删 ID 的 .129+ 段验证按量证明与安全清理。
    first_extra = extra_segments[0]
    with store._connection() as conn:
        # 既有 129 个无 manifest 占位段走 age_only 不阻塞，仅 extra_segments 有 manifest；
        # 由于种子事件未入库（模拟已删），应能顺利证毕并清理全部 5 个 extra_segments。
        sql_ids = {row[0] for row in conn.execute("SELECT event_id FROM events").fetchall()}
    assert all(ev_id in sql_ids for _first, _last, ev_id in new_events)

    for _ in range(10):
        res = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES * 2)
        if not any(seg.exists() for seg in extra_segments):
            break
    assert not first_extra.exists()
    assert not any(seg.exists() for seg in extra_segments)
    for path, marker in existing_markers.items():
        assert path.read_bytes() == marker
