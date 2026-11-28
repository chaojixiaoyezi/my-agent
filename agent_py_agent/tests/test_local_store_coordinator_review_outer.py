"""验证真实 SQLite 回滚、事件/正文的部分写入以及分桶边界。"""
import json
import sqlite3

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.common.global_write_commit import GlobalWriteCommitUnavailable
from agent_py_agent.agent.local_storage import LocalStore


@pytest.mark.parametrize("kind", ["bounded", "common"])
def test_actual_sql_cleanup_keeps_outer_and_event_body_partial(tmp_path, monkeypatch, kind):
    store = LocalStore(tmp_path / "index.db")
    outer = (BoundedCallExitUnconfirmedError("review-type-only", "worker_exit_unconfirmed")
             if kind == "bounded" else GlobalWriteCommitUnavailable("controlled write failure"))
    cause = OSError("original cause")
    context = LookupError("original context")
    connections = []
    append = store._record_upsert_event

    def append_then_error(conn, prepared):
        append(conn, prepared)
        connections.append(conn)
        try:
            raise context
        except LookupError:
            raise outer from cause

    monkeypatch.setattr(store, "_record_upsert_event", append_then_error)
    with pytest.raises(type(outer)) as caught:
        store.upsert_record(source_type="memory", source_id="new", title="新", content="新的长期记忆正文")
    assert caught.value is outer and outer.__cause__ is cause and outer.__context__ is context
    assert connections
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    with store._connection() as conn:
        assert conn.execute("SELECT id FROM records").fetchall() == []
    assert (
        json.loads(store.events_path.read_text().splitlines()[-1])["event_type"]
        == "record_upserted"
    )
    assert any(p.read_text() == "新的长期记忆正文" for p in store.files_dir.glob("*/*.txt"))


def test_record_buckets_coexist_with_legacy_bodies_and_reset(tmp_path):
    from agent_py_agent.agent.local_storage import LocalStore

    store = LocalStore(tmp_path / "index.sqlite")
    def seed_flat(source, body):
        record = store.upsert_record(source_type="test", source_id=source, title="旧", content=body)
        bucket = store._resolve_content_path(record.content_path)
        legacy = store.files_dir / bucket.name
        bucket.rename(legacy)
        with store._connection() as conn:
            conn.execute("UPDATE records SET content_path=? WHERE id=?", (store._stored_path(legacy), record.id))
            conn.commit()
        assert store.get_record(record.id).content == body
        return record, bucket, legacy

    first, bucket, legacy = seed_flat("old", "原正文")
    kept, _, flat = seed_flat("other-old", "保留至清理的平铺正文")
    legacy.unlink()
    updated = store.upsert_record(source_type="test", source_id="old", title="旧", content="更新")
    new = store.upsert_record(source_type="test", source_id="new", title="新", content="新正文")
    new_bucket = store._resolve_content_path(new.content_path)
    assert updated.id == first.id
    assert store.get_record(first.id).content_path == updated.content_path == store._stored_path(bucket)
    assert bucket.read_text() == "更新" and not legacy.exists()
    assert new_bucket.parent.parent == store.files_dir
    assert len(new_bucket.parent.name) == 2
    assert new_bucket.read_text() == "新正文"
    assert flat.is_file() and store.get_record(kept.id).content_path == store._stored_path(flat)
    store.reset(remove_content_files=True)
    assert not any(path.exists() for path in (legacy, flat, bucket, new_bucket))
    assert all(store.get_record(record.id) is None for record in (first, kept, new))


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
