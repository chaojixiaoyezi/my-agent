"""同一临时用户的已入库会话：可恢复回收、续扫及正常恢复。"""
from pathlib import Path

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.tests.kept_helpers import kept_json, put_kept
from agent_py_agent.tests.test_cat3_thread_ledger_segments import _request
from agent_py_agent.tests.test_rework_r9_conversation_transcript_retention import (
    NOW,
    OLD,
    _apply_completed,
    _conversation_action,
    _owner,
)


def _unbound_conversation(tmp_path):
    home, service = _owner(tmp_path)
    root = Path(home.owner_home_dir) / "conversations"
    store = ConversationStore(root)
    thread = store.threads.get_or_create({"canonical_user_id": "sample", "now": OLD})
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
