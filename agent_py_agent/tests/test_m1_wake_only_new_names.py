"""写后核对既有 SQL 名与目录：只校验陌生的 JSON 名，已有正文不重新定位。"""
import json

from agent_py_agent.agent.conversation import ConversationStore, store_wakes, thread_ready_index


def test_name_validation_and_locator_visit_only_actual_changes(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "u", "channel": "internal",
                                          "channel_conversation_id": "chat", "channel_user_id": "u"})
    queue = store.storage.wake_queue_dir / "urgent"

    def publish():
        return store.wakes.raise_signal({"thread_id": thread.thread_id, "urgency": "urgent"}).wake_signal_id

    def read():
        rows, errors = store.wakes.pending_report(thread_id=thread.thread_id, limit=0)
        assert not errors
        return {row.wake_signal_id for row in rows}

    kept, removed = publish(), publish()
    assert read() == {kept, removed}
    validate, locate = thread_ready_index._canonical_scan_name, thread_ready_index._locator
    validated, located = [], []

    def count_name(name, pattern):
        validated.append(name)
        return validate(name, pattern)

    def count_locate(indexes, index, path, *args):
        located.append(path.name)
        return locate(indexes, index, path, *args)

    original = store_wakes.write_json_file_atomic

    def publish_together(path, data, *args, **kwargs):
        original(path, data, *args, **kwargs)
        (queue / (removed + ".json")).unlink()
        (queue / "wake-neighbor.json").write_text(json.dumps(dict(data, wake_signal_id="wake-neighbor")))
        (queue / "ordinary.tmp").touch()

    with monkeypatch.context() as m:
        m.setattr(store_wakes, "write_json_file_atomic", publish_together)
        created = publish()
    monkeypatch.setattr(thread_ready_index, "_canonical_scan_name", count_name)
    monkeypatch.setattr(thread_ready_index, "_locator", count_locate)
    assert read() == {kept, created, "wake-neighbor"}
    changed = sorted([created + ".json", "wake-neighbor.json"])
    assert sorted(validated) == changed
    assert sorted(located) == changed
    validated.clear()
    located.clear()
    assert read() == {kept, created, "wake-neighbor"}
    assert (validated, located) == ([], [])
