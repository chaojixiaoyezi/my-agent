"""真实保全拍可修复旧候选读索引，同时保留候选源和待完成的清理记录。"""
from __future__ import annotations

import hashlib
import json

import pytest

from agent_py_agent.agent.memory_store.candidate_ledger import (
    candidate_records_directory,
    manifest_text,
    read_manifest,
)
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
from agent_py_agent.tests.test_memory_candidates import candidate
from agent_py_agent.tests.test_r8_candidate_pin_stream import _ledger


def _record_bytes(item):
    return (json.dumps(item.to_record(), sort_keys=True) + "\n").encode()


def _history_with_cleanup(path, item):
    """模拟清单已发表、物理清理尚未完成时启动保全。"""
    records = candidate_records_directory(path)
    old_row = _record_bytes(candidate(1))
    old_name = hashlib.sha256(old_row).hexdigest() + ".row"
    old_path = records / old_name
    old_path.write_bytes(old_row)
    raw = (json.dumps([old_name]) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()
    cleanup_path = records / (digest + ".cleanup")
    cleanup_path.write_bytes(raw)
    cleanup = {"sha256": digest, "byte_length": len(raw), "ref": cleanup_path.name}
    manifest = read_manifest(path)
    path.write_text(manifest_text(manifest["root"], manifest["count"], cleanup))
    assert CandidateService(path).readonly_get(item.candidate_id).candidate_id == item.candidate_id
    return {file: file.read_bytes() for file in records.rglob("*") if file.is_file()}, cleanup


@pytest.mark.parametrize("layout", ["indexed-v2", "legacy-jsonl"])
def test_real_owner_hold_tick_publishes_index_without_candidate_history_deletion(tmp_path, layout, monkeypatch):
    from agent_py_agent.agent.memory_store import candidate_page_index, candidates

    item = candidate(0)
    if layout == "indexed-v2":
        home, path = _ledger(tmp_path, 0)
        service = CandidateService(path)
        # 用真实候选写者生成含旧索引计数、尚未含新分页索引的 v2 格式。
        with monkeypatch.context() as legacy:
            legacy.setattr(candidate_page_index, "plan_page_index", lambda _rows, root, _changes: root)
            with service._locked_candidates():
                candidates._write_candidates_unlocked(path, [item], admission=candidates._NullAdmission())
        originals, cleanup = _history_with_cleanup(path, item)
    else:
        home = ensure_my_agent_home(tmp_path / "home")
        path = home.owner_memory_candidates_jsonl
        raw = _record_bytes(item)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        originals, cleanup = {path: raw}, None
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()))
    service = CandidateService(path)
    with pytest.raises(candidates.CandidateIndexUnavailableError) as warming:
        service.readonly_page(limit=1)
    assert warming.value.error_code == "CANDIDATE_INDEX_WARMING"

    report = run_owner_retention_if_due(home, now=200_000)

    assert report.ran and report.apply_outcome == "legal_hold"
    assert tuple(row.candidate_id for row in service.readonly_page(limit=1).rows) == (item.candidate_id,)
    assert service.readonly_get(item.candidate_id).candidate_id == item.candidate_id
    assert all(file.read_bytes() == original for file, original in originals.items())
    if cleanup is not None:
        current = read_manifest(path)
        assert current["count"] == 1
        assert current["cleanup"] == cleanup
    else:
        assert read_manifest(path) is None
