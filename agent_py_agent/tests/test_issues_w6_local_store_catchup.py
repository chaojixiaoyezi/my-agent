"""W6：真实事件写入、可恢复追赶、owner 轮转与空闲零提交。"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts import storage_lane_budget
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.local_storage import LocalStore, maintenance
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)


def _request(home, *, cursor=None, commit=None, legal_hold=False, budget=None):
    return StorageLaneRequest(
        kind="local_events", home=home, now=time.time() + 60, cursor=cursor or {},
        budget=budget or StorageLaneBudget(None, None, None), legal_hold=legal_hold,
        include_global_indexes=False, pressure=None, commit=commit,
    )


def _store(home, scope="a"):
    return LocalStore(home.owner_workspace_dir / "runtime" / "workspaces" / scope / "local_store" / "local.db")


def _lane(request):
    function = storage_lanes.resolve_storage_lane("local_events")
    assert callable(function), "W6 must provide the real local-events lane"
    return validate_lane_receipt(function(request))


def _db_ids(store):
    with sqlite3.connect(store.db_path) as conn:
        return [row[0] for row in conn.execute("SELECT event_id FROM events ORDER BY seq")]


def _jsonl_ids(store):
    return [json.loads(line)["event_id"] for line in store.events_path.read_bytes().splitlines()]


# 沿用 R1 的公开追加方式，不跨测试文件导入，也不绕过 SQL/JSONL writer。
def _append(store, appended, tag):
    writer = LocalStore(store.db_path, enable_fts=store.enable_fts)
    appended.append(writer.record_event(tag, payload={"tag": tag}).event_id)


def test_fresh_store_is_incremental_and_existing_none_is_unchanged(tmp_path):
    fresh = LocalStore(tmp_path / "fresh" / "local.db")
    with fresh._connection() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    legacy = tmp_path / "legacy.db"
    with sqlite3.connect(legacy) as conn:
        conn.execute("CREATE TABLE preserved(value TEXT)")
        conn.execute("INSERT INTO preserved VALUES ('keep')")
    store = LocalStore(legacy)
    with store._connection() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert conn.execute("SELECT value FROM preserved").fetchone()[0] == "keep"


@pytest.mark.parametrize("scoped", [False, True], ids=["short", "leased"])
def test_incremental_vacuum_reclaims_the_requested_page_budget(tmp_path, scoped):
    store = LocalStore(tmp_path / "local.db")
    with store._connection() as conn:
        conn.execute("INSERT INTO metadata(key,value) VALUES('vacuum-padding',?)", ("x" * 1024 * 1024,))
        conn.commit()
        conn.execute("DELETE FROM metadata WHERE key='vacuum-padding'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        before = conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert before > 16
    with sqlite_connection_scope(enabled=scoped):
        report = store.incremental_vacuum_step(max_pages=16)
    assert report["performed"] and report["released_pages"] == 16, report
    with store._connection() as conn:
        assert before - conn.execute("PRAGMA freelist_count").fetchone()[0] == 16
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


# 12_200 条逐条经公开 record_event 真实提交的种子占用时的大头（本机负载 42 时种子墙钟 48 秒、CPU 13 秒，199 个追平片约 10 秒）；
# 32ad4913b 与当前树单跑 CPU 同为约 17–18 秒，没有回归。CI 并发分片里墙钟超过统一 60 秒上限，故只为本用例放宽上限，不缩小数据。
@pytest.mark.timeout(180)
def test_catchup_real_public_events_and_jsonl_converge(tmp_path, monkeypatch):
    assert callable(getattr(maintenance, "maintain_local_events_lane", None))
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 200)
    # Cat3-R4：追平也沿同一个稳态批次上限，不再使用 50000 行旁路。
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_MAX_DELETE", 500)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    appended = []
    # 单连接批次只减少连接开销，每条仍走公开 record_event 的真实 SQL/JSONL 提交。
    with store.connection_batch():
        for index in range(12_200):
            appended.append(store.record_event("seed", payload={"index": index}).event_id)
    reports, cursor = [], {}
    # 一拍只提交 16 条；按每批最多一个可用片、每轮一次回绕和一次暂缓预留续片。
    slice_limit = 3 * (12_000 // 16) + 16
    for _ in range(slice_limit):
        request = replace(_request(home, cursor=cursor), config=SimpleNamespace(retention_scan_slice_ms=75))
        report = _lane(request)
        reports.append(report)
        cursor = report["cursor"]
        if report["complete"]:
            break
    else:
        pytest.fail(f"catch-up never finished within {slice_limit} bounded slices")
    assert reports[0]["complete"] is False
    assert all(report["complete"] is False for report in reports[:-1])
    assert sum(report.get("deleted_items", 0) for report in reports) == 12_000
    assert _db_ids(store) == appended[-200:]
    # Cat3-R4：SQL 收敛至保留窗口，活动 JSONL 原样保留到 R3 轮转。
    assert _jsonl_ids(store) == appended
    with store._connection() as conn:
        lo, hi = conn.execute("SELECT MIN(seq),MAX(seq) FROM events").fetchone()
        assert hi - lo + 1 == 200
        assert conn.execute("SELECT 1 FROM metadata WHERE key='events_prune_cursor'").fetchone() is None
    assert reports[-1]["backlog"] == 0


def test_legal_hold_makes_no_commits_or_deletions(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    appended = []
    for index in range(4):
        _append(store, appended, f"hold-{index}")
    before = store.events_path.read_bytes()
    calls = []
    report = _lane(_request(home, legal_hold=True,
                            commit=lambda operation: calls.append(operation) or operation()))
    assert report["complete"] is True
    assert report["deferred_reason"] == "legal_hold"
    assert calls == []
    assert _db_ids(store) == appended
    assert store.events_path.read_bytes() == before
    assert report.get("deleted_items", 0) == report.get("freed_bytes", 0) == 0


def test_workspace_databases_round_robin_and_clean_cycle(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    stores = {}
    for name in ("a", "b"):
        store = _store(home, name)
        stores[store.db_path.relative_to(home.owner_home_dir).as_posix()] = store

    idle = _lane(_request(home))
    assert idle["complete"] is True
    assert idle["cycle_generation"] == 1
    assert idle["items"] >= 2
    assert idle["cursor"] == {"cycle_generation": 1}

    appended = {}
    for path, store in stores.items():
        ids = []
        _append(store, ids, "prunable")
        _append(store, ids, "retained")
        appended[path] = ids

    first = _lane(_request(home, cursor=idle["cursor"]))
    first_path = first["cursor"]["after"]
    assert first_path in stores
    (second_path,) = stores.keys() - {first_path}
    assert _db_ids(stores[first_path]) == appended[first_path][-1:]
    assert _db_ids(stores[second_path]) == appended[second_path]

    second = _lane(_request(home, cursor=first["cursor"]))
    assert second["cursor"]["after"] == second_path
    assert _db_ids(stores[second_path]) == appended[second_path][-1:]
    for report in (first, second):
        assert report["complete"] is False
        assert report["cycle_generation"] == 1
        assert report["deleted_items"] == 1
        assert len(json.dumps(report["cursor"]).encode()) < 16 * 1024
        assert report["items"] == 1
        assert report["cursor"]["phase"] in {"events", "vacuum"}


@pytest.mark.parametrize("live_wal", [False, True])
def test_idle_lane_zero_commits_including_live_wal(tmp_path, live_wal):
    home = home_paths(tmp_path / "home")
    store = _store(home)
    calls = []
    conn = sqlite3.connect(store.db_path)
    try:
        if live_wal:
            conn.execute("INSERT INTO events(event_id,event_type,created_at) VALUES('retained','note',1)")
            conn.commit()
        request = _request(home, commit=lambda operation: calls.append(operation) or operation())
        report = _lane(request)
        finished = _lane(replace(request, cursor=report["cursor"]))
        assert calls == []
        assert finished["complete"] is True
        assert report["deleted_items"] == report["freed_bytes"] == 0
    finally:
        conn.close()


def test_empty_owner_is_idle_without_creating_directories(tmp_path):
    home = home_paths(tmp_path / "absent")
    report = _lane(_request(home))
    assert report["complete"] is True
    assert report["items"] == report["bytes"] == 0
    assert not home.root.exists()


def test_pending_ledger_without_cursor_is_resumed(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    ids = []
    for index in range(3):
        _append(store, ids, f"pending-{index}")
    with store._connection() as conn:
        conn.execute("DELETE FROM events WHERE event_id IN (?,?)", ids[:2])
        conn.execute("INSERT INTO metadata(key,value) VALUES('events_prune_pending_ids',?)", (json.dumps(ids[:2]),))
        conn.commit()
    cursor = {}
    for _ in range(8):
        report = _lane(_request(home, cursor=cursor))
        cursor = report["cursor"]
        if report["complete"]:
            break
    assert report["complete"] is True
    # Cat3-R4：旧 pending 只清账，不再逐行改写活动流。
    assert _db_ids(store) == ids[-1:]
    assert _jsonl_ids(store) == ids


def test_legacy_prune_step_still_requires_explicit_maintenance(tmp_path):
    store = LocalStore(tmp_path / "local.db")
    result = store.prune_events_step(before=time.time() + 60)
    assert result["physical_shrink"] == {"performed": False, "reason_code": "explicit_maintenance_required"}


def test_expired_deadline_defers_source_discovery(tmp_path, monkeypatch):
    assert callable(getattr(maintenance, "maintain_local_events_lane", None))
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    ids = []
    for index in range(3):
        _append(store, ids, f"budget-{index}")
    report = _lane(replace(_request(home), budget=StorageLaneBudget(None, None, time.monotonic() - 1)))
    assert report["items"] == report["deleted_items"] == 0
    assert report["deferred_reason"] == "budget_exhausted"
    assert _db_ids(store) == ids
    resumed = _lane(_request(home, cursor=report["cursor"]))
    assert resumed["deleted_items"] == 2 and _db_ids(store) == ids[-1:]


def test_precheck_seq_extrema_are_bounded_index_lookups(tmp_path, monkeypatch):
    home = home_paths(tmp_path / "home")
    store = _store(home)
    with store.connection_batch():
        for index in range(2000):
            store.record_event("indexed", payload={"index": index})
    actual_connect = sqlite3.connect
    vm_ticks = []

    def connect(*args, **kwargs):
        conn = actual_connect(*args, **kwargs)
        if kwargs.get("uri"):
            def progress():
                vm_ticks.append(1)
                return int(len(vm_ticks) >= 10)
            conn.set_progress_handler(progress, 100)
        return conn

    monkeypatch.setattr(maintenance.sqlite3, "connect", connect)
    failure = None
    try:
        snapshot = maintenance._local_events_precheck(store.db_path)
    except sqlite3.OperationalError as exc:
        failure, snapshot = exc, None
    assert failure is None, "idle precheck exceeded its bounded VM budget"
    assert snapshot[0] == 0
    assert len(vm_ticks) < 10


def test_byte_limited_lane_resumes_jsonl_across_real_append(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 20)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    with store.connection_batch():
        ids = [store.record_event("seed", payload={"padding": "p" * 700}).event_id for _ in range(50)]
    budget = StorageLaneBudget(None, 1024, None)
    first = _lane(_request(home, budget=budget))
    assert first["complete"] is False
    assert first["bytes"] <= 1024
    assert 0 <= first["deleted_items"] <= 30
    assert _db_ids(store) == ids[first["deleted_items"]:]
    assert _jsonl_ids(store) == ids
    appended = []
    _append(store, appended, "while-pending")
    cursor = first["cursor"]
    for _ in range(128):
        report = _lane(_request(home, cursor=cursor, budget=budget))
        assert report["bytes"] <= 1024
        cursor = report["cursor"]
        if report["complete"]:
            break
    assert report["complete"] is True
    # Cat3-R4：追加仍只发生一次，SQL 保留窗口与未轮转活动流不再逐行相等。
    assert _db_ids(store) == ids[-19:] + appended
    assert _jsonl_ids(store) == ids + appended


def test_dirty_cycle_cannot_complete_on_next_idle_database(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    first_store, _second_store = _store(home, "a"), _store(home, "b")
    for _ in range(3):
        first_store.record_event("due")
    cursor, reports = {}, []
    for _ in range(12):
        report = _lane(_request(home, cursor=cursor))
        reports.append(report)
        if report["complete"]:
            break
        cursor = report["cursor"]
    assert sum(report["deleted_items"] for report in reports) == 2
    assert all(not report["complete"] for report in reports[:-1])
    assert reports[-1]["complete"] and reports[-1]["cycle_generation"] >= 2


def test_commit_source_oserror_propagates_same_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db")
    for _ in range(3):
        store.record_event("due")
    ids, mirror = _db_ids(store), store.events_path.read_bytes()
    error = OSError("original commit source rejected")
    def commit(_operation):
        raise error
    with pytest.raises(OSError) as caught:
        _lane(_request(home, commit=commit))
    assert caught.value is error
    assert _db_ids(store) == ids and store.events_path.read_bytes() == mirror


def test_confirmed_prune_counts_survive_later_vacuum_io_error(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    # 这是裁剪已提交后再遇IO错误的合同；25ms预算耗尽由相邻测试单独覆盖。
    monkeypatch.setattr(storage_lane_budget, "STORAGE_LANE_SLICE_MS", 60_000)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    for _ in range(3):
        store.record_event("due")
    clock = [time.monotonic()]
    monkeypatch.setattr(storage_lanes, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    prune = LocalStore.prune_events_step

    def delayed_prune(self, **options):
        result = prune(self, **options)
        # 模拟裁剪在繁忙CI上耗时；本回归需要确实走到之后的页维护错误。
        clock[0] += 1
        return result

    monkeypatch.setattr(LocalStore, "prune_events_step", delayed_prune)
    def fail(_self, **_options):
        raise OSError("vacuum phase I/O error")
    monkeypatch.setattr(LocalStore, "incremental_vacuum_step", fail)
    report = _lane(_request(home))
    assert report["complete"] is False
    assert report["deleted_items"] == 2
    # Cat3-R4：只有活动文件时没有 JSONL 扫描字节。
    assert report["bytes"] == 0
    assert report["errors"][0]["code"] == "local_store_maintenance"
    assert len(_db_ids(store)) == 1


def test_expired_budget_does_not_start_additional_vacuum(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    for _ in range(3):
        store.record_event("due")
    def forbidden(_self, **_options):
        raise AssertionError("expired slice must not start another maintenance phase")
    monkeypatch.setattr(LocalStore, "incremental_vacuum_step", forbidden)
    report = _lane(_request(home, budget=StorageLaneBudget(None, None, time.monotonic() - 1)))
    assert report["items"] == report["deleted_items"] == 0
    assert report["deferred_reason"] == "budget_exhausted"
    assert len(_db_ids(store)) == 3


def test_sparse_seq_at_keep_limit_is_idle_without_commits(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 3)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    for _ in range(3):
        store.record_event("retained")
    with store._connection() as conn:
        conn.execute("UPDATE events SET seq=seq*100000")
        conn.commit()
    calls = []
    report = _lane(_request(home,
                            commit=lambda operation: calls.append(operation) or operation()))
    finished = _lane(_request(home, cursor=report["cursor"],
                              commit=lambda operation: calls.append(operation) or operation()))
    assert calls == []
    assert finished["complete"] is True
    assert report["backlog"] == 0
    assert len(_db_ids(store)) == 3


def test_jsonl_only_store_never_deletes_unowned_mirror_records(tmp_path):
    home = home_paths(tmp_path / "home")
    directory = home.owner_home_dir / "data" / "local_store"
    directory.mkdir(parents=True)
    mirror = directory / "events.jsonl"
    original = b'{"event_id":"mirror-only","payload":{"preserve":true}}\n'
    mirror.write_bytes(original)
    cursor = {}
    for _ in range(8):
        report = _lane(_request(home, cursor=cursor))
        assert report["deleted_items"] == 0
        assert mirror.read_bytes() == original
        if report["complete"]:
            break
        cursor = report["cursor"]
    assert report["complete"] is True


def test_public_events_lane_commits_only_the_batch_finished_at_deadline(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import events

    monkeypatch.setattr(maintenance, "STEADY_STATE_EVENTS_KEEP_LAST", 1)
    home = home_paths(tmp_path / "home")
    store = _store(home)
    with store.connection_batch():
        ids = [store.record_event("due").event_id for _ in range(35)]

    clock = [time.monotonic()]
    deadline = clock[0] + 0.01
    module_clock = SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    monkeypatch.setattr(storage_lanes, "time", module_clock)
    monkeypatch.setattr(maintenance, "time", module_clock)
    monkeypatch.setattr(events, "time", module_clock)

    prepare = maintenance._event_step_prepare
    witnessed = []

    def finishes_at_deadline(conn, options):
        prepared = prepare(conn, options)
        witnessed.append((events.event_maintenance_deadline(), events._LOCAL_CONNECTION_TIMEOUT.get()))
        clock[0] = deadline + 1
        return prepared

    monkeypatch.setattr(maintenance, "_event_step_prepare", finishes_at_deadline)
    receipt = _lane(_request(home, budget=StorageLaneBudget(None, None, deadline)))

    assert witnessed == [(deadline, 0.0)]
    assert receipt["deferred_reason"] == "budget_exhausted"
    assert receipt["deleted_items"] == 16
    assert receipt["cursor"]["after"].endswith("/a/local_store/local.db")
    assert receipt["cursor"]["cycle_pending"]
    assert _db_ids(store) == ids[16:]
    assert _jsonl_ids(store) == ids
