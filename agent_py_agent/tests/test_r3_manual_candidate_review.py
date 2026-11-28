"""人工审核每个新请求核验所有正文，持久控制回执只重放当时的结果。"""

import gc
import json
import os
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from time import perf_counter

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.memory_store import candidate_ledger as ledger
from agent_py_agent.agent.memory_store import candidates as store
from agent_py_agent.tests.test_memory_candidate_control import memory_control as memory_control


def _seed(control):
    service = control.agent.memory_candidates
    start = datetime(2026, 11, 26, tzinfo=timezone.utc)
    ids = [f"memory-candidate-{i:04}" for i in range(1024)]
    seeded = [replace(control.candidate, candidate_id=name,
                      created_at=(start + timedelta(seconds=i // 2)).isoformat())
              for i, name in enumerate(ids)]
    # 故意打乱物理位置；最后的坏叶仍固定在第 1024 条。
    seeded[:-1] = reversed(seeded[:-1])
    with store._quota_admission(service.quota_enforcer) as admission, service._locked_candidates():
        store._write_candidates_unlocked(service.path, seeded, admission=admission)
    return ids


def test_manual_review_revalidates_hidden_leaf_and_replays_original_receipt(memory_control, monkeypatch):
    control = memory_control
    service = control.agent.memory_candidates
    ids = _seed(control)
    assert len(service.list(limit=0)) == len(ids)
    header = service.path.read_bytes()
    rows = ledger.CandidateRows(service.path, ledger.read_manifest(service.path))
    entry = rows.index.get(rows.root, "row/" + ids[-1])
    directory = ledger.candidate_records_directory(service.path)
    body = ledger.candidate_record_path(directory, entry["record"]["ref"])
    decoded, bodies, nodes = Counter(), Counter(), Counter()
    # 弱引用只观察数据存活期，不把本应释放的整行留在测试自身。
    models, sampled_live = [], []
    parse = store._parse_candidate_line
    read = nofollow_fs.read_bytes_beneath

    def counted_parse(*args, **kwargs):
        candidate = parse(*args, **kwargs)
        decoded[candidate.candidate_id] += 1
        models.append(weakref.ref(candidate))
        if len(models) in (512, 1023):
            gc.collect()
            sampled_live.append(sum(reference() is not None for reference in models))
        return candidate

    def counted_read(root, parts, **kwargs):
        if root == directory.parent and parts[0] == directory.name:
            counter = bodies if parts[-1].endswith(".row") else nodes
            counter[parts[-1]] += 1
        return read(root, parts, **kwargs)

    monkeypatch.setattr(store, "_parse_candidate_line", counted_parse)
    monkeypatch.setattr(ledger, "read_bytes_beneath", counted_read)
    monkeypatch.setattr(nofollow_fs, "read_bytes_beneath", counted_read)

    def request(offset, message_id):
        for observed in (decoded, bodies, nodes, models, sampled_live):
            observed.clear()
        command = "/memory candidates" if offset == 0 else f"/memory candidates list {offset}"
        start = perf_counter()
        code, reply = control.send(command, message_id)
        elapsed_ms = (perf_counter() - start) * 1000
        assert code == 200 and reply["ok"], reply
        print(f"{message_id} time_ms={elapsed_ms:.1f} bodies={bodies.total()} nodes={nodes.total()} "
              f"unique_nodes={len(nodes)} decodes={decoded.total()} sampled_live={max(sampled_live, default=0)}")
        return reply

    healthy = request(0, "review-original")
    assert healthy["details"]["count"] == len(ids) and not healthy["details"].get("unreadable")
    stamp = body.stat()
    with body.open("r+b") as stream:
        stream.write(b"\xff\xfe")
    os.utime(body, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    broken = body.read_bytes()
    assert broken[:2] == b"\xff\xfe" and body.stat().st_ino == stamp.st_ino and len(broken) == stamp.st_size

    for offset, fresh_id in ((0, "review-warm"), (20, "review-cold")):
        if offset:
            store._drop_candidate_load_cache(service.path)
        damaged = request(offset, fresh_id)
        detail = damaged["details"]
        assert detail["count"] == 1023 and detail["offset"] == offset
        assert [row["candidate_id"] for row in detail["candidates"]] == ids[offset:offset + 20]
        assert all(set(row) == {"candidate_id", "status", "candidate_type", "promotion_target"}
                   for row in detail["candidates"])
        assert detail["next_command"] == f"/memory candidates list {offset + 20}"
        assert detail["unreadable"] == [{"position": 1023, "candidate_id": ids[-1],
                                         "reason": "body_unreadable", "error_type": "ValueError"}]
        assert ids[-1] in damaged["message"] and service.path.read_bytes() == header and body.read_bytes() == broken
        assert len(bodies) == len(ids) and bodies.total() == len(ids)
        assert nodes and nodes.total() == len(nodes)
        assert set(decoded) == set(ids[:-1]) and decoded.total() == 1023
        assert max(sampled_live) <= len(detail["candidates"]) + 1
        assert request(offset, fresh_id) == damaged and not (bodies or nodes or decoded)
    assert request(0, "review-original") == healthy and not (bodies or nodes or decoded)


@pytest.mark.parametrize("layout", ["legacy", "indexed"])
def test_manual_review_preserves_unreadable_inventory_contract(memory_control, layout):
    service = memory_control.agent.memory_candidates
    if layout == "legacy":
        path = service.path
        path.write_bytes(json.dumps(memory_control.candidate.to_record()).encode() + b"\n{broken}\n")
    else:
        header = ledger.read_manifest(service.path)
        path = ledger.candidate_record_path(ledger.candidate_records_directory(service.path), header["root"]["ref"]["ref"])
        with path.open("r+b") as stream:
            stream.write(b"\xff")
    damaged = path.read_bytes()
    _, reply = memory_control.send("/memory candidates")
    if layout == "legacy":
        assert not reply["ok"] and reply["error_code"] == "MEMORY_CONTROL_UNAVAILABLE"
    else:
        assert reply["ok"] and reply["details"]["count"] == 0
        assert reply["details"]["unreadable"] == [{"position": 0, "candidate_id": "",
                                                  "reason": "body_unreadable", "error_type": "OSError"}]
    assert path.read_bytes() == damaged


def test_overlapping_manual_review_keeps_writer_and_passive_page_available(memory_control, monkeypatch):
    service = memory_control.agent.memory_candidates
    candidate = memory_control.candidate
    def record_ref():
        rows = ledger.CandidateRows(service.path, ledger.read_manifest(service.path))
        return rows.index.get(rows.root, "row/" + candidate.candidate_id)["record"]["ref"]

    old = record_ref()
    blocked, resume = Event(), Event()
    read = ledger.read_bytes_beneath
    def pause_at_old_leaf(root, parts, **kwargs):
        if parts[-1] == old and not blocked.is_set():
            blocked.set()
            assert resume.wait(10)
        return read(root, parts, **kwargs)

    monkeypatch.setattr(ledger, "read_bytes_beneath", pause_at_old_leaf)
    with ThreadPoolExecutor(max_workers=2) as pool:
        scan = pool.submit(memory_control.send, "/memory candidates", "blocked-scan")
        try:
            assert blocked.wait(5)
            change = pool.submit(service.transition, candidate, "rejected", reviewer="human")
            updated = change.result(timeout=5)
            assert updated.status == "rejected" and record_ref() != old
            passive = pool.submit(service.readonly_page, limit=1).result(timeout=5)
            assert [(row.candidate_id, row.status) for row in passive.rows] == [(candidate.candidate_id, "rejected")]
        finally:
            resume.set()
        _, result = scan.result(timeout=5)
    assert not result["ok"] and result["error_code"] == "CANDIDATE_INDEX_CHANGED"
    assert "unreadable" not in result.get("details", {})
    _, fresh = memory_control.send("/memory candidates", "after-change")
    assert fresh["ok"] and fresh["details"]["count"] == 1 and fresh["details"]["candidates"][0]["status"] == "rejected"
