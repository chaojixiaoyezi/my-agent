"""L41 的 FULL 组提交、并发回执和跨进程恢复。"""
from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from threading import Event

import pytest

from agent_py_agent.agent.gateway_parts import gateway_history_index as history
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    ProjectionReadUnavailableError,
    maintain_private_projection,
    private_projection_connection,
)


@pytest.fixture(autouse=True)
def _one_line_is_a_group(monkeypatch):
    # 这里核对的是 JSONL 副本本身，每写一行就发表；攒组由 test_fc_history_line_groups 核对。
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.gateway_history_index._EXPORT_GROUP_ROWS", 1)


def _ids(path):
    return [json.loads(line)["id"] for line in path.read_text().splitlines()]


def test_full_groups_are_acknowledged_with_the_commit_and_exported_behind_it(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    assert index.append({"id": "initial"})

    monkeypatch.setattr(history, "_BATCH_LIMIT", 2)
    monkeypatch.setattr(history, "_BATCH_WAIT", 5)
    writer = history._history_writer(index.path)
    first_export, allow_export = Event(), Event()
    opened, statements, exported = [], [], []
    original_connection = history.private_projection_connection
    original_append = history.append_private_jsonl_records

    @contextmanager
    def observe_connection(path):
        with original_connection(path) as conn:
            opened.append(conn.execute("PRAGMA synchronous").fetchone()[0])
            conn.set_trace_callback(statements.append)
            yield conn

    def observe_export(path, records, **kwargs):
        exported.append([entry["id"] for entry in records])
        if len(exported) == 1:
            first_export.set()
            assert allow_export.wait(10)
        else:
            with closing(sqlite3.connect(index.path)) as reader:
                rows = reader.execute("SELECT request_id,export_pending FROM history ORDER BY request_id")
                assert set(rows) == {("initial", 0), ("z", 0), ("a", 0), ("n", 1), ("b", 1)}
        return original_append(path, records, **kwargs)

    monkeypatch.setattr(history, "private_projection_connection", observe_connection)
    monkeypatch.setattr(history, "append_private_jsonl_records", observe_export)
    with ThreadPoolExecutor(max_workers=4) as workers:
        first = workers.submit(index.append, {"id": "z"})
        second = workers.submit(history.GatewayHistoryIndex(paths).append, {"id": "a"})
        try:
            assert first_export.wait(10)
            # 行已提交，跟随者已拿到回执；写副本的那一个还在写。
            done, _ = wait((first, second), timeout=10, return_when=FIRST_COMPLETED)
            assert len(done) == 1
            with sqlite3.connect(index.path) as reader:
                assert reader.execute("SELECT count(*) FROM history WHERE export_pending=1").fetchone() == (2,)
            later = [workers.submit(index.append, {"id": ident}) for ident in ("n", "b")]
            with writer.ready:
                assert writer.ready.wait_for(lambda: len(writer.pending) == 2, timeout=10)
        finally:
            allow_export.set()
        assert all(future.result(timeout=10) is True for future in [first, second, *later])

    assert opened == [2, 2]
    assert statements.count("COMMIT") == 4
    assert not any(statement.startswith(("CREATE", "DROP")) for statement in statements)
    assert [set(batch) for batch in exported] == [{"z", "a"}, {"n", "b"}]
    assert _ids(paths.history) == ["initial", *exported[0], *exported[1]]


def _stop_during_export(root, exported):
    history._BATCH_LIMIT = 3
    history._BATCH_WAIT = 15
    original = history.append_private_jsonl_records

    def stopped(path, records, **kwargs):
        assert len(records) == 3
        prefix = int(exported)
        original(path, records[:prefix], **kwargs)
        if prefix < exported:
            torn = json.dumps(records[prefix], sort_keys=True).encode()[:5]
            with path.open("ab", buffering=0) as handle:
                handle.write(torn)
                os.fsync(handle.fileno())
        os._exit(93)

    history.append_private_jsonl_records = stopped
    index = history.GatewayHistoryIndex(gateway_paths_from_root(root))
    with ThreadPoolExecutor(max_workers=3) as workers:
        for result in [workers.submit(index.append, {"id": key}) for key in ["z", "m", "a"]]:
            result.result(timeout=30)


@pytest.mark.parametrize("exported_before_exit", [0, 1, 1.5, 3])
@pytest.mark.parametrize("daily", [False, True])
def test_stopped_writer_replays_group_without_duplicates(tmp_path, exported_before_exit, daily):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    assert index.append({"id": "initial"})
    if daily:
        with index.connection() as conn:
            conn.execute("UPDATE meta SET value='0' WHERE key='compat'")
    method = "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
    child = multiprocessing.get_context(method).Process(
        target=_stop_during_export, args=(paths.root, exported_before_exit)
    )
    # POSIX 复用已加载的测试进程，避免宿主繁忙时把启动开销当成写者故障。
    child.start()
    try:
        child.join(timeout=120)
        assert child.exitcode == 93
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=30)
        child.close()
    with sqlite3.connect(index.path) as reader:
        before = reader.execute("SELECT request_id FROM history WHERE export_pending=1 "
                                "ORDER BY export_offset").fetchall()
    assert {row[0] for row in before} == {"z", "m", "a"}

    restarted = history.GatewayHistoryIndex(paths)
    # 重试首条保留原 False 回执，同时重放整组旧意图。
    assert restarted.append({"id": before[0][0]}) is False
    assert restarted.append({"id": "next"}) is True
    target = next((paths.root / "history_segments").glob("*.jsonl")) if daily else paths.history
    assert _ids(target) == ([] if daily else ["initial"]) + [row[0] for row in before] + ["next"]
    with sqlite3.connect(index.path) as reader:
        assert reader.execute("SELECT count(*) FROM history WHERE export_pending=1").fetchone() == (0,)


def test_existing_schema_upgrade_preserves_rows_and_duplicate_ack(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    assert index.append({"id": "legacy"})
    with sqlite3.connect(index.path) as conn:
        conn.execute("DROP INDEX history_export_order")
        conn.execute("CREATE INDEX history_export_pending ON history(export_pending,request_id)")
        conn.execute("PRAGMA user_version=0")

    restarted = history.GatewayHistoryIndex(paths)
    assert restarted.append({"id": "legacy"}) is False
    assert restarted.append({"id": "legacy", "body": "update"}) is True
    assert _ids(paths.history) == ["legacy"]
    assert restarted.get("legacy") == {"id": "legacy", "body": "update"}
    with sqlite3.connect(index.path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)


def _set_previous_history_device(index):
    info = index.paths.history.stat()
    with index.connection() as conn:
        index._set_meta(conn, "legacy_identity", f"{info.st_dev + 1}:{info.st_ino}")


def test_legacy_history_remount_resumes_paused_large_row(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    large = {"id": "large", "payload": "x" * 300_000}
    paths.history.write_text(json.dumps({"id": "first"}) + "\n" + json.dumps(large) + "\n", encoding="utf-8")
    assert index.migrate_batch()["lines_read"] == 1
    paused = index.migrate_batch()
    assert not paused["complete"] and paused["lines_read"] == 0
    with index.connection() as conn:
        assert conn.execute("SELECT length(body) FROM migration_fragment").fetchone()[0] == paused["bytes_read"]
        # 模拟旧版已在真实 SQLite 文件提交游标，但尚未保存前缀摘要。
        conn.execute("DELETE FROM meta WHERE key='legacy_prefix_digest'")
    _set_previous_history_device(index)

    restarted = history.GatewayHistoryIndex(paths)
    result = restarted.migrate_batch()
    assert result["complete"] and result["lines_read"] == 1
    assert result["bytes_read"] == paths.history.stat().st_size - paused["cursor"]
    assert restarted.get("large") == large
    with restarted.connection() as conn:
        assert restarted._meta(conn, "legacy_identity") == restarted._legacy_source()[0]
        assert restarted._meta(conn, "source_generation") == "0"
        assert conn.execute("SELECT conflict FROM history WHERE request_id='first'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM migration_fragment").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["append", "prefix_rewrite", "same_volume_replacement"])
def test_legacy_history_remount_checks_previous_prefix(tmp_path, change):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    initial = b'{"id":"first","value":1}\n'
    appended = b'{"id":"next"}\n'
    paths.history.write_bytes(initial)
    assert index.migrate_batch()["complete"]
    if change == "same_volume_replacement":
        replacement = tmp_path / "replacement.jsonl"
        replacement.write_bytes(initial + appended)
        replacement.replace(paths.history)
    else:
        _set_previous_history_device(index)
        mode = "ab" if change == "append" else "wb"
        with paths.history.open(mode) as stream:
            if change == "prefix_rewrite":
                stream.write(initial.replace(b":1", b":2"))
            stream.write(appended)

    restarted = history.GatewayHistoryIndex(paths)
    result = restarted.migrate_batch()
    reset = change != "append"
    assert result["complete"]
    assert result["bytes_read"] == len(appended) + (len(initial) if reset else 0)
    with restarted.connection() as conn:
        assert restarted._meta(conn, "source_generation") == str(int(reset))
        assert conn.execute("SELECT conflict FROM history WHERE request_id='first'").fetchone()[0] == int(reset)
    assert restarted.get("next") == {"id": "next"}


def test_private_projection_new_writer_compacts_and_checkpoints_within_budget(tmp_path):
    path = tmp_path / "projection.sqlite3"
    with private_projection_connection(path) as db:
        assert db.execute("PRAGMA synchronous").fetchone() == (2,)
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA journal_size_limit").fetchone() == (1024 * 1024,)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE sample (body BLOB)")
        db.executemany("INSERT INTO sample VALUES (zeroblob(4096))", [()] * 40)
        with pytest.raises(ValueError, match="settled writer transaction"):
            maintain_private_projection(db)
        db.commit()
        db.execute("DELETE FROM sample")
        db.commit()
        report = maintain_private_projection(db, max_pages=3, max_checkpoint_pages=1)
        assert report["auto_vacuum"] == 2
        assert 1 <= report["vacuumed_pages"] <= 3
        assert report["checkpoint"] == {"state": "over_budget"}
        checkpointed = maintain_private_projection(db)["checkpoint"]
        assert checkpointed["state"] == "complete"
        assert 1 <= checkpointed["frames"] == checkpointed["written"] <= 256
    with private_projection_connection(path) as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA journal_size_limit").fetchone() == (1024 * 1024,)


def test_private_projection_legacy_writer_keeps_schema_and_reports_offline_rebuild(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as old, old:
        old.execute("PRAGMA auto_vacuum=NONE")
        old.execute("CREATE TABLE sample (body BLOB)")
        old.execute("INSERT INTO sample VALUES ('legacy')")
    before = path.read_bytes()
    with private_projection_connection(path) as db:
        assert db.execute("PRAGMA synchronous").fetchone() == (2,)
        assert db.execute("PRAGMA journal_size_limit").fetchone() == (1024 * 1024,)
        assert db.execute("SELECT body FROM sample").fetchone() == ("legacy",)
        assert maintain_private_projection(db) == {
            "auto_vacuum": 0,
            "offline_rebuild_required": True,
            "vacuumed_pages": 0,
            "checkpoint": {"state": "no_wal"},
        }
    assert path.read_bytes() == before


def test_private_projection_cold_read_is_lock_free_and_no_write(tmp_path):
    missing = tmp_path / "absent" / "projection.sqlite3"
    with pytest.raises(ProjectionReadUnavailableError), private_projection_connection(missing, read_only=True):
        pytest.fail("missing projection was opened")
    assert not missing.parent.exists()

    path = tmp_path / "projection.sqlite3"
    with private_projection_connection(path) as db:
        db.execute("CREATE TABLE sample (body TEXT)")
        db.execute("INSERT INTO sample VALUES ('old')")
    before = {file.name: (file.read_bytes(), file.stat().st_mtime_ns) for file in tmp_path.iterdir()}

    def read():
        with private_projection_connection(path, read_only=True, blocking=False) as db:
            return db.execute("SELECT body FROM sample").fetchone()

    with private_projection_connection(path) as writer, ThreadPoolExecutor(max_workers=1) as workers:
        writer.execute("BEGIN IMMEDIATE")
        assert workers.submit(read).result(timeout=10) == ("old",)
        writer.rollback()
    after = {file.name: (file.read_bytes(), file.stat().st_mtime_ns) for file in tmp_path.iterdir()}
    assert after == before


def test_history_retention_uses_writer_maintenance_after_commit(tmp_path):
    index = history.GatewayHistoryIndex(gateway_paths_from_root(tmp_path))
    assert index.append({"id": "old", "status": "done", "ended_at": 1})
    report = index.maintenance_step(cutoff=2)
    assert report["items"] == 1 and report["complete"]
    assert report["sqlite_maintenance"]["auto_vacuum"] == 2
    assert index.get("old") is None


def _exercise_handoff(index, first_export, allow_export):
    writer = history._history_writer(index.path)
    with ThreadPoolExecutor(max_workers=4) as workers:
        early = [workers.submit(index.append, {"id": key}) for key in ("first-a", "first-b")]
        try:
            assert first_export.wait(30)
            late = [workers.submit(index.append, {"id": key}) for key in ("late-a", "late-b")]
            with writer.ready:
                assert writer.ready.wait_for(lambda: len(writer.pending) == 2, timeout=30)
        finally:
            allow_export.set()
        assert all(result.result(timeout=30) is True for result in early)
        for result in late:
            with pytest.raises(RuntimeError, match="late group rejected"):
                result.result(timeout=30)


def test_failed_next_stage_preserves_previous_durable_ack(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    assert index.append({"id": "initial"})
    monkeypatch.setattr(history, "_BATCH_LIMIT", 2)
    monkeypatch.setattr(history, "_BATCH_WAIT", 5)
    first_export, allow_export = Event(), Event()
    original_export = history.append_private_jsonl_records
    original_stage = history.GatewayHistoryIndex._stage_export

    def export(path, records, **kwargs):
        first_export.set()
        assert allow_export.wait(30)
        return original_export(path, records, **kwargs)

    def stage(self, conn, entry, row, path, offset, mode):
        original_stage(self, conn, entry, row, path, offset, mode)
        if entry.request_id.startswith("late-"):
            raise RuntimeError("late group rejected after SQL")

    monkeypatch.setattr(history, "append_private_jsonl_records", export)
    monkeypatch.setattr(history.GatewayHistoryIndex, "_stage_export", stage)
    _exercise_handoff(index, first_export, allow_export)

    with closing(sqlite3.connect(index.path)) as reader:
        rows = reader.execute("SELECT request_id,export_pending FROM history ORDER BY request_id")
        assert set(rows) == {("initial", 0), ("first-a", 0), ("first-b", 0)}
    assert set(_ids(paths.history)) == {"initial", "first-a", "first-b"}


def _stop_during_handoff(root, phase):
    paths = gateway_paths_from_root(root)
    index = history.GatewayHistoryIndex(paths)
    history._BATCH_LIMIT = 2
    history._BATCH_WAIT = 15
    first_export, allow_export = Event(), Event()
    original_export = history.append_private_jsonl_records
    original_stage = history.GatewayHistoryIndex._stage_appends

    def export(path, records, **kwargs):
        if any(record["id"].startswith("late-") for record in records):
            assert phase == "after_commit"
            os._exit(94)
        if not first_export.is_set():
            first_export.set()
            assert allow_export.wait(30)
        return original_export(path, records, **kwargs)

    def stage(self, conn, batch):
        result = original_stage(self, conn, batch)
        if phase == "before_commit" and batch[0].request_id.startswith("late-"):
            os._exit(94)
        return result

    history.append_private_jsonl_records = export
    history.GatewayHistoryIndex._stage_appends = stage
    _exercise_handoff(index, first_export, allow_export)


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_handoff_crash_recovers_multiple_export_targets(tmp_path, phase):
    paths = gateway_paths_from_root(tmp_path)
    index = history.GatewayHistoryIndex(paths)
    assert index.append({"id": "initial"})
    with index.connection() as conn:
        conn.execute("UPDATE meta SET value='127' WHERE key='compat_count'")
    method = "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
    child = multiprocessing.get_context(method).Process(target=_stop_during_handoff, args=(paths.root, phase))
    child.start()
    try:
        child.join(timeout=120)
        assert child.exitcode == 94
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=30)
        child.close()

    with closing(sqlite3.connect(index.path)) as reader:
        state = dict(reader.execute("SELECT request_id,export_pending FROM history"))
    early = {"first-a", "first-b"}
    late = {"late-a", "late-b"}
    if phase == "before_commit":
        assert state == {"initial": 0, **dict.fromkeys(early, 0)}
    else:
        assert state == {"initial": 0, **dict.fromkeys(early, 0), **dict.fromkeys(late, 1)}

    for key in sorted(early | late):
        assert index.append({"id": key}) is (key in late and phase == "before_commit")
    hot = _ids(paths.history)
    daily = _ids(next((paths.root / "history_segments").glob("*.jsonl")))
    assert len(hot) == 2 and len(daily) == 3
    assert set(hot + daily) == {"initial"} | early | late
    with closing(sqlite3.connect(index.path)) as reader:
        assert reader.execute("SELECT count(*) FROM history WHERE export_pending=1").fetchone() == (0,)
