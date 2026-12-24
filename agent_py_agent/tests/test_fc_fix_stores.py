"""Same-owner synthetic store continuity and ordinary pagination."""
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import (
    PREVIEW_CHARS,
    LocalRecordInput,
    LocalStore,
    short_body_export,
)
from agent_py_agent.agent.local_storage import short_body_inventory as inventory
from agent_py_agent.agent.owner_activity_index import (
    ActivityMergeConflict,
    OwnerActivityIndex,
    export_owner_activity_to_legacy,
)
from agent_py_agent.agent.subagents.services.persistence import locator_hygiene
from agent_py_agent.agent.user_space import kept_files, owner_maintenance
from agent_py_agent.tests import test_fc_subagent_stores_on_first_use as first_use
from agent_py_agent.tests.kept_helpers import kept_bytes, put_kept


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


def test_activity_copies_facts_and_independently_newest_deadline(tmp_path):
    legacy_path = tmp_path / "old" / "owner_activity.sqlite3"
    gateway_path = tmp_path / "gw" / "gateway_state.sqlite3"
    owner = ("local", "user", "desk")
    legacy, live = OwnerActivityIndex(legacy_path), OwnerActivityIndex(gateway_path)
    legacy.note_facts(owner, True, False, revision=8)
    live.note_facts(owner, False, True, revision=2)
    legacy.note_deadline(owner, "scheduler_due", 100, revision=4)
    live.note_deadline(owner, "scheduler_due", None, revision=6)
    legacy.note_activity(owner, 50)
    live.note_activity(owner, 60)
    with kept_files.transaction(gateway_path.parent, scope="gateway") as conn:
        index = OwnerActivityIndex(gateway_path, legacy_path=legacy_path)
        assert legacy_path.exists()
        assert conn.execute("SELECT facts_revision FROM gw_owner_activity").fetchone()[0] == 8
    row = index.row(owner)
    assert row["hard_facts"] == 1 and row["next_job_due_at"] is None
    assert row["deadline_revisions"]["scheduler_due"] == 6 and row["last_activity_at"] == 60
    assert not legacy_path.exists()


def test_activity_keeps_source_for_two_observations_at_the_same_revision(tmp_path):
    legacy_path, gateway_path = tmp_path / "activity.sqlite3", tmp_path / "gw/gateway_state.sqlite3"
    owner = ("local", "user", "desk")
    legacy, live = OwnerActivityIndex(legacy_path), OwnerActivityIndex(gateway_path)
    legacy.note_facts(owner, True, False, revision=9)
    live.note_facts(owner, False, True, revision=9)
    with pytest.raises(ActivityMergeConflict) as caught:
        OwnerActivityIndex(gateway_path, legacy_path=legacy_path)
    assert caught.value.reasons == {"facts_equal_revision": 1}
    assert legacy.row(owner)["hard_facts"] == 1 and live.row(owner)["hard_facts"] == 0


def test_activity_export_publishes_independent_copy_with_both_deadlines(tmp_path):
    owner = ("local", "user", "desk")
    legacy_path, gateway_path = tmp_path / "old/activity.sqlite3", tmp_path / "gw/gateway_state.sqlite3"
    old, live = OwnerActivityIndex(legacy_path), OwnerActivityIndex(gateway_path)
    old.note_deadline(owner, "scheduler_due", 40, revision=3)
    live.note_deadline(owner, "runtime_wake", 75, revision=8)
    assert export_owner_activity_to_legacy(gateway_path.parent, legacy_path) == 1
    row = OwnerActivityIndex(legacy_path).row(owner)
    assert (row["next_job_due_at"], row["next_wake_at"]) == (40, 75)
    assert row["deadline_revisions"] == {"scheduler_due": 3, "runtime_wake": 8}


def test_empty_workspace_detects_same_owner_index_created_by_another_process(tmp_path):
    home = tmp_path / "owners/local/main"
    home.mkdir(parents=True)
    reader = first_use._service(home)
    assert reader.workspace_has_no_subagents(verify_disk=False)
    subprocess.run([sys.executable, "-c", (
        "from pathlib import Path; import sys; "
        "from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex; "
        "SubagentRunIndex(Path(sys.argv[1])).mark_pending('one')"
    ), str(reader.workspace)], check=True, cwd=Path(__file__).resolve().parents[2])
    assert not reader.workspace_has_no_subagents(verify_disk=False)
    assert reader.run_index.pending_record("one") is not None


def test_archive_and_wake_walk_database_pages_once_in_order(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "owners/local/main"
    root.mkdir(parents=True, mode=0o700)
    threads, wakes = root / "conversations/threads", root / "conversations/wake_queue/normal"
    for name in ("a.json", "b.json", "c.json"):
        put_kept(threads / name, {"id": name})
        put_kept(wakes / name, {"task_id": name})
    page = kept_files.listing_page
    calls = []

    def small_page(directory, pattern, *, after="", limit=2):
        calls.append((directory, after))
        return page(directory, pattern, after=after, limit=limit)

    monkeypatch.setattr(kept_files, "listing_page", small_page)
    archived = []
    monkeypatch.setattr(owner_maintenance, "_archive_page",
                        lambda root, owner, parts, lane, names, failures: archived.extend(names))
    state = {"index": 0, "stores": [("conversations",)], "lane": "threads", "cursor": {}}
    following, used = owner_maintenance._archive_store_page(root, "desk", state, {}, 2)
    assert (following, used) == ({"cursor": {"kept_after": "b.json"}}, 2)
    end, used = owner_maintenance._archive_store_page(root, "desk", {**state, **following}, {}, 2)
    assert (end, used) == ({"lane": "session_tasks", "cursor": {}}, 1)
    assert list(locator_hygiene._kept_wake_names(wakes)) == archived == ["a.json", "b.json", "c.json"]
    assert calls == [(threads, ""), (threads, "b.json"), (wakes, ""), (wakes, "b.json")]


def test_inventory_enrolls_only_committed_versions_from_the_completed_rowid_page(tmp_path):
    store = _store(tmp_path)
    for rid in ("one", "two", "three"):
        store.upsert_record(LocalRecordInput("note", rid, rid, "正文", record_id=rid))
    with store._connection() as conn:
        conn.execute(inventory.INVENTORY_SQL)
        ids = [r[0] for r in conn.execute("SELECT rowid FROM records ORDER BY rowid")]
        cursor = {"entries": 0}
        inventory.track_committed_page(conn, cursor, after=None, through=ids[1])
        assert cursor["entries"] == 2
        assert [r[0] for r in conn.execute("SELECT rid FROM maintenance_short_bodies ORDER BY rid")] == ids[:2]
        inventory.track_committed_page(conn, cursor, after=ids[1], through=ids[2])
        assert cursor["entries"] == 3
