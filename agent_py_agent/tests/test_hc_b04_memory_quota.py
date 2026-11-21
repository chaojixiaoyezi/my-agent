from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.generation_manifest import MemoryGenerationStore
from agent_py_agent.agent.memory_store.jsonl import (
    JsonlMemory,
    _run_vector_backfill,
    _vector_backfill_job,
)
from agent_py_agent.agent.retrieval.text_vector_cache import TextVectorCache
from agent_py_agent.agent.retrieval.vector_store import VectorStore
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaChange,
    OwnerQuotaEnforcer,
    OwnerQuotaExceeded,
    owner_logical_usage_bytes,
)
from agent_py_agent.tests.test_opt_memory_generation import _legacy


class _PausedEmbedder:
    dim = 32

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def embed(self, texts):
        self.started.set()
        assert self.release.wait(30), "测试未释放嵌入"
        return [[0.125] * self.dim for _ in texts]


def test_finite_quota_reserves_atomic_replacement_peak(tmp_path):
    target = tmp_path / "projection"
    target.write_bytes(b"a" * 90)
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=110)
    with quota.admission() as admission:
        with pytest.raises(OwnerQuotaExceeded) as exc:
            admission.check([OwnerQuotaChange(target, 25)], staging_bytes=25)
        assert exc.value.projection.projected_bytes == 115
    assert target.read_bytes() == b"a" * 90


def test_reclaimable_projection_cannot_use_formal_fact_headroom(tmp_path):
    from types import SimpleNamespace

    target = tmp_path / "memory" / "long_term" / "projection"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"a" * 90)
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=110,
                               config=SimpleNamespace(owner_quota_permanent_headroom_percent=100))
    changes = [OwnerQuotaChange(target, 25)]
    with quota.admission() as admission:
        with pytest.raises(OwnerQuotaExceeded):
            admission.check(changes, staging_bytes=25, reclaimable=True)
        assert admission.check(changes, staging_bytes=25) is not None


def test_finite_quota_embedding_releases_owner_and_delete_wins(tmp_path):
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=8 * 1024 * 1024)
    embedder = _PausedEmbedder()
    memory = JsonlMemory(tmp_path / "memory.jsonl", embedder=embedder, quota_enforcer=quota)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(memory.add, "user", "需要向量的正式事实")
        try:
            assert embedder.started.wait(20)
            record, = memory.all()
            unrelated = tmp_path / "unrelated.txt"

            def update_other_domain():
                with quota.reserve([OwnerQuotaChange(unrelated, 2)]):
                    unrelated.write_bytes(b"ok")

            pool.submit(update_other_domain).result(timeout=10)
            pool.submit(memory.remove, record.entry_id).result(timeout=10)
        finally:
            embedder.release.set()
        assert writer.result(timeout=5).entry_id == record.entry_id
    assert unrelated.read_text() == "ok"
    assert memory.all() == []
    assert record.entry_id not in memory._vector_store().ids()


def test_read_backfill_cannot_bypass_finite_quota(tmp_path):
    path = tmp_path / "memory.jsonl"
    record = JsonlMemory(path).add("user", "词面仍可检索")
    limit = owner_logical_usage_bytes(tmp_path, exact=True) + 24
    embedder = _PausedEmbedder()
    embedder.release.set()
    memory = JsonlMemory(path, embedder=embedder, quota_enforcer=OwnerQuotaEnforcer(tmp_path, max_bytes=limit))
    job = _vector_backfill_job(memory, "词面", [record], {})
    with pytest.raises(OwnerQuotaExceeded):
        _run_vector_backfill(job)
    assert memory.search_scoped_lexical_candidates("词面", top_k=2, predicate=lambda row: True)
    assert not (tmp_path / "memory_text_vectors.json").exists()
    assert owner_logical_usage_bytes(tmp_path, exact=True) <= limit

def test_partial_generation_keeps_covered_cold_fact(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store import jsonl

    memory = JsonlMemory(tmp_path / "memory.jsonl")
    _legacy(memory, [200] * 2200)
    raw = memory.path.read_text().splitlines()
    payload = json.loads(raw[1099])
    payload["content"] = "unique cold keyword"
    raw[1099] = json.dumps(payload)
    memory.path.write_text("\n".join(raw) + "\n")
    memory.migrate_tiers()
    for _ in range(3):
        progress = memory.rebuild_read_index()
    assert progress["status"] == "complete"
    old = next(record for record in memory.all() if record.entry_id == "fact-1099")
    # 用正常批写，但限制本轮索引增量，以保留真实的部分水位。
    rebuild = memory.rebuild_read_index
    monkeypatch.setattr(memory, "rebuild_read_index", lambda **options: rebuild(batch_size=1, **options))
    memory.add("user", "another unrelated fact")
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    index = MemoryReadIndex(memory.path)
    assert index.coverage()["status"] == "partial"
    assert any(row["id"] == old.entry_id for row in index.query(old.content)[0])
    monkeypatch.setattr(jsonl, "_AUTHORITY_SCAN_MAX_RECORDS", 5)
    candidates, _ = memory.search_report(old.content, top_k=5)
    assert any(record.entry_id == old.entry_id for record in candidates)


def test_access_delta_reads_only_target_segment(tmp_path, monkeypatch):
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    _legacy(memory, [50] * 1100)
    memory.migrate_tiers()
    memory.rebuild_read_index()
    assert memory.rebuild_read_index()["status"] == "complete"
    store = MemoryGenerationStore(memory.path)
    before = [segment["sha256"] for segment in store.manifest()["segments"]]
    reads = []
    load = MemoryGenerationStore.segment_rows

    def observed(store, segment, **options):
        reads.append(segment["path"])
        return load(store, segment, **options)

    monkeypatch.setattr(MemoryGenerationStore, "segment_rows", observed)
    memory._note_access("fact-1099")
    assert memory.flush_access_events() == 1
    assert len(reads) == 1
    assert [segment["sha256"] for segment in store.manifest()["segments"]] == before
    assert memory.rebuild_read_index()["status"] == "complete"
    record = next(row for row in memory.all() if row.entry_id == "fact-1099")
    assert record.last_accessed_at > 0 and record.version == 1


def test_worker_instances_share_vector_bytes_without_sharing_writes(tmp_path):
    text_path = tmp_path / "text.json"
    vector_path = tmp_path / "vectors.json"
    original_vector = [0.125000000000002, 0.75]
    TextVectorCache(text_path).put({"shared": original_vector})
    VectorStore(vector_path).upsert("shared", original_vector)
    with ThreadPoolExecutor(max_workers=4) as pool:
        workers = list(pool.map(lambda _: (TextVectorCache(text_path), VectorStore(vector_path)), range(4)))
    first_cache, first_store = workers[0]
    assert all(cache._items is first_cache._items for cache, _ in workers)
    assert all(store._packed is first_store._packed for _, store in workers)
    assert len(first_cache._items.values) == 16
    assert len(first_store._packed.values) * first_store._packed.values.itemsize == 8
    returned = first_cache.get(["shared"])
    assert returned["shared"] == original_vector
    returned["shared"][0] = 0.5
    assert workers[-1][0].get(["shared"])["shared"] == original_vector
    first_cache.remove(["shared"])
    first_store.remove("shared")
    assert workers[-1][0].get(["shared"]) == {}
    assert workers[-1][1].stored_vectors(["shared"]) == {}

class _CrashEmbedder:
    dim = 2

    def __init__(self, crash=False):
        self.crash = crash
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        if self.crash:
            os._exit(73)
        return [[0.25, 0.75] for _ in texts]


def test_failed_projection_retries_from_canonical_fact_after_restart(tmp_path):
    path = tmp_path / "memory.jsonl"
    script = """
import sys
from pathlib import Path
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer
from agent_py_agent.tests.test_hc_b04_memory_quota import _CrashEmbedder

path = Path(sys.argv[1])
quota = OwnerQuotaEnforcer(path.parent, max_bytes=8 * 1024 * 1024)
JsonlMemory(path, quota_enforcer=quota, embedder=_CrashEmbedder(crash=True)).add("user", "保留可恢复的语义投影义务")
"""
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, "-B", "-c", script, str(path)], cwd=root,
                            env={**os.environ, "PYTHONPATH": str(root)}, capture_output=True, timeout=60)
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=8 * 1024 * 1024)
    embedder = _CrashEmbedder()
    reopened = JsonlMemory(path, quota_enforcer=quota, embedder=embedder)
    record, = reopened.all()
    assert record.entry_id not in reopened._vector_store().ids()
    assert record._extra_fields["vector_projection"]["version"] == record.version
    reopened.index_all()
    assert record.entry_id in reopened._vector_store().ids()
    assert embedder.calls == 1
    reopened.index_all()
    assert embedder.calls == 1


def test_cold_replace_once_keeps_other_rows_visible_during_index_lag(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store import jsonl
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    memory = JsonlMemory(tmp_path / "memory.jsonl")
    rows = _legacy(memory, [100] * 2200)
    target, sibling = rows[1099:1101]
    unchanged = rows[700]
    target.content, sibling.content = "旧范围被替换", "同分片另一条冷事实"
    unchanged.content = "未受影响分片的冷事实"
    memory.path.write_text("".join(row.to_json() + "\n" for row in rows))
    memory.migrate_tiers()
    for _ in range(3):
        before = memory.rebuild_read_index()
    assert before["status"] == "complete"
    load = MemoryGenerationStore.segment_rows
    reads = []

    def observed(store, segment, **options):
        reads.append(segment["path"])
        return load(store, segment, **options)

    with monkeypatch.context() as patch:
        patch.setattr(MemoryGenerationStore, "segment_rows", observed)
        patch.setattr(memory, "rebuild_read_index", lambda **options: None)
        replaced, = memory.apply_batch([{
            "action": "replace", "entry_id": target.entry_id, "expected_version": 1,
            "content": "受限项目的新正文", "attributes": {"scope_type": "project", "scope_key": "project:b04"},
        }])
    assert replaced.version == 2 and len(reads) == 1
    index = MemoryReadIndex(memory.path)
    assert index.coverage()["indexed_records"] == before["indexed_records"] - 1
    monkeypatch.setattr(jsonl, "_AUTHORITY_SCAN_MAX_RECORDS", 5)

    def search(text, scopes):
        return {row.entry_id for row in memory.search_scoped_lexical_candidates(
            text, top_k=5, predicate=lambda row: True, scopes=frozenset(scopes))}

    personal = {("personal", "personal")}
    project = {("project", "project:b04")}
    assert sibling.entry_id in search(sibling.content, personal)
    assert target.entry_id not in search(target.content, personal)
    assert target.entry_id not in search(replaced.content, personal)
    assert target.entry_id in search(replaced.content, project)
    assert memory.rebuild_read_index(batch_size=1)["status"] == "complete"
    memory.remove(target.entry_id, expected_version=2)
    assert target.entry_id not in search(replaced.content, project)
    import sqlite3

    if sqlite3.sqlite_version_info >= (3, 42, 0):
        assert unchanged.entry_id in search(unchanged.content, personal)
        assert replaced.content.encode() not in index.path.read_bytes()


def test_native_worker_construction_shares_packed_projection_bytes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent import core
    from agent_py_agent.agent.agent_core.runner.worker import _construct_transported_worker
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.tests._hashing_embedder import LocalHashingEmbedder

    monkeypatch.setattr(core, "_build_memory_embedder", lambda *args, **kwargs: LocalHashingEmbedder(dim=32))
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                         memory_semantic_recall=True, embedding_model_profile="local-test")
    params = SimpleNamespace(root=tmp_path / "workspace", request_transport=None)

    def construct():
        return _construct_transported_worker(core.SimpleAgent, params, config)

    seed = construct()
    assert seed.memory._embedder is not None
    text = {f"cache-{i}": [i / 13.0] * 32 for i in range(256)}
    vectors = [(f"v-{i}", vector, "", {}) for i, vector in enumerate(text.values())]
    seed.memory._text_vector_cache().put(text)
    seed.memory._vector_store().upsert_many(vectors)
    with ThreadPoolExecutor(max_workers=4) as pool:
        children = list(pool.map(lambda _: construct(), range(4)))

    text_handles = []
    vector_handles = []
    for child in children:
        cache = child.memory._text_vector_cache()
        assert cache.get(["cache-64"])["cache-64"] == text["cache-64"]
        assert "v-64" in child.memory._vector_store().stored_vectors(["v-64"])
        text_handles.append(cache._items.values)
        vector_handles.append(child.memory._vector_store()._packed.values)
    assert len({id(child.memory) for child in children}) == 4
    assert len({id(block) for block in text_handles}) == len({id(block) for block in vector_handles}) == 1
    assert len(text_handles[0]) == 65536
    assert len(vector_handles[0]) * vector_handles[0].itemsize == 32768



def test_single_add_subject_conflict_and_expiry_transition_use_segment_mutations(tmp_path, monkeypatch):
    import time

    from agent_py_agent.agent.memory_store.jsonl import MemorySubjectConflict
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=64 * 1024 * 1024)
    memory = JsonlMemory(tmp_path / "memory.jsonl", quota_enforcer=quota)
    rows = _legacy(memory, [80] * 2150)
    target, sibling = rows[1080:1082]
    target.content = "有主题和有效期的旧冷事实"
    sibling.content = "重排中的其他冷事实"
    target.attributes["subject_key"] = "expiry-probe"
    memory.path.write_text("".join(row.to_json() + "\n" for row in rows))
    memory.migrate_tiers()
    for _ in range(3):
        coverage = memory.rebuild_read_index()
    assert coverage["status"] == "complete"

    def disallow_full_scan(*args, **kwargs):
        raise AssertionError("正常单条变更不得回到整库压实")

    monkeypatch.setattr(memory, "_commit_memory_batch", disallow_full_scan)
    attrs = {"subject_key": "typed-topic", "scope_type": "personal", "scope_key": "personal"}
    added = memory.add("user", "新增主题事实", attributes=attrs)
    assert added.entry_id in {record.entry_id for record in memory.all()}
    with pytest.raises(MemorySubjectConflict):
        memory.add("user", "同主题不同内容", attributes=attrs)
    assert memory.rebuild_read_index()["status"] == "complete"
    expires = time.time() + 3600
    with monkeypatch.context() as patch:
        patch.setattr(memory, "rebuild_read_index", lambda **options: None)
        modified, = memory.apply_batch([{
            "action": "replace", "entry_id": target.entry_id, "expected_version": target.version,
            "content": "新的冷事实正文", "expires_at": expires,
        }])
    assert modified.expires_at == expires
    index = MemoryReadIndex(memory.path)
    assert index.coverage()["status"] == "partial"
    hits, _ = index.query(sibling.content)
    assert sibling.entry_id in {record.entry_id for record in index.resolve(hits)}
    old, _ = index.query(target.content)
    assert target.entry_id not in {record.entry_id for record in index.resolve(old)}
    assert memory.rebuild_read_index()["status"] == "complete"
    assert any(record.entry_id == target.entry_id for record in memory.search_report(modified.content, top_k=4)[0])



def test_scoped_search_rechecks_authority_after_ranking(tmp_path, monkeypatch):
    from agent_py_agent.agent.retrieval.hybrid import HybridRetriever

    memory = JsonlMemory(tmp_path / "memory.jsonl")
    record = memory.add("user", "排序期间改变范围",
                        attributes={"scope_type": "personal", "scope_key": "personal"})
    rank = HybridRetriever.rank

    def revoke(self, *args, **kwargs):
        ranked = rank(self, *args, **kwargs)
        memory.apply_batch([{
            "action": "replace", "entry_id": record.entry_id, "expected_version": record.version,
            "content": record.content, "attributes": {"scope_type": "project", "scope_key": "project:b04"},
        }])
        return ranked

    monkeypatch.setattr(HybridRetriever, "rank", revoke)
    assert memory.search_scoped(
        record.content, 2, lambda row: True, scopes=frozenset({("personal", "personal")})) == []
    assert memory._access_snapshot() == {}
