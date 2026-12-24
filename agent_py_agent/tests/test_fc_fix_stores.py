"""Same-owner synthetic store continuity and ordinary pagination."""
from pathlib import Path

from agent_py_agent.agent.local_storage import PREVIEW_CHARS, LocalRecordInput, LocalStore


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
