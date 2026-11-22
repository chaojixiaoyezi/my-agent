# LLM: 独立事务边界回归，受控异常类型不代真实物理退出证明。
# 模块用途: 核验原SQL/FD回收及已写正文和事件的真实partial。
import json
import sqlite3

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.common.global_write_commit import (
    GlobalWriteCommitUnavailable,
    global_write_commit_scope,
)
from agent_py_agent.tests.test_local_store_coordinator_io import make_store, read_sql, run_operation


@pytest.mark.parametrize("kind", ["bounded", "common"])
def test_actual_sql_cleanup_keeps_outer_and_event_body_partial(tmp_path, monkeypatch, kind):
    store, door = make_store(tmp_path)
    outer = (
        BoundedCallExitUnconfirmedError("review-type-only", "worker_exit_unconfirmed")
        if kind == "bounded"
        else GlobalWriteCommitUnavailable("review-scope-only")
    )
    cause = OSError("original cause")
    context = LookupError("original context")
    connections = []
    original_open = store._connect_coordinator

    def open_connection():
        conn = original_open()
        connections.append(conn)
        return conn

    original_append = store._append_coordinator_event_records

    def append_then_error(*args, **kwargs):
        original_append(*args, **kwargs)
        try:
            raise context
        except LookupError:
            raise outer from cause

    monkeypatch.setattr(store, "_connect_coordinator", open_connection)
    monkeypatch.setattr(store, "_append_coordinator_event_records", append_then_error)
    with global_write_commit_scope(door), pytest.raises(type(outer)) as caught:
        run_operation(store, "upsert")
    assert caught.value is outer and outer.__cause__ is cause and outer.__context__ is context
    assert connections
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    assert read_sql(store, "SELECT id FROM records") == []
    assert (
        json.loads(store.events_path.read_text().splitlines()[-1])["event_type"]
        == "record_upserted"
    )
    assert any(p.read_text() == "新的长期记忆正文" for p in store.files_dir.glob("*/*.txt"))


def test_record_buckets_coexist_with_legacy_bodies_and_reset(tmp_path):
    from agent_py_agent.agent.local_storage import LocalStore

    store = LocalStore(tmp_path / "index.sqlite")
    first = store.upsert_record(source_type="test", source_id="old", title="旧", content="原正文")
    bucket = store._resolve_content_path(first.content_path)
    legacy = store.files_dir / bucket.name
    bucket.rename(legacy)
    with store._connection() as conn:
        conn.execute("UPDATE records SET content_path=? WHERE id=?", (store._stored_path(legacy), first.id))
        conn.commit()
    assert store.get_record(first.id).content == "原正文"

    legacy.unlink()
    updated = store.upsert_record(source_type="test", source_id="old", title="旧", content="更新")
    new = store.upsert_record(source_type="test", source_id="new", title="新", content="新正文")
    new_bucket = store._resolve_content_path(new.content_path)
    assert updated.content_path == store._stored_path(legacy)
    assert legacy.read_text() == "更新"
    assert new_bucket.parent.parent == store.files_dir
    assert len(new_bucket.parent.name) == 2
    assert new_bucket.read_text() == "新正文"
    assert not bucket.exists()
    store.reset(remove_content_files=True)
    assert not legacy.exists()
    assert not new_bucket.exists()


def test_record_bucket_symlink_is_neither_followed_nor_cleaned(tmp_path):
    from agent_py_agent.agent.local_storage import LocalStore

    store = LocalStore(tmp_path / "index.sqlite")
    path = store._content_file(store.make_record_id("test", "new"))
    outside = tmp_path / "outside"
    outside.mkdir()
    sentry = outside / path.name
    sentry.write_text("隔离正文")
    path.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        store.upsert_record(source_type="test", source_id="new", title="新", content="不得越界")
    store.reset(remove_content_files=True)
    assert sentry.read_text() == "隔离正文"


def test_fts_publication_detects_atomic_body_replacement_inside_bucket(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import LocalStore, maintenance

    store = LocalStore(tmp_path / "index.sqlite")
    record = store.upsert_record(source_type="test", source_id="first", title="标题", content="旧正文")
    path = store._resolve_content_path(record.content_path)
    original = maintenance._fts_publish
    observed_root = store.files_dir.stat()
    fired = []

    def replace_before_publish(active_store, conn, snapshot):
        if not fired:
            replacement = path.with_suffix(".new")
            replacement.write_text("新正文")
            replacement.replace(path)
            assert store.files_dir.stat().st_mtime_ns == observed_root.st_mtime_ns
            fired.append(True)
        return original(active_store, conn, snapshot)

    monkeypatch.setattr(maintenance, "_fts_publish", replace_before_publish)
    with pytest.raises(BlockingIOError, match="local_store_rebuild_content_directory_changed"):
        store.rebuild_fts()
    assert fired
    assert store.rebuild_fts() == 1
    assert store.search("新正文")
