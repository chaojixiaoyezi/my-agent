"""1002：用单个临时用户的普通合成记录，数同次读取、验证下次唤醒。"""
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from unittest.mock import patch

from agent_py_agent.agent.assets import workspace_assets
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.memory_store import _jsonl_indexing
from agent_py_agent.agent.memory_store.generation_manifest import MemoryGenerationStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup


def _write_legacy(path):
    row = MemoryRecord("user", "orchard map", entry_id="orchard-id", kind="fact", created_at=1, updated_at=1,
                       attributes={"origin": "user_explicit", "scope_type": "personal", "scope_key": "personal"})
    path.write_text(json.dumps(asdict(row)) + "\n", encoding="utf-8")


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
        _write_legacy(path)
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


def test_authority_budget_preserves_both_control_samples(tmp_path):
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    store = MemoryGenerationStore(memory.path)
    with patch.object(_jsonl_indexing, "_scan_stamp", wraps=_jsonl_indexing._scan_stamp) as observed:
        rows, coverage = _jsonl_indexing.bounded_authority_records(memory, max_records=10, max_bytes=16384)
    samples = Counter(args.args[0] for args in observed.call_args_list)
    assert samples[store.manifest_path] == samples[memory.path] == samples[store.tombstones.path] == 2
    assert rows == [] and coverage["partial"] is False


def test_next_wakeup_reads_legacy_record_published_by_another_thread(tmp_path):
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    with sqlite_wakeup():
        rows, _ = _jsonl_indexing.bounded_authority_records(memory, max_records=10, max_bytes=16384)
        assert rows == []
    with ThreadPoolExecutor(max_workers=1) as writer:
        writer.submit(_write_legacy, memory.path).result()
    with sqlite_wakeup():
        rows, coverage = _jsonl_indexing.bounded_authority_records(memory, max_records=10, max_bytes=16384)
    assert [(row.entry_id, row.content) for row in rows] == [("orchard-id", "orchard map")]
    assert coverage["partial"] is False and coverage["scanned_bytes"] == memory.path.stat().st_size


def test_empty_display_does_not_consult_unused_generation_marker(tmp_path):
    overlay = workspace_assets.WorkspaceAssetOverlay(owner_home=tmp_path)
    with patch.object(workspace_assets, "asset_generation_marker", wraps=workspace_assets.asset_generation_marker) as markers:
        assert overlay.committed_catalog_view("script") == ([], True)
        assert workspace_assets.committed_monitor_badges(tmp_path, allow_stale=True) == []
        assert markers.call_count == 0
        assert overlay.catalog_assets("script") == []
        assert workspace_assets.committed_monitor_badges(tmp_path) == []
        assert markers.call_count == 2


def test_display_reads_newly_committed_script_next_wakeup(tmp_path):
    overlay = workspace_assets.WorkspaceAssetOverlay(owner_home=tmp_path)
    with sqlite_wakeup():
        assert overlay.committed_catalog_view("script") == ([], True)

    def publish():
        ScriptStore(tmp_path).save_script(AssetDescriptor("orchard", "script", "Orchard notes"), "print('orchard')\n")

    with ThreadPoolExecutor(max_workers=1) as writer:
        writer.submit(publish).result()
    with sqlite_wakeup(), patch.object(workspace_assets, "asset_generation_marker",
                                       wraps=workspace_assets.asset_generation_marker) as markers:
        rows, complete = overlay.committed_catalog_view("script")
    assert complete and [row["id"] for row in rows] == ["orchard"] and "code" not in rows[0]
    assert markers.call_count == 1
