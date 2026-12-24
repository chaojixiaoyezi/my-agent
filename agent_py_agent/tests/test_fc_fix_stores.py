"""Same-owner synthetic store continuity and ordinary pagination."""
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import PREVIEW_CHARS, LocalRecordInput, LocalStore, short_body_export
from agent_py_agent.tests.kept_helpers import kept_bytes


def _store(tmp_path: Path) -> LocalStore:
    owner = tmp_path.resolve() / "owners/local/main"
    return LocalStore(owner / "workspace/runtime/workspaces/demo/local_store/local.db", _managed_owner_root=owner)


def test_batch_moves_the_last_long_body_reference(tmp_path):
    store = _store(tmp_path)
    body = "初稿" * PREVIEW_CHARS
    store.upsert_record(LocalRecordInput("note", "a", "甲", body, record_id="a"))
    store.upsert_records([
        LocalRecordInput("note", "a", "甲", "摘要", record_id="a"),
        LocalRecordInput("note", "b", "乙", body, record_id="b"),
    ])
    assert store.get_record("a").content == "摘要"
    assert store.get_record("b").content == body


def test_ordinary_export_retains_existing_copy_and_clears_only_confirmed_version(tmp_path):
    store = _store(tmp_path)
    for rid in ("old", "fresh"):
        store.upsert_record(LocalRecordInput("note", rid, rid, "本次正文", record_id=rid))
    previous = store._content_file("old")
    previous.parent.mkdir(exist_ok=True, parents=True)
    previous.write_bytes(b"old")
    previous.chmod(0o600)
    with pytest.raises(short_body_export.BodyExportIncomplete) as caught:
        short_body_export.export_local_store_bodies(store.db_path, clear_db_bodies=True)
    assert caught.value.retained == 1 and caught.value.reasons == {"differs": 1}
    assert kept_bytes(previous) == b"old"
    assert kept_bytes(store._content_file("fresh")) == "本次正文".encode()
    with store._connection() as conn:
        assert [r[0] for r in conn.execute("SELECT record_id FROM ls_body_revision")] == ["old"]


def test_workspace_export_counts_same_size_preexisting_copy_without_overwriting(tmp_path):
    import json
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage import schema
    from agent_py_agent.agent.local_storage import short_body_inventory as body_inventory

    store = _store(tmp_path)
    store.upsert_record(LocalRecordInput("note", "same", "项目", "新", record_id="same"))
    previous = store._content_file("same")
    previous.parent.mkdir(parents=True, exist_ok=True)
    previous.write_bytes("旧".encode())
    previous.chmod(0o600)
    root = tmp_path.resolve() / "owners/local/main"
    cursor = {"epoch": "demo", "pending": None}
    with store._connection() as conn:
        body_inventory.start(conn, cursor)
        schema._write_local_state(conn, short_body_export.SHORT_BODY_CURSOR, json.dumps(cursor))
        conn.commit()
        value = short_body_export.workspace_value(store.db_path, conn)
    workspace = SimpleNamespace(key=short_body_export.workspace_key(root, store.db_path), revision=1, value=value)
    with pytest.raises(short_body_export.BodyExportIncomplete) as caught:
        short_body_export.export_workspace(root, workspace, "demo-batch", epoch="demo", verify_only=False)
    assert caught.value.retained == 1 and caught.value.reasons == {"preexisting_unverified": 1}
    assert kept_bytes(previous) == "旧".encode()
    with store._connection() as conn:
        assert bytes(conn.execute("SELECT bytes FROM ls_body WHERE record_id=?", ("same",)).fetchone()[0]) == "新".encode()
