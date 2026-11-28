"""正式记忆访问刷盘成功后只消费等值旧快照。"""
import pytest

from agent_py_agent.agent.memory_store import jsonl


def memory(tmp_path):
    result = jsonl.JsonlMemory(tmp_path / "owner" / "memory.jsonl")
    record = result.add("fact", "temporary fact")
    result._pending_access = {record.entry_id: 1.0, "inactive": 2.0}
    return result, record


def test_empty_snapshot_zero_writes_and_no_source_needed(tmp_path):
    mem = jsonl.JsonlMemory(tmp_path / "memory.jsonl")
    assert mem.flush_access_events() == 0 and not mem.path.exists()


def test_flush_once_deletes_only_equal_snapshot_including_inactive(tmp_path, monkeypatch):
    mem, record = memory(tmp_path)
    original, calls = jsonl.write_private_text_file_atomic_unlocked, []

    def write(path, text, **options):
        calls.append((path, options))
        assert mem._pending_access == {record.entry_id: 1.0, "inactive": 2.0}
        mem._pending_access[record.entry_id] = 3.0
        return original(path, text, **options)

    monkeypatch.setattr(jsonl, "write_private_text_file_atomic_unlocked", write)
    assert mem.flush_access_events() == 1
    assert len(calls) == 1 and calls[0][0] == mem.path
    assert mem._pending_access == {record.entry_id: 3.0}
    assert mem.all()[0].last_accessed_at >= 1.0
    assert mem.all()[0].version == record.version and mem.all()[0].content == record.content


def test_physical_write_failure_keeps_pending_and_file(tmp_path, monkeypatch):
    mem, _ = memory(tmp_path)
    original = mem.path.read_bytes()
    pending = dict(mem._pending_access)
    failure = PermissionError("physical write refused")

    def denied(*args, **kwargs):
        raise failure

    monkeypatch.setattr(jsonl, "write_private_text_file_atomic_unlocked", denied)
    with pytest.raises(PermissionError) as caught:
        mem.flush_access_events()
    assert caught.value is failure
    assert mem._pending_access == pending and mem.path.read_bytes() == original
