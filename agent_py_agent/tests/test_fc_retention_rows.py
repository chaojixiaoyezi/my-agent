"""同一临时用户的已入库会话：可恢复回收、续扫及正常恢复。"""
import hashlib
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.memory_store import conversation_rows, retention_apply, retention_scan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.context_bundle import _kept_day_latest_bundle_path
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_json, put_kept
from agent_py_agent.tests.test_cat3_thread_ledger_segments import _request
from agent_py_agent.tests.test_rework_r9_conversation_transcript_retention import (
    NOW,
    OLD,
    _apply_completed,
    _conversation_action,
    _owner,
    _plan_completed,
)


@pytest.fixture(autouse=True)
def _writable_owner():
    with kept_files.writable_process_scope(True):
        yield


def _unbound_conversation(tmp_path):
    home, service = _owner(tmp_path)
    root = Path(home.owner_home_dir) / "conversations"
    store = ConversationStore(root)
    thread = store.threads.get_or_create({
        "canonical_user_id": "sample", "channel": "internal", "channel_conversation_id": "chat",
        "channel_user_id": "sample", "now": OLD,
    })
    for name in ("channel_bindings.json", "user_latest_threads.json"):
        path = root / name
        put_kept(path, {key: value for key, value in kept_json(path).items() if value != thread.thread_id})
    return home, service, store, thread


def test_recoverable_trash_keeps_exact_usage(tmp_path):
    _, service, store, thread = _unbound_conversation(tmp_path)
    event = store.model_usage.append_once(_request(thread.thread_id, 1))
    outcome = _conversation_action(_apply_completed(service, now=NOW), thread.thread_id)
    assert outcome.status == "trashed"
    assert store.model_usage.events_report(thread.thread_id) == ([event], [])

def test_committed_restore_twin_is_ready_for_tail_cleanup(tmp_path):
    _, _, store, thread = _unbound_conversation(tmp_path)
    relative = Path("threads") / f"{thread.thread_id}.json"
    root = store.storage.root
    payload = tmp_path / "archive" / "payload"
    copy = payload / relative
    copy.parent.mkdir(parents=True)
    body = kept_bytes(root / relative)
    copy.write_bytes(body)
    members = {str(relative): hashlib.sha256(body).hexdigest()}
    assert retention_apply._curator_restore_transfers(
        payload, root, relative, members, True, has_intent=True,
    ) == []
    assert copy.read_bytes() == kept_bytes(root / relative) == body

def test_retention_protects_the_snapshot_selected_by_the_reader(tmp_path):
    home, _ = _owner(tmp_path)
    root = Path(home.owner_home_dir) / "memory_archive/snapshots/context_bundles"
    day = root / "2024-01-01"
    first, latest = day / "z.json", day / "a.json"
    stamp = int(OLD * 1_000_000_000)
    put_kept(first, {"id": "first"}, mtime_ns=stamp)
    put_kept(latest, {"id": "old-version"}, mtime_ns=stamp)
    put_kept(latest, {"id": "new-version"}, mtime_ns=stamp)
    assert _kept_day_latest_bundle_path(day / "latest_context_bundle.json") == latest
    ctx = retention_scan._RetentionScanContext(home, None, retention_scan.MemoryRetentionPolicy(), (), NOW)
    actions, kept = retention_scan._snapshot_retention_actions(ctx, root)
    assert latest in kept and {action.path for action in actions} == {first}

def test_budget_shrinks_before_cached_final_window_is_consumed(tmp_path):
    threads = Path(_owner(tmp_path)[0].owner_home_dir) / "conversations/threads"
    ctx = retention_scan._RetentionScanContext(None, None, None, (), NOW)
    ctx.scan_cursor["c"] = {"after": "", "window": ["a.json", "b.json"], "window_complete": True}
    ctx.scan_budget = RetentionScanBudget(1, 1, float("inf"))
    assert list(retention_scan._kept_budgeted_thread_paths(ctx, threads, "c")) == [threads / "a.json"]
    assert ctx.scan_partial and ctx.scan_cursor["c"]["window"] == ["b.json"]
    ctx.scan_budget = RetentionScanBudget(1, 1, float("inf"))
    assert list(retention_scan._kept_budgeted_thread_paths(ctx, threads, "c")) == [threads / "b.json"]
    assert "c" not in ctx.scan_cursor


def test_a_slice_reads_no_more_bytes_than_it_may_and_leaves_a_giant_alone(tmp_path):
    """一片只读得起这么多字节：大到一整片都装不下的那一份原样留着、报出来，其余的分几片看完，一份不漏。"""
    threads = Path(_owner(tmp_path)[0].owner_home_dir) / "conversations/threads"
    for name, size in (("a.json", 300), ("b.json", 5000), ("c.json", 300), ("d.json", 300)):
        put_kept(threads / name, {"title": "x" * size})
    ctx, seen, slices = retention_scan._RetentionScanContext(None, None, None, (), NOW), [], 0
    while slices == 0 or "c" in ctx.scan_cursor:
        slices += 1
        budget = ctx.scan_budget = RetentionScanBudget(100, 700, float("inf"))
        page = list(retention_scan._kept_budgeted_thread_paths(ctx, threads, "c"))
        assert page and sum(len(kept_bytes(path)) for path in page) == budget.size <= budget.max_bytes
        seen += [path.name for path in page]
    assert seen == ["a.json", "c.json", "d.json"] and slices == 2
    assert [(error.error_code, Path(error.path).name) for error in ctx.errors] == [
        ("MEMORY_RETENTION_SCAN_ENTRY_TOO_LARGE", "b.json")]
    assert len(kept_bytes(threads / "b.json")) > 5000


def test_pin_directory_page_reads_each_matching_family_once(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path)
    directory = Path(home.owner_home_dir) / "conversations/threads"
    for name in ("a.json", "b.json"):
        put_kept(directory / name, {"id": name})
    calls = []
    listing_page = kept_files.listing_page

    def observed(path, pattern, *, after, limit, families):
        calls.append((after, limit))
        return listing_page(path, pattern, after=after, limit=limit, families=families)

    monkeypatch.setattr(kept_files, "listing_page", observed)
    assert retention_scan._kept_directory_page(directory, "*.json", after="", limit=1) == (["a.json"], False)
    assert calls == [("", 1)]

@pytest.mark.parametrize("relative", ["conversations", "workspace/runtime/workspaces/draft/conversations"])
def test_root_discovery_includes_database_only_thread(tmp_path, relative):
    home, _ = _owner(tmp_path)
    root = Path(home.owner_home_dir) / relative
    path = root / "threads/sample.json"
    put_kept(path, {"thread_id": "sample"})
    assert not path.is_file()
    assert root.resolve() in retention_scan._conversation_roots(home, ())

def test_database_only_fact_is_pinned_by_its_internal_task_id(tmp_path):
    home, _ = _owner(tmp_path)
    owner = Path(home.owner_home_dir)
    fact = owner / "memory_archive/runtime_facts/request-a/task.json"
    put_kept(fact, {"source": "runtime_fact_source", "runtime_progress": {"task_id": "held-task"}})
    assert not fact.is_file()
    errors = []
    assert retention_scan._RetentionPins(owner, ids={"held-task"}).protects(fact, errors)
    assert not retention_scan._RetentionPins(owner, ids={"other-task"}).protects(fact, errors)
    assert errors == []

def test_pending_guidance_preserves_an_old_unbound_conversation(tmp_path):
    home, _, store, thread = _unbound_conversation(tmp_path)
    store.guidance.append({"target_type": "thread", "target_id": thread.thread_id, "message": "继续核对"})
    policy = retention_scan.MemoryRetentionPolicy(conversation_days=30)
    ctx = retention_scan._RetentionScanContext(home, None, policy, (store.storage.root,), NOW)
    actions = retention_scan._conversation_actions(
        home=home, policy=policy, held_task_ids=frozenset(), roots=ctx.conversation_roots,
        now=NOW, errors=ctx.errors, context=ctx,
    )
    assert all(action.record_id != thread.thread_id for action in actions)
    assert ctx.held_conversations == {"pending_guidance": 1} and ctx.errors == []


def test_unsettled_session_task_keeps_both_parties(tmp_path):
    _, _, store, thread = _unbound_conversation(tmp_path)
    store.session_tasks.create(SessionTaskDraft(thread.thread_id, "thread-receiver", "核对样例"), now=OLD)
    assert conversation_rows.open_session_task_parties(store) == {thread.thread_id, "thread-receiver"}

def test_schema_thread_references_have_an_explicit_owner_or_exclusion(tmp_path):
    home, _ = _owner(tmp_path)
    owner = Path(home.owner_home_dir)
    put_kept(owner / "conversations/threads/schema-sample.json", {"thread_id": "schema-sample"})

    def schema_columns(conn):
        return conn.execute(
            "SELECT t.name,p.name FROM sqlite_schema AS t,pragma_table_info(t.name) AS p WHERE t.type='table'"
        ).fetchall()

    columns = {}
    for table, column in kept_files.peek(owner, schema_columns):
        columns.setdefault(table, set()).add(column)
    registered = conversation_rows.CONVERSATION_TABLES
    for name, family in registered.items():
        assert {family.scope_column, family.identity_column} <= columns[name]
    candidates = {
        name for name, fields in columns.items()
        if any(k in {"thread", "thread_id", "target_id", "transcript_key"} or k.endswith("_thread_id") for k in fields)
    }
    assert candidates <= registered.keys() | conversation_rows.NON_CONVERSATION_TABLES.keys()

@pytest.mark.parametrize("witnessed", [True, False], ids=["current-receipt", "older-file-only-receipt"])
def test_permanent_purge_only_consumes_the_witnessed_threads_usage(tmp_path, witnessed, monkeypatch):
    _, service, store, thread = _unbound_conversation(tmp_path)
    event = store.model_usage.append_once(_request(thread.thread_id, 1))
    sibling = store.threads.get_or_create({
        "canonical_user_id": "sample", "channel": "internal", "channel_conversation_id": "current-chat",
        "channel_user_id": "sample", "now": NOW.timestamp(),
    })
    sibling_event = store.model_usage.append_once(_request(sibling.thread_id, 2))
    moved = _conversation_action(_apply_completed(service, now=NOW), thread.thread_id)
    assert moved.status == "trashed" and store.model_usage.events_report(thread.thread_id) == ([event], [])
    if not witnessed:
        marker = moved.destination / "tombstone.json"
        older = kept_json(marker)
        del older["usage_rows"]
        put_kept(marker, older)
    counts = Counter()
    apply_page = service.apply

    def collect_page(**kwargs):
        report = apply_page(**kwargs)
        counts.update(report.held_conversations)
        return report

    monkeypatch.setattr(service, "apply", collect_page)
    report = _apply_completed(service, now=NOW + timedelta(days=31))
    [purge] = [action for action in report.actions if action.path == moved.destination]
    assert purge.status == "deleted" and not moved.destination.exists()
    assert purge.removed_usage_rows == int(witnessed)
    assert purge.preservation_reason == (
        "other_row_families_not_witnessed" if witnessed else "retirement_has_no_usage_row_witness"
    )
    assert counts[purge.preservation_reason] == 1
    assert store.model_usage.events_report(thread.thread_id) == ([] if witnessed else [event], [])
    assert store.model_usage.events_report(sibling.thread_id) == ([sibling_event], [])

def test_live_plan_finds_an_expired_thread_in_a_database_only_workspace(tmp_path):
    home, service = _owner(tmp_path)
    root = Path(home.owner_workspace_dir) / "runtime/workspaces/records-only/conversations"
    thread = ConversationThread(thread_id="thread-retired", canonical_user_id="sample", updated_at=OLD)
    put_kept(root / "threads/thread-retired.json", thread.to_dict())
    assert not (root / "threads/thread-retired.json").exists()
    report = _plan_completed(service, now=NOW)
    assert any(action.path == root / "threads/thread-retired.json" for action in report.actions), report.errors
