"""同一临时用户的已入库会话：可恢复回收、续扫及正常恢复。"""
import hashlib
from pathlib import Path

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.memory_store import retention_apply
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_json, put_kept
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
