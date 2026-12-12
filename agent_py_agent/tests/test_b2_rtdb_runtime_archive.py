"""B2 rtdb（A02）：runtime 域无损冷档一步、清单续点读取、迁移开启时的热行处理与有界页回收事实。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from collections import Counter
from contextlib import closing

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import runtime_archive as archive
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

COLUMNS = archive._COLUMNS
NEVER = lambda: False  # noqa: E731
DAY = 86400.0


@pytest.fixture
def owner(tmp_path):
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    RuntimeRepository(home.owner_home_dir / "runtime.db")
    conn = sqlite3.connect(home.owner_home_dir / "runtime.db")
    task_columns = {row[1]: "" for row in conn.execute("PRAGMA table_info(tasks)") if row[3] and row[4] is None}
    task_columns.update(task_id="task", owner_id=home.owner_id, thread_id="")
    conn.execute(f"INSERT INTO tasks({','.join(task_columns)}) VALUES({','.join('?' * len(task_columns))})",
                 tuple(task_columns.values()))
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr','task','done',1,2)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at) "
                 "VALUES('run','tr','done','attempt-run',1,2)")
    conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                 "VALUES('attempt-run','run',1,'done',1,2)")
    conn.commit()
    try:
        yield home, conn
    finally:
        conn.close()


def _tool(conn, index, *, status="SUCCEEDED", settled=None, created=None, outcome=None, run="run"):
    created = 1_700_000_000.0 + index * DAY if created is None else created
    outcome = json.dumps({"schema": "managed_operation.v1", "args_hash": f"h{index}", "result": {
        "ok": True, "output": f"输出 {index} " * 40, "effect_outcome": "confirmed"}}, ensure_ascii=False) \
        if outcome is None else outcome
    conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                 "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
                 "outcome_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (f"op-{index:04d}", run, f"attempt-{run}", 1, index + 1, "shell", "", status, created,
                  created + 1 if settled is None else settled, outcome, created, created + 2))


def _externalized(conn, home, index):
    """与结算路径同形：正文外置成 blob，行里只留回执，引用行同时登记。"""
    result = {"ok": True, "output": "大正文" * 3000, "result_envelope": {"exit": 0}, "effect_outcome": "confirmed"}
    slim, blob = blobs.externalize_tool_result(result)
    blobs.write_tool_result_blob(home.owner_home_dir, blob)
    _tool(conn, index, outcome=json.dumps({"schema": "managed_operation.v1", "result": slim}, ensure_ascii=False))
    blobs.commit_tool_result_blob(conn, home.owner_home_dir, f"op-{index:04d}", blob, shard_locked=True)
    return blob


def _source(conn):
    conn.row_factory = sqlite3.Row
    try:
        return {row["operation_id"]: dict(row) for row in conn.execute(f"SELECT {','.join(COLUMNS)} FROM tool_operations")}
    finally:
        conn.row_factory = None


def _slice(home, state, **limits):
    """按主控合同推进一片：域状态原样回传给下一片。"""
    receipt = archive.advance_runtime_archive_slice(
        home.owner_home_dir, state=state, max_rows=limits.get("max_rows", 1000),
        max_bytes=limits.get("max_bytes", 1 << 30), deadline=time.monotonic() + 60, should_yield=NEVER)
    assert receipt["error"] is None
    return receipt, {key: receipt[key] for key in ("source_generation", "snapshot_end", "source_highwater",
                                                   "domain_state")}


def _drain(home, state=None, **limits):
    state, receipts = dict(state or {}), []
    for _ in range(50):
        receipt, state = _slice(home, state, **limits)
        receipts.append(receipt)
        if receipt["complete"]:
            return state, receipts
    raise AssertionError("archive did not complete")


def _lines(home, receipts):
    lines = []
    for receipt in receipts:
        for segment in receipt["new_segments"]:
            path = home.owner_home_dir / segment["relative_path"]
            data = path.read_bytes()
            assert hashlib.sha256(data).hexdigest() == segment["sha256"] and len(data) == segment["bytes"]
            parts = path.relative_to(home.owner_home_dir).parts
            assert any(re.fullmatch(r"\d{4}-\d\d", part) for part in parts) and segment["period"] in parts
            records = [json.loads(raw) for raw in data.splitlines()]
            assert len(records) == segment["rows"]
            assert [r["source_offset"] for r in records][::len(records) - 1 or 1] in (
                [segment["first_offset"], segment["end_offset"]], [segment["first_offset"]])
            lines.extend(records)
    return lines


def test_archive_is_lossless_resumable_and_carries_blob_bodies(owner):
    home, conn = owner
    for index in range(7):
        _tool(conn, index, created=1_700_000_000.0 + index * 20 * DAY)
    blob = _externalized(conn, home, 7)
    conn.commit()
    source = _source(conn)
    state, receipts = _drain(home, max_rows=3)
    # 每片不超过 3 行，续点单调；最后一片封存完整个快照。
    assert [r["rows"] for r in receipts] == [3, 3, 2] and receipts[-1]["complete"]
    assert [r["source_highwater"] for r in receipts] == sorted({r["source_highwater"] for r in receipts})
    lines = _lines(home, receipts)
    assert {line["payload"]["operation_id"]: line["payload"] for line in lines} == source
    assert len(lines) == len(source)
    carried = [line for line in lines if "result_blob" in line]
    assert len(carried) == 1 and carried[0]["result_blob"] == {"ref": blob.ref, "text": blob.data.decode("utf-8")}
    # 行按插入月份分段。
    assert len({segment["period"] for r in receipts for segment in r["new_segments"]}) > 1
    # 热库一字未改。
    assert _source(conn) == source


def test_catch_up_after_append_generation_change_and_yield(owner):
    home, conn = owner
    for index in range(3):
        _tool(conn, index)
    conn.commit()
    state, first = _drain(home)
    assert state["source_highwater"] == state["snapshot_end"] == 3
    _tool(conn, 3)
    conn.commit()
    state, second = _drain(home, state)
    assert [line["payload"]["operation_id"] for line in _lines(home, second)] == ["op-0003"]
    assert state["snapshot_end"] == state["source_highwater"] == 4
    yielded = archive.advance_runtime_archive_slice(home.owner_home_dir, state=state, max_rows=10, max_bytes=1 << 20,
                                                    deadline=time.monotonic() + 60, should_yield=lambda: True)
    assert yielded["source_highwater"] == 4 and yielded["rows"] == 0 and yielded["new_segments"] == []
    _tool(conn, 4)
    conn.commit()
    yielded = archive.advance_runtime_archive_slice(home.owner_home_dir, state=state, max_rows=10, max_bytes=1 << 20,
                                                    deadline=time.monotonic() + 60, should_yield=lambda: True)
    assert yielded["yielded"] and yielded["rows"] == 0 and not yielded["complete"]
    # 换物理代（同名替换成新文件）：从 0 重开，旧续点不沿用。
    conn.close()
    db = home.owner_home_dir / "runtime.db"
    shutil.copyfile(db, home.owner_home_dir / "runtime.db.copy")
    os.replace(home.owner_home_dir / "runtime.db.copy", db)
    for suffix in ("-wal", "-shm"):
        (home.owner_home_dir / f"runtime.db{suffix}").unlink(missing_ok=True)
    fresh = archive.advance_runtime_archive_slice(home.owner_home_dir, state=state, max_rows=10, max_bytes=1 << 20,
                                                  deadline=time.monotonic() + 60, should_yield=NEVER)
    assert fresh["source_generation"] != state["source_generation"]
    assert fresh["rows"] == 5 and fresh["source_highwater"] == fresh["snapshot_end"] == 5 and fresh["complete"]


def test_unsettled_rows_are_passed_and_recorded_up_to_the_configured_cap(owner, monkeypatch):
    home, conn = owner
    _tool(conn, 0)
    _tool(conn, 1, status="EXECUTING", settled=0.0)
    _tool(conn, 2, status="FAILED", outcome=json.dumps({"result": {"effect_outcome": "unknown"}}))
    _tool(conn, 3, status="EXECUTING", settled=0.0)
    _tool(conn, 4)
    conn.commit()
    spent = archive.advance_runtime_archive_slice(home.owner_home_dir, state={}, max_rows=10, max_bytes=1 << 20,
                                                  deadline=time.monotonic() - 1, should_yield=NEVER)
    assert spent["rows"] == 0 and not spent["complete"] and spent["domain_state"] == {"pending_rowids": []}
    # 主控还没回传过域状态：续点停在第一条未定行之前（只认续点的旧口径），并开始回传空的待补表。
    first, state = _slice(home, {})
    assert first["rows"] == 1 and first["source_highwater"] == 1 and not first["complete"]
    assert state["domain_state"] == {"pending_rowids": []}
    real = archive.default_config_int
    monkeypatch.setattr(archive, "default_config_int",
                        lambda key, **kw: 2 if key == "retention_scan_slice_entries" else real(key, **kw))
    # 回传之后：未定行不进冷档，续点越过它们并记进待补表；表满（上限取 retention_scan_slice_entries）就停在下一条之前。
    second, state = _slice(home, state)
    assert second["rows"] == 0 and second["new_segments"] == [] and second["source_highwater"] == 3
    assert state["domain_state"] == {"pending_rowids": [2, 3]} and not second["complete"]
    conn.execute("UPDATE tool_operations SET status='SUCCEEDED', settled_at=5 WHERE operation_id='op-0001'")
    conn.execute("UPDATE tool_operations SET outcome_json='{\"result\":{\"effect_outcome\":\"confirmed\"}}' "
                 "WHERE operation_id='op-0002'")
    conn.commit()
    # 先复查待补表：结算了的补封存并移出；再沿续点推进，新的未定行进表。
    third, state = _slice(home, state)
    assert third["rows"] == 3 and third["source_highwater"] == 5 and state["domain_state"] == {"pending_rowids": [4]}
    assert not third["complete"]
    lines = _lines(home, [first, third])
    assert Counter(line["payload"]["operation_id"] for line in lines) == Counter(
        ["op-0000", "op-0001", "op-0002", "op-0004"])
    source = _source(conn)
    assert all(line["payload"] == source[line["payload"]["operation_id"]] for line in lines)
    conn.execute("DELETE FROM tool_operations WHERE operation_id='op-0003'")
    conn.commit()
    # 待补行已不在热库：没有可封存的内容，移出待补表。
    last, state = _slice(home, state)
    assert last["rows"] == 0 and state["domain_state"] == {"pending_rowids": []} and last["complete"]
    bad = archive.advance_runtime_archive_slice(home.owner_home_dir, state={**state, "domain_state": {
        "pending_rowids": ["4"]}}, max_rows=10, max_bytes=1 << 20, deadline=time.monotonic() + 60, should_yield=NEVER)
    assert bad["error"]["code"] == "RUNTIME_ARCHIVE_STATE_INVALID" and bad["rows"] == 0


def _manifest(home, domain):
    path = home.owner_home_dir / "data" / "storage-migration" / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": "storage_migration.v1", "domains": {"runtime": domain}}), encoding="utf-8")
    return path


def test_sealed_coverage_reader_is_fail_closed(owner):
    home, _ = owner
    coverage = archive.runtime_archive_sealed_coverage
    assert coverage(home.owner_home_dir) is None
    generation = archive.runtime_archive_generation(home.owner_home_dir)
    path = _manifest(home, {"source_generation": generation, "source_highwater": 7})
    assert coverage(home.owner_home_dir) == (7, frozenset())
    _manifest(home, {"source_generation": generation, "source_highwater": 7, "domain_state": {
        "pending_rowids": [3, 5]}})
    assert coverage(home.owner_home_dir) == (7, frozenset({3, 5}))
    for domain_state in ({}, [3], {"pending_rowids": [True]}, {"pending_rowids": [0]}, {"pending_rowids": "3"}):
        _manifest(home, {"source_generation": generation, "source_highwater": 7, "domain_state": domain_state})
        assert coverage(home.owner_home_dir) == (0, frozenset())
    _manifest(home, {"source_generation": "runtime.db:0:0", "source_highwater": 7})
    assert coverage(home.owner_home_dir) == (0, frozenset())
    _manifest(home, {"source_generation": generation, "source_highwater": "7"})
    assert coverage(home.owner_home_dir) == (0, frozenset())
    path.write_text(json.dumps({"domains": {"runtime": {"source_generation": generation, "source_highwater": 7}}}),
                    encoding="utf-8")
    assert coverage(home.owner_home_dir) == (0, frozenset())
    path.write_text("{", encoding="utf-8")
    assert coverage(home.owner_home_dir) == (0, frozenset())


def test_active_migration_never_thins_in_place_and_deletes_only_archived_rows(owner):
    home, conn = owner
    for index in range(12):
        _tool(conn, index, created=1_000.0 + index)
    conn.commit()
    source = _source(conn)
    state, _ = _drain(home, max_rows=5)
    _manifest(home, {"source_generation": state["source_generation"], "source_highwater": 6})
    now = 400 * DAY
    for _ in range(12):
        retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, now, {}, StorageLaneBudget(None, None, None), False, False, None, None))
    after = _source(conn)
    # 不论删没删，留在热库里的行一字未改（没有原地瘦身）；只有续点之下的行可能被删，表尾永远保留。
    assert all(after[identity] == source[identity] for identity in after)
    deleted = sorted(set(source) - set(after))
    assert deleted and all(int(identity[3:]) < 6 for identity in deleted)
    assert {f"op-{index:04d}" for index in range(6, 12)} <= set(after)


def test_page_reclaim_facts_are_bounded_by_the_configured_limit(owner):
    home, conn = owner
    for index in range(40):
        _tool(conn, index, outcome=json.dumps({"result": {"output": "x" * 60_000}}))
    conn.commit()
    conn.execute("DELETE FROM tool_operations")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    config = type("Config", (), {"retention_scan_slice_bytes": 64 * 4096})()
    facts = archive.reclaim_runtime_pages_slice(home.owner_home_dir, config=config)
    assert facts["auto_vacuum"] == 2 and facts["configured_page_limit"] == 64
    assert facts["eligible_freelist_before"] > 64 and 0 < facts["pages_released"] <= facts["maximum_slice_pages"] <= 64
    with closing(sqlite3.connect(home.owner_home_dir / "runtime.db")) as other:
        assert other.execute("PRAGMA freelist_count").fetchone()[0] == facts["eligible_freelist_before"] - facts[
            "pages_released"]


def test_unreadable_body_blocks_the_row_until_a_verified_copy_is_sealed(owner, monkeypatch):
    home, conn = owner
    _tool(conn, 0, created=1_000.0)
    blob = _externalized(conn, home, 1)
    conn.execute("UPDATE tool_operations SET created_at=1001, settled_at=1002 WHERE operation_id='op-0001'")
    _tool(conn, 2, created=1_002.0)
    conn.commit()
    source, refs = _source(conn), dict(conn.execute("SELECT operation_id,blob_ref FROM tool_operation_result_blobs"))
    real_read, failures = archive.read_tool_result_body, []

    def flaky_read(root, digest):
        if digest == blob.digest and not failures:
            failures.append(digest)
            raise OSError(errno.EIO, "injected EIO")
        return real_read(root, digest)

    monkeypatch.setattr(archive, "read_tool_result_body", flaky_read)
    run = lambda state: archive.advance_runtime_archive_slice(  # noqa: E731
        home.owner_home_dir, state=state, max_rows=10, max_bytes=1 << 20, deadline=time.monotonic() + 60,
        should_yield=NEVER)
    first = run({})
    # 已有进展：先交付 op-0000，续点停在外置行之前，不报错也不完整。
    assert first["error"] is None and first["rows"] == 1 and first["source_highwater"] == 1 and not first["complete"]
    state = {key: first[key] for key in ("source_generation", "snapshot_end", "source_highwater")}
    failures.clear()
    blocked = run(state)
    assert blocked["error"]["code"] == "RUNTIME_ARCHIVE_RESULT_BODY_UNAVAILABLE" and "op-0001" in blocked["error"]["message"]
    assert blocked["rows"] == 0 and blocked["new_segments"] == [] and blocked["source_highwater"] == 1
    assert not blocked["complete"] and "page_reclaim" not in blocked
    # 原行、引用和正文文件都还在。
    assert _source(conn) == source and dict(conn.execute(
        "SELECT operation_id,blob_ref FROM tool_operation_result_blobs")) == refs
    assert blobs.read_tool_result_body(home.owner_home_dir, blob.digest) == blob.data
    retried = run(state)
    assert retried["error"] is None and retried["rows"] == 2 and retried["complete"]
    lines = _lines(home, [first, retried])
    carried = next(line for line in lines if line["payload"]["operation_id"] == "op-0001")["result_blob"]
    assert hashlib.sha256(carried["text"].encode("utf-8")).hexdigest() == blob.digest
    # 发布已校验续点后，常规保留通道删除热行并撤掉引用；冷档仍带着完整正文。
    state = {key: retried[key] for key in ("source_generation", "snapshot_end", "source_highwater")}
    _manifest(home, {"source_generation": state["source_generation"], "source_highwater": state["source_highwater"]})
    for _ in range(8):
        retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, 400 * DAY, {}, StorageLaneBudget(None, None, None), False, False, None, None))
    remaining = _source(conn)
    assert "op-0001" not in remaining and remaining["op-0002"] == source["op-0002"]
    assert conn.execute("SELECT count(*) FROM tool_operation_result_blobs").fetchone()[0] == 0


def test_corrupt_body_is_an_error_but_a_vanished_file_is_recorded_missing(owner):
    home, conn = owner
    blob = _externalized(conn, home, 0)
    _tool(conn, 1)
    conn.commit()
    assert blobs.unpack_segments_to_legacy(home.owner_home_dir)["restored"] == 1
    root = blobs.tool_result_blob_root(home.owner_home_dir)
    (segment,) = (root / "segments").glob("*.pack")
    segment.unlink()
    (root / "segments" / "index.sqlite3").unlink()
    path = root / blob.digest[:2] / (blob.digest + ".json")
    path.write_bytes(b"{}")
    corrupt = archive.advance_runtime_archive_slice(home.owner_home_dir, state={}, max_rows=10, max_bytes=1 << 20,
                                                    deadline=time.monotonic() + 60, should_yield=NEVER)
    assert corrupt["error"]["code"] == "RUNTIME_ARCHIVE_RESULT_BODY_UNAVAILABLE" and corrupt["rows"] == 0
    path.unlink()
    gone = archive.advance_runtime_archive_slice(home.owner_home_dir, state={}, max_rows=10, max_bytes=1 << 20,
                                                 deadline=time.monotonic() + 60, should_yield=NEVER)
    assert gone["error"] is None and gone["rows"] == 2
    assert _lines(home, [gone])[0]["result_blob"] == {"ref": blob.ref, "missing": True}


@pytest.mark.parametrize(("budget_percent", "kept"), [(25, True), (0, False)])
def test_enabled_migration_keeps_rows_intact_until_the_owner_manifest_exists(owner, budget_percent, kept):
    from types import SimpleNamespace

    home, conn = owner
    for index in range(12):
        _tool(conn, index, created=1_000.0 + index)
    conn.commit()
    source = _source(conn)
    config = SimpleNamespace(storage_migration_cpu_budget_percent=budget_percent)
    for _ in range(12):
        retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, 400 * DAY, {}, StorageLaneBudget(None, None, None), False, False, None, None,
            config=config))
    # 迁移开启而清单未建：一行不删、一字不改；迁移关闭(0)时沿用原 TTL 行为。
    assert (_source(conn) == source) is kept


def _lane_passes(home, now, passes=8):
    for _ in range(passes):
        retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, now, {}, StorageLaneBudget(None, None, None), False, False, None, None))


def test_unsettled_row_in_the_middle_no_longer_holds_retention_behind_it(owner):
    """Fable B2-RUNTIME-02：40 条到期操作里第 3 条停在 UNKNOWN（所属 run 早已结束），迁移开启。"""
    home, conn = owner
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                 "VALUES('tr2','task','failed',1,2)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at) "
                 "VALUES('run2','tr2','failed','attempt-run2',1,2)")
    conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                 "VALUES('attempt-run2','run2',1,'failed',1,2)")
    for index in range(1, 41):
        if index == 3:
            _tool(conn, index, status="UNKNOWN", settled=0.0, created=1_000.0 + index, run="run2")
        else:
            _tool(conn, index, created=1_000.0 + index)
    conn.commit()
    source = _source(conn)
    first, state = _slice(home, {})
    second, state = _slice(home, state)
    idle, state = _slice(home, state)
    assert (first["rows"], first["source_highwater"]) == (2, 2)
    assert (second["rows"], second["source_highwater"], idle["rows"], idle["source_highwater"]) == (37, 40, 0, 40)
    assert state["domain_state"] == {"pending_rowids": [3]} and not idle["complete"] and idle["error"] is None
    _manifest(home, {**state, "sealed_segments": []})
    _lane_passes(home, 400 * DAY)
    # 其后的到期行照常封存并移出热库；未定行与表尾留在热库，一字未改。
    assert sorted(_source(conn)) == ["op-0003", "op-0040"]
    assert _source(conn)["op-0003"] == source["op-0003"]
    conn.execute("UPDATE tool_operations SET status='SUCCEEDED', settled_at=2000 WHERE operation_id='op-0003'")
    conn.commit()
    settled = _source(conn)["op-0003"]
    late, state = _slice(home, state)
    assert late["rows"] == 1 and late["complete"] and state["domain_state"] == {"pending_rowids": []}
    _manifest(home, {**state, "sealed_segments": []})
    _lane_passes(home, 400 * DAY)
    assert sorted(_source(conn)) == ["op-0040"]
    # 冷热合起来每个操作恰好一份原内容：没有重复、没有冲突版本。
    lines = _lines(home, [first, second, idle, late])
    counts = Counter(line["payload"]["operation_id"] for line in lines)
    assert set(counts) == set(source) and set(counts.values()) == {1}
    expected = {**source, "op-0003": settled}
    assert all(line["payload"] == expected[line["payload"]["operation_id"]] for line in lines)


@pytest.mark.parametrize("period, bucket", [("day", "2023-11-14"), ("week", "2023-11-13")])
def test_runtime_migration_configured_calendar_and_size_rotation(owner, monkeypatch, period, bucket):
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space import storage_migration

    home, conn = owner
    for index in range(4):
        _tool(conn, index, created=1_700_000_000.0, outcome=json.dumps({"result": {"output": "x" * 450}}))
    conn.commit()
    source = _source(conn)
    config = AgentConfig(
        cold_segment_period=period, cold_segment_max_bytes=1200, retention_scan_slice_entries=1,
        retention_scan_slice_bytes=16_384, retention_scan_slice_ms=500, storage_migration_cpu_budget_percent=100,
    )
    budget = storage_migration.storage_migration_slice_budget(config)
    monkeypatch.setattr(storage_migration, "DOMAIN_ORDER", ("runtime",))
    for _ in range(12):
        result = storage_migration.run_storage_migration_slice(home.owner_home_dir, **budget)
        assert result["error"] is None
        if result["complete"]:
            break
    else:
        pytest.fail("配置后的运行域封存未追平")

    view = archive.load_runtime_archive_view(home.owner_home_dir)
    assert view is not None and view.manifest_error is None and view.highwater == 4
    assert len(view.segments) > 1
    archived = {}
    for segment in view.segments:
        assert f"/archive/{period}/{bucket}/" in segment["relative_path"]
        assert segment["period"] == bucket and segment["bytes"] <= 1200
        proof, error, _, deferred = archive.verify_runtime_segment_slice(home.owner_home_dir, segment)
        assert not deferred
        assert proof is not None and error is None
        archived.update(proof.members)
    assert sorted(archived.values()) == sorted(source)
    assert _source(conn) == source
