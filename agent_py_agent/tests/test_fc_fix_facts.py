"""普通合成数据：调用索引、快照及受支持的读取窗口。"""
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.memory_archive import compact_runtime_handoff as handoff
from agent_py_agent.agent.memory_archive import tool_output_retention as retention
from agent_py_agent.agent.observability import task_call_retention as calls
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.user_space import context_bundle as bundles
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_json, put_kept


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


def test_normal_multibyte_kept_pages_resume_with_the_same_version(tmp_path, monkeypatch):
    from unittest.mock import Mock

    root = (tmp_path / "owners/local/main").resolve()
    path = root / "memory_archive/runtime_facts/fact-1/task.json"
    raw = ("一行正文\r\n" * 24000).encode("utf-8")
    with kept_files.writable_process_scope():
        put_kept(path, raw)
        calls_seen = []
        read_slice = kept_files.read_slice

        def observed(path, offset, max_bytes):
            calls_seen.append((offset, max_bytes))
            return read_slice(path, offset, max_bytes)

        monkeypatch.setattr(kept_files, "read_slice", observed)
        full = Mock(wraps=kept_files.read_with_stat)
        monkeypatch.setattr(kept_files, "read_with_stat", full)
        tool = ReadFileTool(root, 128)
        first = tool.execute({"path": str(path), "start_line": 1, "end_line": 1})
        assert first.ok and "1: 一行正文" in first.output
        assert calls_seen and max(size for _, size in calls_seen) < len(raw)
        checkpoint = first.result_envelope["decode_checkpoint"]
        calls_seen.clear()
        second = ReadFileTool(root, 128).execute({"path": str(path), "checkpoint": checkpoint, "end_line": 2})
        assert sum(size for _, size in calls_seen) < len(raw)
        assert second.ok and "2: 一行正文" in second.output
        assert second.result_envelope["file_version"] == first.result_envelope["file_version"]
        chars = tool.execute({"path": str(path), "offset": 5, "max_chars": 4})
        assert chars.ok and "一行正文" in chars.output
        assert not any(call.args and call.args[0] == path for call in full.call_args_list)
        put_kept(path, raw + "更新\n".encode("utf-8"))
        changed = tool.execute({"path": str(path), "checkpoint": checkpoint, "end_line": 2})
        assert changed.error_code == "CURSOR_SOURCE_CHANGED"
        assert changed.result_envelope["reason"] == "file_id"


def test_scoped_fact_checks_length_then_reads_its_one_window(tmp_path, monkeypatch):
    root = (tmp_path / "owners/local/main").resolve()
    path = root / "memory_archive/runtime_facts/fact-1/task.json"
    raw = '{"title":"合成记录"}'.encode("utf-8")
    with kept_files.writable_process_scope():
        put_kept(path, raw)
        calls_seen = []
        read_slice = kept_files.read_slice

        def observed(path, offset, max_bytes):
            calls_seen.append((offset, max_bytes))
            return read_slice(path, offset, max_bytes)

        monkeypatch.setattr(kept_files, "read_slice", observed)
        assert handoff.read_scoped_fact_text(path, root) == raw.decode("utf-8")
        assert calls_seen == [(0, len(raw))]


def test_snapshot_prepares_without_write_transaction_and_keeps_published_fields(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    request = bundles.MainContextBundleRequest(root=tmp_path, home_paths=home, user_prompt="合成记录",
                                                request_id="scope-one", artifact_refs=("before",),
                                                tool_index_marks={"first": [1, 2, 3]})
    with kept_files.writable_process_scope():
        baseline = bundles.build_main_context_bundle(request)
        path = Path(baseline.json_path)
        assert kept_bytes(path).decode() == json.dumps(baseline.bundle, ensure_ascii=False, indent=2, sort_keys=True)
        state = []
        render = bundles.render_prompt_section

        def publish_while_rendering(bundle, *, json_path):
            state.append(kept_files.open_transaction(kept_files.db_path_for_root(home.owner_home_dir, "user")))
            if len(state) == 1:
                previous = kept_json(path)
                previous["artifact_refs"]["items"].append({"ref": "produced", "source": "tool_output_index"})
                previous["artifact_refs"]["collection_phase"] = "post_tool_loop"
                previous["tool_index_marks"]["published"] = [4, 5, 6]
                put_kept(path, previous)
            return render(bundle, json_path=json_path)

        monkeypatch.setattr(bundles, "render_prompt_section", publish_while_rendering)
        saved = bundles.build_main_context_bundle(replace(request, artifact_refs=("incoming",)))
        assert state and all(tx is None for tx in state)
        assert kept_json(path) == saved.bundle
        assert saved.bundle["tool_index_marks"]["published"] == [4, 5, 6]
        refs = saved.bundle["artifact_refs"]
        assert refs["collection_phase"] == "post_tool_loop"
        assert [item["ref"] for item in refs["items"]] == ["before", "produced", "incoming"]
