"""1002：用单个临时用户的普通合成记录，数同次读取、验证下次唤醒。"""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from unittest.mock import patch

from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup


def test_unmigrated_query_reads_manifest_once(tmp_path):
    index = MemoryReadIndex(tmp_path / "memory.jsonl")
    with patch.object(index.store, "manifest", wraps=index.store.manifest) as manifests:
        rows, coverage = index.query("orchard")
    assert (rows, coverage) == ([], {"status": "unmigrated", "indexed_records": 0, "total_records": None})
    assert manifests.call_count == 1


def test_next_wakeup_sees_published_generation_and_index(tmp_path):
    path = tmp_path / "memory.jsonl"
    index = MemoryReadIndex(path)

    def publish_generation():
        row = MemoryRecord("user", "orchard map", entry_id="orchard-id", kind="fact", created_at=1, updated_at=1,
                           attributes={"origin": "user_explicit", "scope_type": "personal", "scope_key": "personal"})
        path.write_text(json.dumps(asdict(row)) + "\n", encoding="utf-8")
        JsonlMemory(path).migrate_tiers()

    with ThreadPoolExecutor(max_workers=1) as writer:
        with sqlite_wakeup():
            assert index.query("orchard")[1]["status"] == "unmigrated"
        writer.submit(publish_generation).result()
        with sqlite_wakeup(), patch.object(index, "_connect", wraps=index._connect) as opens:
            rows, coverage = index.query("orchard")
        assert rows == [] and coverage["status"] == "missing" and coverage["total_records"] == 1
        assert opens.call_count == 1
        writer.submit(JsonlMemory(path).rebuild_read_index).result()
        with sqlite_wakeup():
            rows, coverage = index.query("orchard")
    assert coverage["status"] == "complete" and [row["id"] for row in rows] == ["orchard-id"]
