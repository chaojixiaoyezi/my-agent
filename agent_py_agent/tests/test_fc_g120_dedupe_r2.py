"""临时热索引的真实 SQL 计数及普通幂等追加。"""
import hashlib
import json
from contextlib import contextmanager

from agent_py_agent.agent.conversation import ConversationStore, message_scan
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.tests.support.curator_scan_cases import encode_row


def test_projected_dedupe_reads_the_matching_head_and_slot_in_one_query(tmp_path, monkeypatch):
    path = tmp_path / "thread-message.jsonl"
    entry = MessageLogEntry("first", path.stem, "assistant", "重复核对", metadata={"dedupe_key": "same"})
    raw = encode_row(entry.to_dict())
    path.write_bytes(raw)
    source = message_scan._path_generation(path)
    address = (0, len(raw), hashlib.sha256(raw).digest())
    key = message_scan._key_digest("same")
    with message_scan._hot_dedupe_db(path, create=True) as db:
        db.execute("INSERT INTO dedupe_head VALUES (1,?,?)", (1, json.dumps(source)))
        db.execute("INSERT INTO dedupe_rows VALUES (?,?,?,?,?)", (1, key, *address))
        db.execute("INSERT INTO dedupe_rows VALUES (?,?,?,?,?)", (0, key, 0, 1, b"old"))
    queries = []
    original = message_scan._hot_dedupe_db

    @contextmanager
    def observed_db(*args, **kwargs):
        with original(*args, **kwargs) as db:
            db.set_trace_callback(queries.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    monkeypatch.setattr(message_scan, "_hot_dedupe_db", observed_db)
    for observed_source, lookup, expected in (
        (source, "same", (True, address)),
        (source, "new", (True, None)),
        ((*source[:2], source[2] + 1, *source[3:]), "same", (False, None)),
    ):
        queries.clear()
        assert message_scan._projected_dedupe(path, observed_source, lookup) == expected
        assert len([query for query in queries if query.startswith("SELECT ")]) == 1


def test_normal_dedupe_append_preserves_original_message_bytes(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create(canonical_user_id="dedupe-synthetic")
    path = store.storage.message_path(thread.thread_id)
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "同一消息"}
    first = store.messages.append_once(request, dedupe_key="first")
    original = path.read_bytes()
    assert store.messages.append_once(request, dedupe_key="first") == first
    assert path.read_bytes() == original
    second = store.messages.append_once({**request, "content": "下一条"}, dedupe_key="second")
    assert path.read_bytes().startswith(original)
    assert path.read_bytes().count(b"\n") == 2
    assert store.messages.recent_report(thread.thread_id, limit=2) == ([first, second], [])
