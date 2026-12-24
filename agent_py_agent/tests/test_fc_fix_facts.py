"""普通合成数据：调用索引、快照及受支持的读取窗口。"""
import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

from agent_py_agent.agent.memory_archive import compact_runtime_handoff as handoff
from agent_py_agent.agent.memory_archive import tool_output_retention as retention
from agent_py_agent.agent.observability import task_call_retention as calls
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import put_kept


def test_pack_adoption_preserves_original_until_outer_commit(tmp_path):
    root = tmp_path / "owners/local/main"
    index = root.joinpath(*calls._PACK_INDEX)
    index.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(index)) as db:
        db.executescript(calls._SCHEMA)
        db.execute("INSERT INTO progress VALUES ('batch', 'normal-1')")
        db.commit()
    with kept_files.writable_process_scope(), kept_files.transaction(root, scope="user") as conn:
        assert calls._migrate_legacy_pack_index_if_present(root, timeout=1)
        assert index.is_file()
        assert conn.execute("SELECT value FROM telemetry_progress WHERE key='batch'").fetchone()[0] == "normal-1"
    assert not index.exists()


def test_pack_first_write_uses_remaining_budget_for_each_transaction(tmp_path, monkeypatch):
    root = tmp_path / "owners/local/main"
    index = root.joinpath(*calls._PACK_INDEX)
    index.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(index)) as db:
        db.executescript(calls._SCHEMA)
    now = [0.0]
    waits = []
    transaction = kept_files.transaction

    @contextmanager
    def observed(root, *, scope, durable, wait_ms=None):
        waits.append(wait_ms)
        with transaction(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:
            yield conn
        now[0] += 0.25

    monkeypatch.setattr(calls, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(kept_files, "transaction", observed)
    with kept_files.writable_process_scope(), calls._runtime_pack_db(root, write=True, timeout=1) as pack:
        pack.execute("INSERT INTO progress VALUES ('normal', 'first-write')")
    assert waits == [1000, 750]


def test_end_of_kept_page_resumes_at_first_disk_item(tmp_path):
    root = tmp_path / "owners/local/main"
    facts = root / "memory_archive/runtime_facts"
    budget = SimpleNamespace(max_items=1, remaining_ms=lambda: 25)
    budget.capped = lambda **limits: budget
    request = SimpleNamespace(home=SimpleNamespace(owner_home_dir=root), now=time.time(), budget=budget)
    with kept_files.writable_process_scope():
        put_kept(facts / "kept-one/task.json", {"status": "running"})
        loose = facts / "disk-one/task.json"
        loose.parent.mkdir(parents=True)
        loose.write_text('{"status":"running"}')
        first = retention._retire_runtime_facts(request, 7)
        assert (first["items"], first["cursor"], first["complete"]) == (1, {"facts_after": "disk:"}, False)
        second = retention._retire_runtime_facts(request, 7, first["cursor"])
        assert second["items"] == 1 and second["deleted"] == 0
        assert second["complete"] and second["cursor"]["facts_after"] == ""


def test_partial_guidance_report_keeps_readable_entries_and_coverage(tmp_path, monkeypatch):
    directory = tmp_path / "conversations/guidance"
    directory.mkdir(parents=True)
    row = {"target_id": "task-one", "guidance_id": "ordinary-note", "message": "继续做图"}
    entry = SimpleNamespace(target_id=row["target_id"], guidance_id=row["guidance_id"], to_dict=lambda: row)
    from agent_py_agent.agent.conversation import store as conversation_store

    guidance = SimpleNamespace(is_db_backed_readonly=lambda: True, recent_readonly_report=lambda kind, target, *, limit:
                               ([entry], [{"code": "incomplete_source"}]) if kind == "task" else ([], []))
    store = SimpleNamespace(guidance=guidance)
    monkeypatch.setattr(conversation_store, "ConversationStore", lambda source, *, initialize: store)
    result = handoff.build_runtime_handoff(tmp_path, ["task-one"])
    assert result["source_coverage"]["guidance"] == "partial"
    assert [note["message"] for note in result["recent_guidance"]] == ["继续做图"]
