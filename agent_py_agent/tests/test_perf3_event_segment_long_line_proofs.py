"""Perf3 #13c/#13d（R2-03/R2-04）：合法事件行长于单拍字节预算时，封存段证明按段身份续读整行后才裁决。

R2-03：256 KiB 单拍、384 KiB 事件全部过期，每拍不超预算且位置单调前进，换新 Store 后按持久游标续读，有限拍内删段；
段身份变化即丢弃续读进度；行仍在保留窗口内的段整段保留且不再每拍重读。R2-04：8 MiB 单拍下段中、段尾各有 9 MiB 合法事件时不隔离、段仍可读，
行离开活表后同一预算删段；真实坏行与残缺段尾仍按原因隔离。全部经 LocalStore.record_event、真实轮转与 prune_events_step。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage.event_segment_proofs import (
    EVENT_SEGMENT_QUARANTINE_DIRNAME,
    EVENT_SEGMENT_VERIFY_KEY,
    read_segment_manifest,
)
from agent_py_agent.agent.local_storage.events import event_segments_dir, iter_event_jsonl_paths
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES

_MIB = 1024 * 1024
_DAY = 86400.0
_START = datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp()


# 函数用途: 固定事件模块的时钟（可前拨），轮转日期与 created_at 不随宿主跨日变化。
@pytest.fixture
def clock(monkeypatch):
    now = [_START]
    monkeypatch.setattr(events_module, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(events_module, "_event_first_day_cache", {})
    return now


# 函数用途: 列出当前封存段（不含活动文件与隔离目录）。
def _sealed(store):
    return [path for path in iter_event_jsonl_paths(store.events_path) if path != store.events_path]


# 函数用途: 读取库内持久化的封存段证明游标。
def _cursor(store):
    with store._connection() as conn:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (EVENT_SEGMENT_VERIFY_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


# 函数用途: 游标指向的已消费字节位置：续读中的长行取已读位置，否则取已证明前缀。
def _position(cursor):
    line = cursor.get("line") or {}
    return line.get("read", cursor["offset"])


# 函数用途: 本库 events 表的行数。
def _rows(store):
    with store._connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


# 函数用途: 隔离目录里的段名。
def _quarantined(store):
    directory = event_segments_dir(store.events_path) / EVENT_SEGMENT_QUARANTINE_DIRNAME
    return sorted(path.name for path in directory.glob("*.jsonl")) if directory.is_dir() else []


# 函数用途: 逐行解析一个段，返回各行的 event_id。
def _ids(path):
    return [json.loads(line)["event_id"] for line in path.read_bytes().splitlines()]


# 函数用途: 推进一拍并检查单拍读量不超预算、无隔离。
def _tick(store, budget, **options):
    result = store.prune_events_step(max_bytes=budget, **options)
    assert result["scanned_bytes"] <= budget, result
    assert result["quarantined_segments"] == 0 and not result["errors"], result
    return result


# R2-03：256 KiB（retention_scan_slice_bytes 支持范围内）读不完一条 384 KiB 事件。
def test_r2_03_expired_segment_of_lines_longer_than_the_slice_is_deleted_and_resumes_after_restart(tmp_path, clock):
    budget = 256 * 1024
    database = tmp_path / "local.db"
    store = LocalStore(database, enable_fts=False)
    payload = {"detail": "p" * (384 * 1024)}
    with store.connection_batch():
        recorded = [store.record_event("audit_detail", payload=payload).event_id for _ in range(174)]
    [segment] = _sealed(store)
    size, sealed_ids = segment.stat().st_size, _ids(segment)
    assert size >= 64 * _MIB and sealed_ids == recorded[:len(sealed_ids)]
    active = store.events_path.read_bytes()
    options = {"before": _START + 120 * _DAY, "age_before": _START + 30 * _DAY}
    bound = 2 * math.ceil(size / budget) + 4
    positions, scanned, restarted = [], 0, None
    # 每拍仍提交 SQLite 游标；同一阶段内复用连接，模拟重启时强制关闭旧连接。
    with ExitStack() as connections:
        connections.enter_context(store.connection_batch())
        for tick in range(bound):
            result = _tick(store, budget, **options)
            scanned += result["scanned_bytes"]
            if not segment.exists():
                break
            cursor = _cursor(store)
            assert cursor is not None, f"tick {tick} left no resumable progress for the unfinished segment"
            positions.append(_position(cursor))
            if restarted is None and tick >= 40 and "read" in (cursor.get("line") or {}):
                restarted = (len(positions), positions[-1])
                connections.close()
                store = LocalStore(database, enable_fts=False)
                connections.enter_context(store.connection_batch())
        else:
            pytest.fail(f"expired segment was not deleted within {bound} ticks")
    assert restarted is not None and positions[restarted[0]] > restarted[1]
    # 每拍都前进；每个字节至多读两遍（行尾残片下拍重读一次），另加首拍的段尾预检。
    assert all(later > earlier for earlier, later in zip(positions, positions[1:])), positions
    assert scanned <= 2 * size + budget
    assert _rows(store) == 0 and _cursor(store) is None and _quarantined(store) == []
    assert store.events_path.read_bytes() == active


# R2-03：续读进度绑定段身份；同一路径的段被改写（mtime 变化）后丢弃已读位置与解析状态，从行首重读。
def test_resumable_line_progress_is_discarded_when_the_segment_identity_changes(tmp_path, clock):
    budget = 256 * 1024
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    # 跨日轮转只读首尾 64 KiB 窗口：首尾用短事件，中间 22 条 384 KiB 事件让活动文件过 8 MiB 封存门槛。
    store.record_event("audit_detail", payload={"n": "head"})
    for _ in range(22):
        store.record_event("audit_detail", payload={"detail": "w" * (384 * 1024)})
    store.record_event("audit_detail", payload={"n": "tail"})
    clock[0] += _DAY
    store.record_event("audit_detail", payload={"n": "next-day"})
    [segment] = _sealed(store)
    head = segment.read_bytes().index(b"\n") + 1
    options = {"before": _START + 120 * _DAY, "age_before": _START + 30 * _DAY}
    _tick(store, budget, **options)
    _tick(store, budget, **options)
    cursor = _cursor(store)
    assert cursor is not None and cursor["offset"] == head, cursor
    assert (cursor.get("line") or {}).get("read") == head + budget, cursor
    info = segment.stat()
    os.utime(segment, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
    _tick(store, budget, **options)
    cursor = _cursor(store)
    # 新身份下从 0 重读：只证到首行、第二行的半行丢弃；沿用旧状态则会读完第二行。
    assert cursor["mtime_ns"] == info.st_mtime_ns + 1 and cursor["offset"] == head and "line" not in cursor, cursor
    assert segment.exists() and _quarantined(store) == []


# R2-03：行仍在保留窗口内（仍在活表中）的段在同一 256 KiB 预算下整段保留，且证明停在活行上不再每拍重读。
def test_r2_03_segment_whose_rows_are_still_retained_is_kept_whole_without_rereading(tmp_path, clock):
    budget = 256 * 1024
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    payload = {"detail": "r" * (384 * 1024)}
    with store.connection_batch():
        for _ in range(174):
            store.record_event("audit_detail", payload=payload)
    [segment] = _sealed(store)
    digest = hashlib.sha256(segment.read_bytes()).hexdigest()
    options = {"before": _START + 60 * _DAY, "age_before": _START - 30 * _DAY}
    results = [_tick(store, budget, **options) for _ in range(6)]
    assert [result["partial"] for result in results[2:]] == [False] * 4, results
    assert [result["scanned_bytes"] for result in results[2:]] == [0] * 4
    assert _rows(store) == 174 and segment.exists()
    assert hashlib.sha256(segment.read_bytes()).hexdigest() == digest and _quarantined(store) == []


# 函数用途: 经公开写口写出 [短行, 9 MiB 合法行, 55 条短行]，再前拨一天由下一次写入真实轮转封存。
def _segment_with_long_middle_line(store, clock, *, corrupt_at: int | None = None):
    first = store.record_event("audit_detail", payload={"n": 0}).event_id
    big = store.record_event("audit_detail", payload={"detail": "q" * (9 * _MIB)}).event_id
    rest = [store.record_event("audit_detail", payload={"n": index}).event_id for index in range(1, 56)]
    if corrupt_at is not None:
        # 轮转前活动文件里这一长行中间落了一个控制字节（封存后 manifest 与磁盘一致，坏在行内容本身）。
        data = store.events_path.read_bytes()
        start = data.index(b"\n") + 1
        with store.events_path.open("r+b") as handle:
            handle.seek(start + corrupt_at)
            handle.write(b"\x00")
    clock[0] += _DAY
    after = store.record_event("audit_detail", payload={"n": "next-day"}).event_id
    [segment] = _sealed(store)
    assert read_segment_manifest(segment) is not None
    return segment, [first, big, *rest], after


# R2-04：生产 8 MiB 车道预算，9 MiB 合法事件位于封存段中间（首尾 manifest 可验证）。
def test_r2_04_nine_mib_line_inside_a_sealed_segment_is_not_quarantined_and_is_deleted_after_rows_leave(
        tmp_path, clock):
    budget = STORAGE_LANE_SLICE_BYTES
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    segment, ids, after = _segment_with_long_middle_line(store, clock)
    digest = hashlib.sha256(segment.read_bytes()).hexdigest()
    total = len(ids) + 1
    # 按条数保留只淘汰最老一行；段内其余 56 个 ID 仍在表中：证明在长行上停下等待，不隔离、不重读。
    results = [_tick(store, budget, before=_START + 10 * _DAY, keep_last=total - 1) for _ in range(8)]
    assert _rows(store) == total - 1 and segment.exists() and _quarantined(store) == []
    assert hashlib.sha256(segment.read_bytes()).hexdigest() == digest and _ids(segment) == ids
    assert [result["scanned_bytes"] for result in results[-3:]] == [0, 0, 0]
    assert segment in iter_event_jsonl_paths(store.events_path)
    # 段内行全部离开活表后，同一预算在有限拍内证毕删段，活动文件不动。
    active = store.events_path.read_bytes()
    for _ in range(2 * math.ceil(segment.stat().st_size / budget) + 4):
        _tick(store, budget, before=_START + 10 * _DAY, keep_last=1)
        if not segment.exists():
            break
    else:
        pytest.fail("proven segment was not deleted")
    assert _rows(store) == 1 and store.events_path.read_bytes() == active and json.loads(active)["event_id"] == after


# R2-04：9 MiB 合法事件位于封存段段尾（超出 manifest 有界读窗，该段只走按龄规则）。
def test_r2_04_nine_mib_tail_line_is_not_quarantined_and_the_age_policy_deletes_the_segment(tmp_path, clock):
    budget = STORAGE_LANE_SLICE_BYTES
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    with store.connection_batch():
        ids = [store.record_event("audit_detail", payload={"detail": "s" * _MIB}).event_id for _ in range(56)]
        ids.append(store.record_event("audit_detail", payload={"detail": "t" * (9 * _MIB)}).event_id)
        store.record_event("audit_detail", payload={"n": "after-rotation"})
    [segment] = _sealed(store)
    assert _ids(segment) == ids and read_segment_manifest(segment) is None
    size = segment.stat().st_size
    options = {"before": _START + 120 * _DAY, "age_before": _START + 30 * _DAY}
    for _ in range(2 * math.ceil(size / budget) + 4):
        _tick(store, budget, **options)
        if not segment.exists():
            break
    else:
        pytest.fail("expired segment with a long tail line was not deleted")
    assert _rows(store) == 0 and _quarantined(store) == []


# 真实损坏仍走原有诊断：长行里的坏字节在续读到它时判为坏行，残缺段尾在读到段末时判出，两者都隔离。
def test_corrupt_long_line_and_torn_tail_are_still_quarantined_with_their_reasons(tmp_path, clock):
    budget = STORAGE_LANE_SLICE_BYTES
    bad_store = LocalStore(tmp_path / "bad" / "local.db", enable_fts=False)
    bad, ids, _after = _segment_with_long_middle_line(bad_store, clock, corrupt_at=budget + 512 * 1024)
    torn_store = LocalStore(tmp_path / "torn" / "local.db", enable_fts=False)
    torn_store.record_event("audit_detail", payload={"n": 0})
    torn_store.record_event("audit_detail", payload={"detail": "u" * (9 * _MIB)})
    torn_store.record_event("audit_detail", payload={"n": 1})
    with torn_store.events_path.open("ab") as handle:
        handle.write(b'{"created_at": 1')
    clock[0] += _DAY
    torn_store.record_event("audit_detail", payload={"n": "next-day"})
    [torn] = _sealed(torn_store)
    assert read_segment_manifest(torn) is not None
    for store, segment, reason in ((bad_store, bad, "invalid event segment line"),
                                   (torn_store, torn, "event segment does not end with a newline")):
        for _ in range(8):
            result = store.prune_events_step(before=_START + 10 * _DAY, keep_last=1, max_bytes=budget)
            assert result["scanned_bytes"] <= budget
            if result["quarantined_segments"]:
                break
        else:
            pytest.fail(f"corrupt segment {segment.name} was not quarantined")
        quarantine = event_segments_dir(store.events_path) / EVENT_SEGMENT_QUARANTINE_DIRNAME
        record = json.loads((quarantine / (segment.name.removesuffix(".jsonl") + ".quarantine.json")).read_text())
        assert not segment.exists() and record["reason"] == reason


# 无库旧工作区走日维护入口：游标原样经 maintenance 回执续传，9 MiB 行跨片续读后按龄删段而不隔离。
def test_db_less_workspace_resumes_a_long_line_through_the_owner_maintenance_cursor(tmp_path):
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "owner")
    policy = home.owner_retention_json
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(json.dumps(MemoryRetentionPolicy(audit_days=90).to_dict()), encoding="utf-8")
    segments = home.owner_home_dir / "workspace" / "runtime" / "workspaces" / "legacy" / "local_store" / "events-daily"
    segments.mkdir(parents=True)
    old = datetime(2026, 6, 25, 12, tzinfo=timezone.utc).timestamp()
    lines = [{"created_at": old, "event_id": "head", "payload": {}},
             {"created_at": old, "event_id": "long", "payload": {"detail": "v" * (9 * _MIB)}},
             {"created_at": old, "event_id": "tail", "payload": {}}]
    segment = segments / "2026-06-25.jsonl"
    segment.write_bytes(b"".join(json.dumps(line, sort_keys=True).encode() + b"\n" for line in lines))
    cursor = None
    for _ in range(6):
        receipt = owner_maintenance._maintain_local_store_events(home, now=_START, cursor=cursor)
        assert receipt["executed"] and receipt.get("quarantined_segments", 0) == 0, receipt
        if not segment.exists():
            break
        cursor = receipt["cursor"]
    else:
        pytest.fail("legacy segment with a long line was not deleted")
    assert not (segments / EVENT_SEGMENT_QUARANTINE_DIRNAME).exists()


_ALPHABET = ["a", "Z", "0", " ", '"', "\\", "/", "\b", "\n", "\t", "\x00", "\x1f", "\x7f", "é", "中", "\U0001F600",
             "\ud800", "{", "}", "[", "]", ":", ","]
_TOKENS = [b"{", b"}", b"[", b"]", b",", b":", b'"', b"\\", b"\\u12", b"\\x", b"-", b"01", b"1.", b"1e+", b"-I",
           b"-Infinity", b"NaN", b"tru", b"\x00", b"\xff", b"\xe4\xb8", b"\xed\xa0\x80", b"1" * 4301,
           b'"event_id"', b'"created_at"', b'"event\\u005fid"']


# 函数用途: 生成带嵌套、转义、非 ASCII、NaN/Infinity、超长整数等的随机 JSON 值。
def _value(rng, depth=0):
    kind = rng.randint(0, 9)
    if depth < 4 and kind < 2:
        return [_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    if depth < 4 and kind < 4:
        return {"".join(rng.choices(_ALPHABET, k=rng.randint(0, 6))): _value(rng, depth + 1)
                for _ in range(rng.randint(0, 4))}
    return rng.choice([rng.randint(-10**6, 10**6), 1.5e-7, 1e300, float("nan"), float("-inf"), True, None,
                       10 ** rng.randint(0, 40), "".join(rng.choices(_ALPHABET, k=rng.randint(0, 12)))])


# 函数用途: 生成一条事件行（可能缺字段、字段类型不符或被随机破坏），不含换行。
def _candidate_line(rng):
    record = {"payload": _value(rng)}
    if rng.random() < 0.8:
        record["event_id"] = rng.choice(["evt-1", "", "é中", 7, None, ["x"]])
    if rng.random() < 0.85:
        record["created_at"] = rng.choice([1764504000.25, "2026-11-30T12:00:00Z", "2026-11-30junk", "bad", True,
                                           float("inf"), {"x": 1}, 10**30])
    data = json.dumps(record, sort_keys=rng.random() < 0.7, ensure_ascii=rng.random() < 0.4).encode(
        "utf-8", "surrogatepass")
    if rng.random() < 0.6:
        data = bytearray(data)
        for _ in range(rng.randint(1, 3)):
            at = rng.randint(0, len(data))
            choice = rng.randint(0, 2)
            if choice == 0 and data:
                data[min(at, len(data) - 1)] = rng.randint(1, 255)
            elif choice == 1:
                data[at:at] = rng.choice(_TOKENS)
            else:
                del data[at:]
        data = bytes(data)
    return data.replace(b"\n", b"")


# 跨拍续读的逐块判定（任意切点、状态经 JSON 往返）与整行 json.loads 判定逐条一致。
def test_resumable_line_check_matches_the_whole_line_parser_at_any_split():
    from agent_py_agent.agent.local_storage import event_segment_proofs as proofs

    rng = random.Random(1330)
    for _ in range(3000):
        data = _candidate_line(rng)
        if json.detect_encoding(data) != "utf-8":
            continue
        try:
            expected = ("ok", *proofs._line_facts(data))
        except proofs.EventSegmentCorrupt as error:
            expected = ("corrupt", str(error))
        scan, index = proofs._LongLineScan(), 0
        try:
            while index < len(data):
                step = rng.choice([1, 2, 3, 7, 64, len(data)])
                scan.feed(data[index:index + step])
                index += step
                state = json.loads(json.dumps(scan.state()))
                scan = proofs._LongLineScan.restore(state)
                assert scan is not None and scan.state() == state
            actual = ("ok", *scan.finish())
        except proofs.EventSegmentCorrupt as error:
            actual = ("corrupt", str(error))
        assert actual == expected, data[:200]
