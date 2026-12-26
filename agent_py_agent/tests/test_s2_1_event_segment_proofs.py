"""S2-1（裁决 1）：封存事件段逐段独立证明后才删除——按龄规则、按量规则（manifest + 同一 DB 身份下全部 ID 已不在表中）、
坏段隔离、按龄上限与 legal hold 否决。"""
from __future__ import annotations

import json
import os
import time

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.local_storage import LocalStore, maintenance
from agent_py_agent.agent.local_storage.event_segment_proofs import (
    EVENT_SEGMENT_FIRST_WINDOW_BYTES,
    EVENT_SEGMENT_QUARANTINE_DIRNAME,
    EVENT_SEGMENT_VERIFY_KEY,
    _first_live_row,
    read_segment_manifest,
    verify_segment_absent,
)
from agent_py_agent.agent.local_storage.events import (
    EVENTS_DB_IDENTITY_KEY,
    event_maintenance_slice,
    event_segment_manifest_path,
    event_segments_dir,
    rotate_event_jsonl_if_due_unlocked,
    write_event_segment_manifest_unlocked,
)
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_maintenance import maintain_owner_local_events_lane
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)

_DAY_SECONDS = 86400.0


def _identity(store):
    with store._connection() as conn:
        return conn.execute("SELECT value FROM metadata WHERE key=?", (EVENTS_DB_IDENTITY_KEY,)).fetchone()[0]


def _meta(store, key):
    with store._connection() as conn:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _line(event_id, created_at, **extra):
    return json.dumps({"event_id": event_id, "created_at": created_at, **extra}).encode() + b"\n"


def _seal(store, name, lines, *, identity=None):
    """在封存目录写一个段，并按轮转同样的方式写 manifest（identity=None 用本库身份，"" 不写）。"""
    directory = event_segments_dir(store.events_path)
    directory.mkdir(parents=True, exist_ok=True)
    segment = directory / name
    segment.write_bytes(b"".join(lines))
    if identity != "":
        write_event_segment_manifest_unlocked(segment, _identity(store) if identity is None else identity)
    return segment


def _insert(store, rows):
    with store._connection() as conn:
        conn.executemany("INSERT INTO events(event_id, event_type, created_at) VALUES(?, 's2-1', ?)", rows)
        conn.commit()


def _delete(store, identifiers):
    with store._connection() as conn:
        conn.executemany("DELETE FROM events WHERE event_id=?", [(item,) for item in identifiers])
        conn.commit()


def _policy(home, **overrides):
    path = home.owner_retention_json
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(MemoryRetentionPolicy(**overrides).to_dict()), encoding="utf-8")


def _request(home, *, now=None, cursor=None, legal_hold=False):
    return StorageLaneRequest(kind="local_events", home=home, now=time.time() if now is None else now,
                              cursor=cursor or {}, budget=StorageLaneBudget(None, None, None), legal_hold=legal_hold,
                              include_global_indexes=False, pressure=None, commit=lambda operation: operation())


def test_identity_is_seeded_once_and_rotation_writes_a_manifest(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    identity = _identity(store)
    assert len(identity) == 32 and store._events_db_identity == identity
    # 重开同一库身份不变；另一个库身份不同。
    assert _identity(LocalStore(tmp_path / "local.db", enable_fts=False)) == identity
    assert _identity(LocalStore(tmp_path / "other.db", enable_fts=False)) != identity
    line = _line("legacy-first", "2020-01-01T00:00:00Z", padding="x" * 1000)
    store.events_path.write_bytes(line * (STORAGE_LANE_SLICE_BYTES // len(line) + 1)
                                  + _line("legacy-last", "2020-01-02T00:00:00Z"))
    event = store.record_event("after-rotation")
    segment = event_segments_dir(store.events_path) / "2020-01-02.jsonl"
    manifest = json.loads(event_segment_manifest_path(segment).read_text(encoding="utf-8"))
    info = segment.stat()
    assert manifest["db_identity"] == identity and manifest["segment"] == segment.name
    assert (manifest["bytes"], manifest["mtime_ns"]) == (info.st_size, info.st_mtime_ns)
    assert (manifest["first_event_id"], manifest["last_event_id"]) == ("legacy-first", "legacy-last")
    assert json.loads(store.events_path.read_text(encoding="utf-8"))["event_id"] == event.event_id
    # 直接调用轮转只 rename，不写 manifest；没有身份时也不写。
    store.events_path.write_bytes(line * (STORAGE_LANE_SLICE_BYTES // len(line) + 1))
    with locked_json_path(store.events_path):
        bare = rotate_event_jsonl_if_due_unlocked(store.events_path)
        write_event_segment_manifest_unlocked(bare, "")
    assert bare is not None and not event_segment_manifest_path(bare).exists()


def test_sample5_with_manifest_keeps_segment_while_earlier_ids_are_live(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    with store._connection() as conn:
        committed = [store._record_event(conn, "s06", f"record-{index}", {"index": index}).event_id
                     for index in range(3)]
        conn.commit()
    with store._connection() as conn:
        store._record_event(conn, "s06", "rolled-back", {})
        conn.rollback()
    directory = event_segments_dir(store.events_path)
    directory.mkdir(parents=True, exist_ok=True)
    segment = directory / "2026-11-20.jsonl"
    os.rename(store.events_path, segment)
    write_event_segment_manifest_unlocked(segment, store._events_db_identity)
    result = maintenance._expire_event_segments(store, 64 * 1024)
    # 段尾是回滚行（表里没有），前面三行仍在表里：旧的"只看段尾"会删掉它。
    assert segment.exists() and result["removed_segments"] == 0
    _delete(store, committed[:2])
    assert maintenance._expire_event_segments(store, 64 * 1024)["removed_segments"] == 0 and segment.exists()
    _delete(store, committed[2:])
    result = maintenance._expire_event_segments(store, 64 * 1024)
    assert result["removed_segments"] == 1 and not segment.exists()
    assert not event_segment_manifest_path(segment).exists() and _meta(store, EVENT_SEGMENT_VERIFY_KEY) is None


def test_count_rule_resumes_by_byte_budget_and_reads_each_proven_line_once(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    lines = [_line(f"e-{index:03d}", now, padding="p" * 200) for index in range(40)]
    segment = _seal(store, "2026-11-20.jsonl", lines)
    _insert(store, [("e-025", now)])
    size = len(lines[0])
    budget = 3 * size + 10
    scanned, steps = 0, 0
    while steps < 40:
        result = maintenance._expire_event_segments(store, budget)
        scanned += result["scanned_bytes"]
        steps += 1
        cursor = json.loads(_meta(store, EVENT_SEGMENT_VERIFY_KEY) or "null")
        if result["complete"]:
            break
    # 每拍证明 3 行（尾部不完整的 10 字节留给下一拍）；第 9 拍读到仍在表中的第 26 行停下：
    #   前 25 行已证明，游标停在活行之前，段保留。
    assert steps == 9 and scanned == 9 * budget
    assert segment.exists() and cursor["offset"] == 25 * size and cursor["lines"] == 25
    _delete(store, ["e-025"])
    total = 0
    for _ in range(40):
        result = maintenance._expire_event_segments(store, budget)
        total += result["scanned_bytes"]
        if result["removed_segments"]:
            break
    assert not segment.exists() and _meta(store, EVENT_SEGMENT_VERIFY_KEY) is None
    # 续读从活行处开始，只读剩下的 15 行（4 拍满预算 + 最后 3 行），已证明的前缀不再重读。
    assert total == 4 * budget + 3 * size


# 封存段一律超过八兆，正好是一拍的读取预算。第一行还在用时曾照样读满八兆，本拍的收尾被记成“预算用尽”，
#   这个人的维护于是一圈接一圈永远做不完；旧代码在这里八拍都不报完成。
def test_lane_finishes_while_a_full_size_segment_is_still_live(tmp_path):
    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    now = time.time()
    line = len(_line("e-00000", now, padding="p" * 1000))
    lines = [_line(f"e-{index:05d}", now, padding="p" * 1000) for index in range(STORAGE_LANE_SLICE_BYTES // line + 1)]
    segment = _seal(store, "2026-11-20.jsonl", lines)
    _insert(store, [("e-00000", now)])
    assert segment.stat().st_size > STORAGE_LANE_SLICE_BYTES
    cursor, read, beats = {}, 0, 0
    for _ in range(8):
        result = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now, cursor=cursor)))
        cursor, read, beats = result["cursor"], read + result["bytes"], beats + 1
        if result["complete"]:
            break
    assert result["complete"] and not result["errors"] and segment.exists()
    assert read <= beats * EVENT_SEGMENT_FIRST_WINDOW_BYTES
    # 整段都不在用了：照旧几拍之内读完删除，窗口翻倍不多读一行。
    _delete(store, ["e-00000"])
    total = 0
    for _ in range(8):
        report = maintenance._expire_event_segments(store, STORAGE_LANE_SLICE_BYTES)
        total += report["scanned_bytes"]
        if report["removed_segments"]:
            break
    assert not segment.exists() and total <= sum(map(len, lines)) + 16 * line


def test_first_live_row_is_found_without_looking_up_the_rest(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    names = [f"e-{index:04d}" for index in range(2000)]
    _insert(store, [(names[0], 1.0), (names[1999], 1.0)])
    looked = []
    with store._connection() as conn:
        conn.set_trace_callback(looked.append)
        assert _first_live_row(conn, names) == 0
        assert [text.count("'") // 2 for text in looked] == [1]
        assert _first_live_row(conn, names[1:]) == 1998
        assert _first_live_row(conn, names[1:1999]) is None
        conn.set_trace_callback(None)


# 一拍到期就停在窗口之间，已证明的前缀照样留给下一拍。
def test_proof_stops_between_windows_when_the_beat_is_over(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    lines = [_line(f"e-{index:04d}", now, padding="p" * 1000) for index in range(400)]
    segment = _seal(store, "2026-11-20.jsonl", lines)
    manifest = read_segment_manifest(segment)
    with store._connection() as conn, event_maintenance_slice(time.monotonic() - 1):
        state, cursor, read = verify_segment_absent(
            conn, segment, manifest, _identity(store), None, STORAGE_LANE_SLICE_BYTES)
    assert state == "partial" and read == EVENT_SEGMENT_FIRST_WINDOW_BYTES
    assert 0 < cursor["offset"] <= read and cursor["lines"] == cursor["offset"] // len(lines[0])
    with store._connection() as conn:
        state, cursor, read = verify_segment_absent(
            conn, segment, manifest, _identity(store), cursor, STORAGE_LANE_SLICE_BYTES)
    assert state == "absent" and cursor["lines"] == len(lines)


def test_missing_or_foreign_identity_manifest_is_age_only_and_does_not_block_later_segments(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    legacy = _seal(store, "2026-11-18.jsonl", [_line("gone-a", now)], identity="")
    foreign = _seal(store, "2026-11-19.jsonl", [_line("gone-b", now)], identity="0" * 32)
    provable = _seal(store, "2026-11-20.jsonl", [_line("gone-c", now)])
    result = maintenance._expire_event_segments(store, 64 * 1024)
    assert legacy.exists() and foreign.exists() and not provable.exists()
    assert result["removed_segments"] == 1 and result["complete"] and not result["errors"]


def test_file_changed_after_rotation_falls_back_to_age_only(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    appended = _seal(store, "2026-11-19.jsonl", [_line("gone-a", now)])
    with appended.open("ab") as handle:
        handle.write(_line("appended-later", now))
    # 中间一行被原地改写：首尾 event_id 与字节数都没变，只有 mtime 能说明这已不是封存时的那份文件。
    rewritten = _seal(store, "2026-11-20.jsonl", [_line("gone-b", now), _line("gone-c", now), _line("gone-d", now)])
    info = rewritten.stat()
    with rewritten.open("r+b") as handle:
        handle.seek(len(_line("gone-b", now)))
        handle.write(_line("gone-x", now))
    os.utime(rewritten, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
    assert rewritten.stat().st_size == info.st_size
    assert maintenance._expire_event_segments(store, 64 * 1024)["removed_segments"] == 0
    assert appended.exists() and rewritten.exists()


def test_corrupt_segment_is_quarantined_and_later_segments_still_expire(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.mktime((2026, 12, 10, 12, 0, 0, 0, 0, 0))
    bad = _seal(store, "2026-11-19.jsonl", [_line("gone-a", now), b"{broken\n", _line("gone-b", now)])
    good = _seal(store, "2026-11-20.jsonl", [_line("gone-c", now)])
    result = maintenance._expire_event_segments(store, 64 * 1024)
    quarantine = event_segments_dir(store.events_path) / EVENT_SEGMENT_QUARANTINE_DIRNAME
    assert not bad.exists() and not good.exists() and result["quarantined_segments"] == 1
    assert (quarantine / bad.name).exists() and event_segment_manifest_path(quarantine / bad.name).exists()
    record = json.loads((quarantine / "2026-11-19.quarantine.json").read_text(encoding="utf-8"))
    assert record["segment"] == bad.name and record["reason"] == "invalid event segment line"
    assert {"code": "event_segment_quarantined", "path": bad.name} in result["errors"]
    # 隔离段只按龄删除：未到期不删，到期（段名日期 + 一天余量早于保留期）连同 manifest 与记录一起删。
    assert maintenance._expire_event_segments(store, 64 * 1024, age_before=now - 30 * _DAY_SECONDS)[
        "removed_segments"] == 0
    result = maintenance._expire_event_segments(store, 64 * 1024, age_before=time.mktime((2026, 11, 22, 0, 0, 0, 0, 0, 0)))
    assert result["removed_segments"] == 1 and result["expired_by_age"] == 1
    assert not any(quarantine.iterdir())


def test_age_rule_needs_old_name_and_old_tail_and_ignores_sql(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    old = time.mktime((2020, 1, 1, 12, 0, 0, 0, 0, 0))
    expired = _seal(store, "2020-01-01.jsonl", [_line("still-live", old)])
    _insert(store, [("still-live", old)])
    recent_tail = _seal(store, "2020-01-02.jsonl", [_line("odd-clock", time.time())], identity="")
    cutoff = time.time() - 90 * _DAY_SECONDS
    result = maintenance._expire_event_segments(store, 64 * 1024, age_before=cutoff)
    # 按龄删除不依赖 SQL：表里仍有这一行也删；段尾 created_at 未过期的段不按龄删。
    assert not expired.exists() and recent_tail.exists() and result["expired_by_age"] == 1


def test_sql_age_cap_shares_the_seq_prefix_and_stops_at_the_first_newer_row(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    _insert(store, [("old-0", 10.0), ("old-1", 20.0), ("new-2", now), ("old-3", 30.0)])
    with store._connection() as conn:
        # 没有按龄上限时，四行都在两万条保护窗口内。
        assert maintenance._select_prunable_event_ids(conn, now + 60, 20_000, 5000) == set()
        assert maintenance._select_prunable_event_ids(conn, now + 60, 20_000, 5000, now - 60) == {"old-0", "old-1"}
        assert maintenance._select_prunable_event_ids(conn, now + 60, 20_000, 1, now - 60) == {"old-0"}


def test_lane_applies_audit_days_and_legal_hold_vetoes_every_delete(tmp_path):
    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    now = time.time()
    old = now - 200 * _DAY_SECONDS
    _insert(store, [(f"aged-{index}", old) for index in range(3)] + [("fresh", now)])
    segment = _seal(store, "2020-01-01.jsonl", [_line("aged-x", "2020-01-01T00:00:00Z")], identity="")
    _policy(home, audit_days=90, legal_hold=True)
    held = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now)))
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 4
    assert held["deferred_reason"] == "legal_hold" and segment.exists()
    _policy(home, audit_days=90)
    cursor = {}
    for _ in range(8):
        result = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now, cursor=cursor)))
        cursor = result["cursor"]
        if result["complete"]:
            break
    with store._connection() as conn:
        assert [row[0] for row in conn.execute("SELECT event_id FROM events")] == ["fresh"]
    assert not segment.exists()


def test_lane_without_a_readable_policy_keeps_count_only_retention(tmp_path):
    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    _insert(store, [("ancient", 1.0)])
    segment = _seal(store, "2020-01-01.jsonl", [_line("ancient-x", "2020-01-01T00:00:00Z")], identity="")
    result = validate_lane_receipt(maintain_owner_local_events_lane(_request(home)))
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    assert segment.exists() and not result["errors"]


# 双轨审查 D-P1-7：常规封存段删空后只剩到期的隔离段，预检也要唤起执行步骤；否则隔离段永远不会按龄删除。
def test_lane_expires_quarantined_segments_after_regular_segments_drain(tmp_path):
    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    created = time.mktime((2026, 11, 19, 12, 0, 0, 0, 0, 0))
    # manifest 取首尾两行，坏行放在中间才会走按量证明并被隔离。
    bad = _seal(store, "2026-11-19.jsonl", [_line("gone-a", created), b"{broken\n", _line("gone-b", created)])
    assert maintenance._expire_event_segments(store, 64 * 1024)["quarantined_segments"] == 1
    quarantine = event_segments_dir(store.events_path) / EVENT_SEGMENT_QUARANTINE_DIRNAME
    assert not bad.exists() and (quarantine / bad.name).exists()
    assert (quarantine / "2026-11-19.quarantine.json").exists()
    _policy(home, audit_days=90)
    now = created + 93 * _DAY_SECONDS
    cursor = {}
    for _ in range(8):
        result = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now, cursor=cursor)))
        cursor = result["cursor"]
        if result["complete"]:
            break
    assert result["complete"] and not result["errors"]
    # 段、manifest 与隔离记录一起按龄删除。
    assert not any(quarantine.iterdir())


# 双轨审查 D-P1-1：本库事件不带任务身份；策略里有按任务 legal hold 时，存储通道与日维护入口都整条不删（行与封存段）。
def test_task_hold_vetoes_local_events_deletion_on_every_entry(tmp_path):
    from agent_py_agent.agent.user_space.owner_maintenance import _maintain_local_store_events

    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    now = time.time()
    old = now - 200 * _DAY_SECONDS
    _insert(store, [(f"aged-{index}", old) for index in range(3)] + [("fresh", now)])
    aged = _seal(store, "2020-01-01.jsonl", [_line("aged-x", "2020-01-01T00:00:00Z")], identity="")
    proven = _seal(store, "2026-11-20.jsonl", [_line("gone-a", now), _line("gone-b", now)])
    _policy(home, audit_days=90, legal_hold_task_ids=("task-held",))
    held = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now)))
    assert held["complete"] and held["deferred_reason"] == "legal_hold_task"
    assert _maintain_local_store_events(home, now=now) == {"executed": False, "reason": "legal_hold_task"}
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 4
    assert aged.exists() and proven.exists()
    # 解除按任务 hold 后同一份数据照常删除：否决不是过度阻塞。
    _policy(home, audit_days=90)
    assert _maintain_local_store_events(home, now=now)["executed"] and not proven.exists()
    cursor = {}
    for _ in range(8):
        result = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now, cursor=cursor)))
        cursor = result["cursor"]
        if result["complete"]:
            break
    with store._connection() as conn:
        assert [row[0] for row in conn.execute("SELECT event_id FROM events")] == ["fresh"]
    assert not aged.exists()


# 双轨审查 D-P1-1：策略文件在但读不出时 legal hold 不可知，两条入口都不删（含按量证明）；文件不存在时按条数保留照旧。
def test_unreadable_policy_vetoes_local_events_deletion_but_a_missing_one_does_not(tmp_path):
    from agent_py_agent.agent.user_space.owner_maintenance import _maintain_local_store_events

    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db", enable_fts=False)
    now = time.time()
    proven = _seal(store, "2026-11-20.jsonl", [_line("gone-a", now), _line("gone-b", now)])
    home.owner_retention_json.parent.mkdir(parents=True, exist_ok=True)
    home.owner_retention_json.write_text("{broken", encoding="utf-8")
    refused = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now)))
    assert not refused["complete"] and refused["deferred_reason"] == "retention_not_safe"
    assert _maintain_local_store_events(home, now=now) == {"executed": False, "reason": "retention_not_safe"}
    assert proven.exists()
    home.owner_retention_json.unlink()
    result = validate_lane_receipt(maintain_owner_local_events_lane(_request(home, now=now)))
    assert result.get("deferred_reason") != "retention_not_safe" and not proven.exists()
