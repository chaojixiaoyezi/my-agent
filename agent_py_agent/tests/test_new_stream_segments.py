"""只用临时目录与自建库；不接入口、不移动存量。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from agent_py_agent.agent.common.agent_time import cold_segment_bucket, stream_segment_bucket
from agent_py_agent.agent.local_storage import segment_store, stream_frames
from agent_py_agent.agent.local_storage.segment_store import SegmentStore, initialize_segments
from agent_py_agent.agent.local_storage.stream_frames import (
    STREAM_POLICIES,
    SegmentError,
    SegmentRecord,
)

START = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
DAY = 86400
MIB = 1024 * 1024


@pytest.fixture
def catalog(tmp_path):
    with closing(sqlite3.connect(tmp_path / "owner_state.sqlite3")) as db:
        initialize_segments(db)
        yield db


def _store(root, db, stream="usage", **options):
    return SegmentStore(root, db, scope="sample", stream=stream, **options)


def _event(key, t=START, *, payload=b"sample", revision="1"):
    return SegmentRecord(key, revision, t, payload)


def _files(root, stream="usage"):
    return sorted((root / "segments" / stream).glob("*"))


def test_no_period_side_effect_and_legacy_still_rejects_month(tmp_path, catalog):
    assert stream_segment_bucket("month", START - 1) == "month-2026-11-01"
    assert stream_segment_bucket("month", START) == "month-2026-12-01"
    assert cold_segment_bucket("week", START) == "week-2026-11-30"
    with pytest.raises(ValueError, match="COLD_INVALID_PERIOD"):
        cold_segment_bucket("month", START)
    for name in ("task_calls", "telemetry", "tool_result", "../../other"):
        with pytest.raises(ValueError, match="ineligible"):
            _store(tmp_path, catalog, name)
    with pytest.raises(ValueError, match="ineligible"):
        _store(tmp_path, catalog, strong_erase=True)
    for name, policy in STREAM_POLICIES.items():
        expected = 64 if name.startswith("gateway_") else (
            32 if name in {"snapshots", "run_facts", "subagent_results", "search_events",
                          "context_bundle", "runtime_fact", "run_workspace"} else 16
        )
        assert policy.period == ("day" if expected == 64 else "month")
        assert policy.cap_bytes == expected * MIB
    store = _store(tmp_path, catalog)
    with pytest.raises(ValueError, match="TIMESTAMP"):
        store.append(_event("invalid", float("nan")))
    assert not (tmp_path / "segments").exists()
    assert "WITHOUT ROWID" in catalog.execute(
        "SELECT sql FROM sqlite_master WHERE name='segment_lookup'"
    ).fetchone()[0]


@pytest.mark.parametrize("name", ["usage", "snapshots"])
def test_exact_limit_period_roll_late_and_closed_part_unchanged(tmp_path, catalog, name):
    store = _store(tmp_path, catalog, name)
    sample = _event("a", START, payload=b"\xff\x00\x01")
    length = len(sample.encode("sample", name))
    store.policy = replace(store.policy, cap_bytes=2 * length)
    with pytest.raises(SegmentError, match="too_large"):
        store.append(replace(sample, payload=b"x" * length * 2))
    assert not (tmp_path / "segments").exists()
    first = store.append(sample)
    assert store.append(replace(sample, key="b")) == first
    path, = _files(tmp_path, name)
    assert path.name == f"month-2026-12-01-part-000001-from-2026-12-01.{store.policy.format}"
    before = path.stat().st_mtime_ns, path.read_bytes()
    second = store.append(replace(sample, key="c", source_time=START + 13 * DAY))
    third = store.append(replace(sample, key="d", source_time=START + 32 * DAY))
    fourth = store.append(replace(sample, key="e", source_time=START + 2 * DAY))
    fifth = store.append(replace(sample, key="f", source_time=START + DAY))
    assert len({first, second, third, fourth, fifth}) == 5
    assert [p.stem for p in _files(tmp_path, name)] == [
        "month-2026-12-01-part-000001-from-2026-12-01",
        "month-2026-12-01-part-000002-from-2026-12-14",
        "month-2026-12-01-part-000003-from-2026-12-03",
        "month-2026-12-01-part-000004-from-2026-12-02",
        "month-2027-01-01-part-000001-from-2027-01-02",
    ]
    assert store._part(first)["state"] == "closed"
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before
    assert store.read("a", "1") == sample


def test_composite_bytes_refs_and_gateway_day(tmp_path, catalog):
    store = _store(tmp_path, catalog, "gateway_terminal")
    record = SegmentRecord("same", "1", START + 0.25, b"\0\xff", (b"\0", b"\1", b""), ("a", "a", "甲"))
    segment = store.append(record, source_stamp="v1")
    assert store.read("same", "1") == record
    assert store.append(record, source_stamp="v1") == segment
    with pytest.raises(SegmentError, match="revision_conflict"):
        store.append(record, source_stamp="v2")
    assert store.append(replace(record, revision="2", source_time=START + DAY)) != segment
    assert [p.name for p in _files(tmp_path, store.stream)] == [
        "day-2026-12-01-part-000001-from-2026-12-01.sqlite3",
        "day-2026-12-02-part-000001-from-2026-12-02.sqlite3",
    ]


def test_exact_id_revision_and_hash(tmp_path, catalog):
    store = _store(tmp_path, catalog)
    row = _event("甲", payload=b"\xff\x00\n")
    segment = store.append(row)
    second = replace(row, revision="2", payload=b"new")
    assert store.append(second) == segment
    assert store.read("甲", "1") == row
    with pytest.raises(KeyError):
        store.read("甲", "absent")
    path, = _files(tmp_path)
    data = path.read_bytes()
    assert store._part(segment)["digest"] == hashlib.sha256(data).hexdigest()
    assert json.loads(data.splitlines()[0])["digest"] == hashlib.sha256(row.payload).hexdigest()
    path.write_bytes(b"!" + data[1:])
    with pytest.raises(SegmentError, match="digest_mismatch"):
        store.read("甲", "1")
    assert store.read("甲", "2") == second
    catalog.execute("UPDATE segment_lookup SET offset=? WHERE revision='2'", (len(data),))
    catalog.commit()
    with pytest.raises(SegmentError, match="bounds_invalid"):
        store.read("甲", "2")
    catalog.execute("UPDATE segment_lookup SET offset='bad' WHERE revision='2'")
    catalog.commit()
    with pytest.raises(SegmentError, match="bounds_invalid"):
        store.read("甲", "2")


def test_only_whole_unpinned_expired_part(tmp_path, catalog):
    store = _store(tmp_path, catalog, retention_seconds=DAY)
    part = store.append(_event("one"))
    assert store.append(_event("two", START + DAY)) == part
    others = store.append(_event("other", START + 32 * DAY))
    assert not store.retire(part, now=START + DAY, pinned=lambda _: False)
    assert not store.retire(part, now=START + 2 * DAY, pinned=lambda p: p == part)
    assert len(_files(tmp_path)) == 2
    assert store.retire(part, now=START + 2 * DAY, pinned=lambda _: False)
    assert not store.retire(part, now=START + 2 * DAY, pinned=lambda _: False)
    assert len(_files(tmp_path)) == 1
    assert catalog.execute("SELECT segment FROM segment_lookup").fetchall() == [(others,)]
    assert store.read("other", "1") == _event("other", START + 32 * DAY)


@pytest.mark.parametrize("replacement", [None, b"sample", b"changed"])
def test_retire_at_lookup_rechecks_same_revision_once(tmp_path, catalog, monkeypatch, replacement):
    store = _store(tmp_path, catalog, retention_seconds=1)
    part = store.append(_event("a"))
    store.append(_event("a", START + 32 * DAY, revision="2"))
    original = store._lookup
    calls = []

    def lookup(key, revision):
        found = original(key, revision)
        calls.append((key, revision))
        if len(calls) == 1:
            assert store.retire(part, now=START + 1, pinned=lambda _: False)
            if replacement is not None:
                writer = _store(tmp_path, catalog, retention_seconds=1)
                writer.append(_event("a", payload=replacement))
        return found

    monkeypatch.setattr(store, "_lookup", lookup)
    if replacement is None:
        with pytest.raises(KeyError):
            store.read("a", "1")
    elif replacement == b"sample":
        assert store.read("a", "1") == _event("a")
    else:
        with pytest.raises(SegmentError, match="revision_conflict"):
            store.read("a", "1")
    assert calls == [("a", "1"), ("a", "1")]
    assert store.read("a", "2").revision == "2"


def test_cas_loss_never_publishes_unowned_tail(tmp_path, catalog, monkeypatch):
    store = _store(tmp_path, catalog)
    old = store.append(_event("old"))
    real = segment_store.append_frame

    def invalidate(*args):
        result = real(*args)
        catalog.execute("UPDATE segment_catalog SET epoch=epoch+1 WHERE segment=?", (old,))
        catalog.commit()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(segment_store, "append_frame", invalidate)
        with pytest.raises(SegmentError, match="reservation_lost"):
            store.append(_event("tail"))
    assert store.read("old", "1") == _event("old")
    with pytest.raises(KeyError):
        store.read("tail", "1")
    assert store.append(_event("new")) != old


def _worker(root, mode):
    # 仅本测试新开的进程调用。退出点位于本进程写帧、刷盘回读和 CAS 发表的边界。
    with closing(sqlite3.connect(root / "owner_state.sqlite3")) as db:
        store = _store(root, db)
        if mode in ("left", "right"):
            publish = store._publish

            def overlap(*args):
                deadline = time.monotonic() + 12
                while db.execute("SELECT COUNT(*) FROM segment_catalog").fetchone()[0] < 2:
                    assert time.monotonic() < deadline
                    time.sleep(0.005)
                return publish(*args)

            store._publish = overlap
            for number in range(5):
                store.append(_event(f"{mode}-{number}"))
            return
        store.append(_event("stable"))
        if mode == "before_flush":
            write = stream_frames.append_chunks

            def crash_after_write(*args, **kwargs):
                write(*args, **kwargs)
                os._exit(73)

            stream_frames.append_chunks = crash_after_write
        if mode == "before_publish":
            store._publish = lambda *a: os._exit(73)
        store.append(_event("tail"))
        os._exit(73)


def _command(root, mode):
    code = (
        "import sys; from pathlib import Path; "
        "from agent_py_agent.tests.test_new_stream_segments import _worker; "
        "_worker(Path(sys.argv[1]), sys.argv[2])"
    )
    return [sys.executable, "-X", "gil=0", "-c", code, str(root), mode]


@pytest.mark.parametrize("mode", ["before_flush", "before_publish", "after_publish"])
def test_crash_boundaries_and_restart(tmp_path, catalog, mode):
    result = subprocess.run(_command(tmp_path, mode), timeout=25, check=False)
    assert result.returncode == 73
    resumed = _store(tmp_path, catalog)
    assert resumed.read("stable", "1") == _event("stable")
    path, = _files(tmp_path)
    before = path.read_bytes()
    assert len(before.splitlines()) == 2
    if mode == "after_publish":
        assert resumed.read("tail", "1") == _event("tail")
    else:
        with pytest.raises(KeyError):
            resumed.read("tail", "1")
        assert len(before) > catalog.execute("SELECT committed_end FROM segment_catalog").fetchone()[0]
    resumed.append(_event("later"))
    if mode == "after_publish":
        # 新入口续写已发表的尾片：仍是这一片，已提交字节原样在前。
        assert _files(tmp_path) == [path] and path.read_bytes().startswith(before)
        assert resumed.read("later", "1") == _event("later")
    else:
        # 未发表尾（writing）永不接管：另开新片，原片字节不动。
        assert len(_files(tmp_path)) == 2 and path.read_bytes() == before


def test_new_writers_continue_the_published_tail_of_their_month(tmp_path, catalog):
    # 每个维护拍各建一个写入口：同月 30 条进同一片，不按拍数开片。
    for n in range(30):
        _store(tmp_path, catalog).append(_event(f"tick-{n}", START + n * 3600))
    path, = _files(tmp_path)
    assert all(_store(tmp_path, catalog).read(f"tick-{n}", "1") == _event(f"tick-{n}", START + n * 3600)
               for n in range(30))
    # 早于尾片最新时间的记录、下个月的记录各开新片；已提交前缀不变。
    before = path.read_bytes()
    _store(tmp_path, catalog).append(_event("late", START))
    _store(tmp_path, catalog).append(_event("next-month", START + 32 * DAY))
    assert len(_files(tmp_path)) == 3 and path.read_bytes() == before


def test_new_writer_never_resumes_a_changed_or_unpublished_tail(tmp_path, catalog):
    store = _store(tmp_path, catalog)
    store.append(_event("a"))
    path, = _files(tmp_path)
    data = path.read_bytes()
    path.write_bytes(b"!" + data[1:])
    _store(tmp_path, catalog).append(_event("b", START + 1))
    assert len(_files(tmp_path)) == 2 and path.read_bytes() == b"!" + data[1:]
    catalog.execute("UPDATE segment_catalog SET state='writing' WHERE part=2")
    catalog.commit()
    _store(tmp_path, catalog).append(_event("c", START + 2))
    assert len(_files(tmp_path)) == 3
    assert _store(tmp_path, catalog).read("c", "1") == _event("c", START + 2)


def test_writer_that_loses_its_tail_opens_a_new_part_without_error(tmp_path, catalog):
    first = _store(tmp_path, catalog)
    segment = first.append(_event("a"))
    second = _store(tmp_path, catalog)
    assert second.append(_event("b", START + 1)) == segment
    # first 的内存尾已过期：它不报错，改续同片或另开新片，已发表的记录都可读。
    first.append(_event("c", START + 2))
    reader = _store(tmp_path, catalog)
    assert [reader.read(k, "1").key for k in ("a", "b", "c")] == ["a", "b", "c"]


@pytest.mark.parametrize("point", ["before_verify", "after_verify"])
def test_writer_whose_tail_is_adopted_while_it_closes_moves_on(tmp_path, catalog, monkeypatch, point):
    # 审查 C（1244a8391）：本入口收尾旧片时另一入口按 _resume 接手了这片；本入口不报错，另开下月新片。
    first = _store(tmp_path, catalog)
    first.append(_event("a"))
    second = _store(tmp_path, catalog)
    fired = []
    real_verify = segment_store._verify_part

    def verify(root, row):
        if fired:
            return real_verify(root, row)
        fired.append(point)
        if point == "before_verify":
            second.append(_event("b", START + 1))
            return real_verify(root, row)
        result = real_verify(root, row)
        second.append(_event("b", START + 1))
        return result

    monkeypatch.setattr(segment_store, "_verify_part", verify)
    first.append(_event("next-month", START + 32 * DAY))
    assert fired == [point]
    reader = _store(tmp_path, catalog)
    assert [reader.read(k, "1").key for k in ("a", "b", "next-month")] == ["a", "b", "next-month"]


def test_two_process_writers_overlap_on_distinct_parts(tmp_path, catalog):
    with subprocess.Popen(_command(tmp_path, "left")) as left, subprocess.Popen(_command(tmp_path, "right")) as right:
        assert left.wait(timeout=25) == right.wait(timeout=25) == 0
    assert len(_files(tmp_path)) == 2
    assert catalog.execute("SELECT count FROM segment_catalog").fetchall() == [(5,), (5,)]
    reader = _store(tmp_path, catalog)
    for name in ("left", "right"):
        for i in range(5):
            assert reader.read(f"{name}-{i}", "1") == _event(f"{name}-{i}")


def test_scaled_heavy_and_light_volume(tmp_path, catalog):
    heavy = _store(tmp_path, catalog, "search_events")
    cap = heavy.policy.cap_bytes // 64
    heavy.policy = replace(heavy.policy, cap_bytes=cap)
    target = 30 * MIB // 64
    frame_bytes = target // 15
    for day in range(30):
        for index in range(15):
            row = _event(f"{day:02}-{index:02}", START + day * DAY + index, payload=b"")
            while (frame_bytes - len(row.encode(heavy.scope, heavy.stream))) % 4:
                row = replace(row, key=row.key + ".")
            n = (frame_bytes - len(row.encode(heavy.scope, heavy.stream))) // 4
            heavy.append(replace(row, payload=b"abc" * n))
    sizes = [p.stat().st_size for p in _files(tmp_path, heavy.stream)]
    assert sum(sizes) == 30 * target and max(sizes) <= cap
    assert len(sizes) == math.ceil(30 * target / cap) == 29
    assert sizes == [cap] * 28 + [2 * frame_bytes]
    light_root = tmp_path / "light"
    light_root.mkdir()
    with closing(sqlite3.connect(light_root / "owner_state.sqlite3")) as light_db:
        initialize_segments(light_db)
        for name, policy in STREAM_POLICIES.items():
            if policy.period != "month":
                continue
            light = _store(light_root, light_db, name)
            light.policy = replace(policy, cap_bytes=policy.cap_bytes // 64)
            for i in range(10):
                light.append(_event(str(i), START + i * DAY))
            assert len(_files(light_root, name)) == 1
    light_count = len(list((light_root / "segments").glob("*/*")))
    print(f"heavy={len(sizes)} bytes={sum(sizes)} cap={cap} light={light_count}")
    assert light_count == sum(1 for policy in STREAM_POLICIES.values() if policy.period == "month")
