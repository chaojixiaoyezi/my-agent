"""同一合成 owner 的真实候选与只保持活节点的分片预算回归。"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from agent_py_agent.agent.memory_store import (
    candidate_node_maintenance,
    retention_scan,
    retention_scan_budget,
)
from agent_py_agent.agent.memory_store.candidate_ledger import (
    candidate_node_name,
    candidate_records_directory,
)
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space.home_layout import home_paths

CURSOR_KEY = "candidate:immutable_nodes"


def _observation(index):
    quote = f"合成分类 {index}。"
    return CandidateObservation(
        candidate_type="long_term_fact",
        content=quote,
        subject_key=f"synthetic.category.{index}",
        scope=MemoryScope("personal", "personal"),
        origin="user_explicit",
        source_message_refs=({
            "message_id": f"local-message-{index}",
            "thread_id": "local-synthetic-thread",
            "role": "user",
            "content_hash": "sha256:" + hashlib.sha256(quote.encode()).hexdigest(),
            "quote": quote,
        },),
        observed_at="2026-12-10T12:00:00+00:00",
        confidence=0.99,
        promotion_target="long_term",
    )


def _live_fixture(tmp_path, frozen):
    home = home_paths(tmp_path / "single-owner")
    path = home.owner_memory_candidates_jsonl
    service = CandidateService(path)
    home.owner_retention_json.write_text(
        json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8",
    )
    originals = service.observe_many([_observation(i) for i in range(192)])
    retention = MemoryRetentionService(home_paths=home, candidates=service)
    for _ in range(160):
        report = retention.apply(now=frozen)
        assert not report.errors
        entry = report.scan_cursor[CURSOR_KEY]
        if entry["status"] == "complete":
            break
    else:
        pytest.fail("原留存入口未形成同一合成 owner 的已提交标记")
    directory = candidate_records_directory(path)
    present = {item.relative_to(directory): item.read_bytes() for item in directory.glob("*/*.json")}
    assert present and len(originals) == 192
    by_shard = Counter(name.parent.name for name in present if candidate_node_name(name.name))
    prefix, forms = sorted(by_shard.items(), key=lambda pair: (-pair[1], pair[0]))[0]
    assert 2 <= forms < retention_scan_budget.RETENTION_SCAN_SLICE_ENTRIES
    return home, service, directory, entry, prefix, present


def test_advancing_ordinary_shard_tail_does_not_restart_physical_proof(tmp_path, monkeypatch, capsys):
    # 固定业务时钟；选择实际多项分片，不依赖某天时间戳刚好散列到哪个前缀。
    later = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    home, service, directory, entry, prefix, originals = _live_fixture(tmp_path, later)
    paths_in_shard = {name.name for name in originals if name.parent.name == prefix}
    loads, pages = [], []
    read_marks = candidate_node_maintenance.read_marks
    directory_page = retention_scan.directory_page
    active = None

    def read(owner, name, size, *, offset=0):
        assert owner == home
        loads.append((name, size, offset))
        return read_marks(owner, name, size, offset=offset)

    def page(root, parts, cursor, limit, **kwargs):
        assert active is not None and 0 < limit <= active.max_entries - active.entries
        actual, following, complete = directory_page(root, parts, cursor, limit, **kwargs)
        assert len(actual) <= limit
        if root == directory and parts == (prefix,):
            pages.append((limit, tuple(actual)))
            assert set(actual) <= paths_in_shard
        return actual, following, complete

    monkeypatch.setattr(candidate_node_maintenance, "read_marks", read)
    monkeypatch.setattr(retention_scan, "directory_page", page)
    progress, errors = {"removed": 0}, []
    consumption = []
    with service._locked_candidates():
        generation, authority_ns = retention_scan._candidate_authority(home, service.path, directory)
        saved = entry["mark"]
        assert saved["head"] == list(generation[1]) and not saved["pending"]
        mark = retention_scan._resume_candidate_mark({
            **saved, "root_page": {"names": [prefix], "complete": True},
            "shard_prefix": "", "shard_page": {},
        }, entry.get("proof"), generation[0])
        for tick in range(3):
            active = retention_scan_budget.RetentionScanBudget.default()
            if tick == 0:
                # 现有本拍条目已用完，只剩一个真实分片名和一个节点的额度。
                active.charge(entries=active.max_entries - 2)
            done = retention_scan._sweep_candidate_nodes(
                home, directory, mark, active, later.timestamp(), authority_ns, progress, errors,
            )
            consumption.append((active.entries, active.max_entries, active.size, active.max_bytes))
            assert active.entries <= active.max_entries and active.size <= active.max_bytes
            if done:
                break
            cursor, previous = retention_scan._candidate_mark_cursor(mark)
            mark = retention_scan._resume_candidate_mark(cursor, previous, generation[0])

    assert done and not errors and progress["removed"] == 0
    assert not any(len(names) == 0 for _, names in pages[:1])
    assert paths_in_shard == {name for _, names in pages for name in names}
    assert sum(len(names) for _, names in pages) == len(paths_in_shard)
    assert {item.relative_to(directory): item.read_bytes() for item in directory.glob("*/*.json")} == originals
    index = candidate_node_maintenance.index_name(saved["epoch"], saved["digest"])
    shard = candidate_node_maintenance.shard_name(saved["epoch"], prefix)
    count = Counter(name for name, _, _ in loads)
    with capsys.disabled():
        print(f"733 SHARD valid_nodes={len(paths_in_shard)} page_limits={[limit for limit, _ in pages]} "
              f"index_reads={count[index]} mark_reads={count[shard]} "
              f"consumption={consumption} bytes_unchanged=True")
    assert count == {index: 1, shard: 1}


def test_publication_between_slices_restarts_unproven_shard_names(tmp_path, monkeypatch, capsys):
    later = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    home, service, directory, entry, prefix, _ = _live_fixture(tmp_path, later)
    older = entry["mark"]
    with service._locked_candidates():
        generation, authority_ns = retention_scan._candidate_authority(home, service.path, directory)
        assert older["head"] == list(generation[1]) and not older["pending"]
        mark = retention_scan._resume_candidate_mark({
            **older, "root_page": {"names": [prefix], "complete": True},
            "shard_prefix": "", "shard_page": {},
        }, entry.get("proof"), generation[0])
        budget = retention_scan_budget.RetentionScanBudget.default()
        budget.charge(entries=budget.max_entries - 2)
        progress, errors = {"removed": 0}, []
        assert not retention_scan._sweep_candidate_nodes(
            home, directory, mark, budget, later.timestamp(), authority_ns, progress, errors,
        )
        assert not errors and progress["removed"] == 0
        cursor, proof = retention_scan._candidate_mark_cursor(mark)
    assert cursor["shard_page"]["names"] and "membership" not in cursor["shard_page"]
    assert cursor["shard_page"]["checkpoint"]

    before = {path.name for path in (directory / prefix).glob("*.json")}
    published = service.observe_many([_observation(i) for i in range(192, 256)])
    after = {path.name for path in (directory / prefix).glob("*.json")}
    originals = {path.relative_to(directory): path.read_bytes() for path in directory.glob("*/*.json")}
    assert len(published) == 64
    new_generation, current_ns = retention_scan._candidate_authority(home, service.path, directory)
    assert new_generation[1] != generation[1]
    current = datetime.fromtimestamp(current_ns / 1e9, tz=timezone.utc) + timedelta(seconds=1)
    progress = {CURSOR_KEY: {
        "status": "partial", "migration": {"complete": True}, "migrated": 0, "removed": 0,
        "mark": cursor, "proof": proof,
    }}
    entered = []
    scanned = set()
    real_page = retention_scan.directory_page

    def page(root, parts, checkpoint, limit, **kwargs):
        result = real_page(root, parts, checkpoint, limit, **kwargs)
        if root == directory and parts == (prefix,):
            entered.append(checkpoint)
            scanned.update(result[0])
        return result

    monkeypatch.setattr(retention_scan, "directory_page", page)
    for _ in range(80):
        progress, partial, errors = retention_scan.advance_candidate_node_maintenance(
            home, now=current, config=None, scan_cursor=progress,
        )
        assert not errors
        if not partial:
            break
    assert not partial and progress[CURSOR_KEY]["status"] == "complete"
    assert all(service.get(item.candidate_id).candidate_id == item.candidate_id for item in published)
    assert {path.relative_to(directory): path.read_bytes() for path in directory.glob("*/*.json")} == originals
    assert entered
    with capsys.disabled():
        print(f"733 PUBLISH old_queue={len(cursor['shard_page']['names'])} head_changed=True "
              f"new_names_in_shard={len(after - before)} resumed_from_head={not entered[0]} "
              f"new_names_scanned={len((after - before) & scanned)} "
              f"new_candidates={len(published)} all_originals_preserved=True")
    assert after - before <= scanned
    assert entered[0] == {}
