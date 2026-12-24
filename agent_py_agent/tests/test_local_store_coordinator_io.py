"""普通 LocalStore 写失败的真实副作用、FTS 恢复和乐观并发校验。"""
import hashlib
import json
import sqlite3

import pytest

from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage import schema as schema_module
from agent_py_agent.agent.local_storage.maintenance import _typed_rebuild_rows_equal
from agent_py_agent.agent.local_storage.store import LocalStore


@pytest.fixture
def rebuild_budget(monkeypatch):
    from agent_py_agent.agent.local_storage import maintenance

    # 此处验证持久化发布与 CAS，调度延迟不应先耗尽批预算。
    limits = maintenance._fts_limits
    monkeypatch.setattr(maintenance, "_fts_limits",
                        lambda rows, size, ms, cap: limits(rows, size, max(ms, 30000), cap))


def make_store(tmp_path, **kwargs):
    store = LocalStore(tmp_path / "index.db", **kwargs)
    return store


def read_sql(store, sql, values=()):
    conn = sqlite3.connect(store.db_path)
    try:
        return conn.execute(sql, values).fetchall()
    finally:
        conn.close()


def run_operation(store, name):
    if name == "upsert":
        return store.upsert_record(source_type="memory", source_id="new", title="新增", content="新的长期记忆正文")
    if name == "delete":
        return store.delete_record(store.make_record_id("memory", "old"))
    if name == "orphan":
        return store.delete_record("orphan")
    return store.rebuild_fts()


def test_event_append_failure_rolls_back_sql_but_keeps_prior_body(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS

    store = make_store(tmp_path)
    long_body = "新的长期记忆正文" * (PREVIEW_CHARS // 8 + 10)
    injected = OSError("event append after SQL insert")
    def fail(*args, **kwargs):
        raise injected
    monkeypatch.setattr(events_module, "append_private_jsonl_records_unlocked", fail)
    with pytest.raises(OSError) as caught:
        store.upsert_record(source_type="memory", source_id="new", title="新增", content=long_body)
    assert caught.value is injected
    assert read_sql(store, "SELECT id FROM records") == []
    assert read_sql(store, "SELECT event_type FROM events") == []
    digest = hashlib.sha256(long_body.encode("utf-8")).hexdigest()
    assert store._digest_content_file(digest).read_text(encoding="utf-8") == long_body


def test_event_jsonl_before_failed_db_commit_is_honest_partial(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    injected = sqlite3.OperationalError("after original event append")
    original = events_module.append_private_jsonl_records_unlocked
    def append_then_fail(*args, **kwargs):
        original(*args, **kwargs)
        raise injected
    monkeypatch.setattr(events_module, "append_private_jsonl_records_unlocked", append_then_fail)
    with pytest.raises(sqlite3.OperationalError) as caught:
        run_operation(store, "upsert")
    assert caught.value is injected
    assert read_sql(store, "SELECT id FROM records") == []
    assert json.loads(store.events_path.read_text().splitlines()[-1])["event_type"] == "record_upserted"


@pytest.mark.parametrize("change", ["update", "delete", "body", "state"])
def test_rebuild_cas_conflict_before_delete_event_or_pending_clear(tmp_path, monkeypatch, change, rebuild_budget):
    from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS

    store = make_store(tmp_path)
    content = "旧的检索正文" * (PREVIEW_CHARS // 6 + 10) if change == "body" else "旧的检索正文"
    record = store.upsert_record(source_type="memory", source_id="old", title="旧记录", content=content)
    before_fts = read_sql(store, "SELECT * FROM records_fts")
    before_events = store.events_path.read_bytes()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE metadata SET value='true' WHERE key='records_fts_rebuild_pending'")
    store._fts_needs_rebuild = True
    actual = store._prepare_fts_rebuild
    def prepare_then_change():
        snapshot = actual()
        if change == "body":
            path = store._resolve_content_path(record.content_path)
            replacement = path.with_suffix(".replacement")
            replacement.write_text("正文先改而SQL还没变", encoding="utf-8")
            replacement.replace(path)
        else:
            with sqlite3.connect(store.db_path) as conn:
                if change == "update":
                    conn.execute("UPDATE records SET metadata_json=? WHERE id=?", ('{"changed":true}', record.id))
                elif change == "delete":
                    conn.execute("DELETE FROM records WHERE id=?", (record.id,))
                else:
                    conn.execute("UPDATE metadata SET value='changed' WHERE key='records_fts_schema_version'")
        return snapshot
    monkeypatch.setattr(store, "_prepare_fts_rebuild", prepare_then_change)
    with pytest.raises(BlockingIOError):
        store.rebuild_fts()
    assert read_sql(store, "SELECT * FROM records_fts") == before_fts
    assert store.events_path.read_bytes() == before_events
    assert read_sql(store, "SELECT value FROM metadata WHERE key='records_fts_rebuild_pending'") == [("true",)]
    assert store._fts_needs_rebuild


def test_rebuild_replays_insert_after_frozen_copy_bound(tmp_path, monkeypatch, rebuild_budget):
    store = make_store(tmp_path)
    original = store.upsert_record(source_type="memory", source_id="old", title="旧记录", content="旧的检索正文")
    new_body = store._content_file("new")
    new_body.parent.mkdir(parents=True, exist_ok=True)
    new_body.write_bytes("旧的检索正文".encode("utf-8"))
    before_fts = read_sql(store, "SELECT * FROM records_fts")
    before_events = store.events_path.read_bytes()
    prepare = store._prepare_fts_rebuild

    def prepare_then_insert():
        snapshot = prepare()
        with sqlite3.connect(store.db_path) as conn:
            conn.execute(
                "INSERT INTO records SELECT 'new',source_type,source_id,title,?,content_hash,"
                "content_preview,metadata_json,visibility,created_at,updated_at FROM records WHERE id=?",
                (store._stored_path(new_body), original.id),
            )
        assert read_sql(store, "SELECT * FROM records_fts") == before_fts
        assert store.events_path.read_bytes() == before_events
        assert read_sql(store, "SELECT value FROM metadata WHERE key='records_fts_rebuild_pending'") == [("true",)]
        return snapshot

    monkeypatch.setattr(store, "_prepare_fts_rebuild", prepare_then_insert)
    assert store.rebuild_fts() == 2
    assert read_sql(store, "SELECT id FROM records ORDER BY id") == sorted([("new",), (original.id,)])
    assert read_sql(store, "SELECT id FROM records_fts WHERE records_fts MATCH '检索正文' ORDER BY id") == sorted([
        ("new",), (original.id,),
    ])
    assert read_sql(store, "SELECT event_type FROM events ORDER BY seq") == [("record_upserted",), ("fts_rebuilt",)]
    assert read_sql(store, "SELECT value FROM metadata WHERE key='records_fts_rebuild_pending'") == [("false",)]


def test_rebuild_does_not_conflict_on_unrelated_event(tmp_path, monkeypatch, rebuild_budget):
    store = make_store(tmp_path)
    run_operation(store, "upsert")
    actual = store._prepare_fts_rebuild
    def prepare_then_event():
        snapshot = actual()
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("INSERT INTO events(event_id,event_type,payload_json,created_at) VALUES('unrelated','note','{}',0)")
        return snapshot
    monkeypatch.setattr(store, "_prepare_fts_rebuild", prepare_then_event)
    assert store.rebuild_fts() == 1


def test_rebuild_preparation_body_change_raises_before_write(tmp_path, monkeypatch, rebuild_budget):
    from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS

    store = make_store(tmp_path)
    long_body = "新的长期记忆正文" * (PREVIEW_CHARS // 8 + 10)
    store.upsert_record(source_type="memory", source_id="new", title="新增", content=long_body)
    read = store._read_content
    def read_then_replace(row):
        content = read(row)
        path = store._resolve_content_path(row["content_path"])
        tmp = path.with_suffix(".new")
        tmp.write_text("变化", encoding="utf-8")
        tmp.replace(path)
        return content
    monkeypatch.setattr(store, "_read_content", read_then_replace)
    before = store.events_path.read_bytes()
    with pytest.raises(BlockingIOError):
        store.rebuild_fts()
    assert store.events_path.read_bytes() == before


def test_typed_raw_snapshot_does_not_fold_numeric_or_bytes_values():
    assert not _typed_rebuild_rows_equal(((1,),), ((1.0,),))
    assert not _typed_rebuild_rows_equal(((b"a",),), (("a",),))
    assert _typed_rebuild_rows_equal(((None, "{ }"),), ((None, "{ }"),))


def test_rebuild_fts_migration_resumes_after_failed_row(tmp_path, monkeypatch, rebuild_budget):
    path = tmp_path / "index.db"
    initial = LocalStore(path, enable_fts=False)
    initial.upsert_record(source_type="memory", source_id="x", title="原记录", content="原有中文正文事实")
    enabled = LocalStore(path)
    assert enabled._fts_needs_rebuild is True
    assert enabled.rebuild_fts() == 1
    assert read_sql(enabled, "SELECT title FROM records_fts") == [("原记录",)]
    monkeypatch.setattr(schema_module, "_FTS_SCHEMA_VERSION", "next")
    replace = LocalStore._replace_fts_row
    def fail_after_row(self, *args):
        replace(self, *args)
        raise sqlite3.OperationalError("mid rebuild")
    monkeypatch.setattr(LocalStore, "_replace_fts_row", fail_after_row)
    failed = LocalStore(path)
    with pytest.raises(sqlite3.OperationalError, match="mid rebuild"):
        failed.rebuild_fts()
    assert failed._fts_needs_rebuild
    assert read_sql(failed, "SELECT value FROM metadata WHERE key='records_fts_rebuild_pending'") == [("true",)]
    monkeypatch.setattr(LocalStore, "_replace_fts_row", replace)
    recovered = LocalStore(path)
    assert recovered._fts_needs_rebuild
    recovered.rebuild_fts()
    assert not recovered._fts_needs_rebuild
    assert read_sql(recovered, "SELECT title FROM records_fts") == [("原记录",)]


def test_original_legacy_schema_migration_preserves_old_rows(tmp_path):
    path = tmp_path / "index.db"
    with sqlite3.connect(path) as conn:
        conn.execute(schema_module._CONTROL_PLANE_SQL[0].replace("legacy_agent_runs", "agent_runs"))
        conn.execute("INSERT INTO agent_runs(run_id,root_task_id,created_at,updated_at) VALUES('r','t',1,1)")
    store = LocalStore(path)
    assert read_sql(store, "SELECT run_id FROM legacy_agent_runs") == [("r",)]


def test_cleanup_attempts_close_and_preserves_primary():
    primary = RuntimeError("primary")
    class Connection:
        in_transaction = True
        closed = False
        def rollback(self):
            raise KeyboardInterrupt("cleanup")
        def close(self):
            self.closed = True
    conn = Connection()
    schema_module._retire_local_connection(conn, primary)
    assert conn.closed


def test_rebuild_preparation_measures_actual_utf8_bytes_and_digests(tmp_path, rebuild_budget):
    store = make_store(tmp_path)
    for index in range(12):
        store.upsert_record(source_type="memory", source_id=str(index), title=f"标题{index}", content="中文正文" * (index + 1))
    snapshot = store._prepare_fts_rebuild()
    assert snapshot.content_bytes == sum(len(content.encode()) for _, _, content in snapshot.contents)
    assert [row[2] for row in snapshot.versions] == [hashlib.sha256(content.encode()).hexdigest()
                                                      for _, _, content in snapshot.contents]
    assert store.rebuild_fts() == 12
