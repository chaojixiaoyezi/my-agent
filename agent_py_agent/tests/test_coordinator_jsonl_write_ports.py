"""正式 JSONL 的写后清理、错误对象、冷热分层及派生缓存一致性。"""
import json

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.common.global_write_commit import GlobalWriteCommitUnavailable
from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.memory_store import _jsonl_indexing as bridge
from agent_py_agent.agent.memory_store import jsonl
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.jsonl import (
    JsonlMemory,
    JsonlMemoryDependencies,
    MemoryRecord,
)


def actual_errors():
    return [
        GlobalWriteCommitUnavailable("global write unavailable"),
        ToolWriteContextUnavailable("tool source unavailable"),
        BoundedCallExitUnconfirmedError("call", "worker_exit_unconfirmed"),
    ]


class Embedder:
    api_base = "https://embedding.example.invalid"
    model = "test-j3"
    dim = 2

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.error is not None:
            raise self.error
        return [[1.0, 0.0] for _ in texts]


def memory(tmp_path, *, local=False, ops=False, semantic=False, candidates=False):
    embedder = Embedder() if semantic else None
    store = LocalStore(tmp_path / "index.db") if local else None
    service = CandidateService(tmp_path / "candidates.jsonl") if candidates else None
    result = JsonlMemory.from_dependencies(tmp_path / "memory.jsonl", JsonlMemoryDependencies(
        local_store=store, ops_path=tmp_path / "ops.jsonl" if ops else None,
        candidate_service=service, embedder=embedder))
    return result, embedder


@pytest.mark.parametrize("error", actual_errors(), ids=lambda e: type(e).__name__)
def test_shared_removal_phase_never_wraps_actual_native_or_physical(error):
    cause = OSError("original cause")
    error.__cause__ = cause
    with pytest.raises(type(error)) as caught:
        with bridge.removal_cleanup_phase(formal_memory_changed=True):
            raise error
    assert caught.value is error and caught.value.__cause__ is cause


def test_shared_removal_phase_keeps_original_ordinary_io_partial_contract():
    error = OSError("ordinary IO")
    with pytest.raises(bridge.RemovalCleanupError) as caught:
        with bridge.removal_cleanup_phase(formal_memory_changed=True):
            raise error
    assert caught.value.formal_memory_changed is True and caught.value.__cause__ is error
    with pytest.raises(OSError) as caught:
        with bridge.removal_cleanup_phase(formal_memory_changed=False, enabled=False):
            raise error
    assert caught.value is error


def test_no_embedder_delete_clears_existing_vector_and_text_cache(tmp_path):
    mem, _embedder = memory(tmp_path)
    record = mem.add("user", "old plaintext")
    cache = mem._text_vector_cache_for_reclaim()
    cache.put({"fingerprint:" + "a" * 64: [1.0, 0.0]})
    assert mem._text_vector_cache_for_reclaim()._path == cache._path
    mem.remove(record.entry_id)
    # 重放清理后仍读取同一份已清空的物理缓存。
    mem.purge_removed_indexes(record.entry_id)
    assert json.loads(cache._path.read_bytes()) == {}


def _over_budget_records(mem):
    records = [MemoryRecord("user", f"fact-{i}:" + "x" * 3000, entry_id="entry-" + str(i), created_at=i + 1,
        attributes={"origin": "user_explicit" if i == 0 else "reviewed"}) for i in range(8)]
    assert sum(len(row.content) for row in records) > mem.memory_policy().active_library_max_chars
    mem.path.write_text("".join(row.to_json() + "\n" for row in records), encoding="utf-8")
    return records


def test_condense_ignores_legacy_ratio_and_keeps_root_outside_scan(tmp_path, monkeypatch):
    mem, _embedder = memory(tmp_path)
    records = _over_budget_records(mem)
    reads = []
    for name in ("all", "active_records"):
        original = getattr(mem, name)
        def read(original=original, name=name):
            reads.append(name)
            return original()
        monkeypatch.setattr(mem, name, read)
    moved = mem.condense(max_records=4, target_records=2, max_ratio=0.25)
    assert reads and moved
    assert not mem.path.with_name(mem.path.name + ".archive.jsonl").exists()
    assert {row.entry_id for row in moved} < {row.entry_id for row in mem.all()}
    assert [(row.entry_id, row.version) for row in mem.all()] == [(row.entry_id, 1) for row in records]


def test_real_dependency_factory_preserves_references_before_io_and_default_constructor_shape(tmp_path, monkeypatch):

    path = tmp_path / "memory.jsonl"
    embedder = Embedder()
    store = LocalStore(tmp_path / "real.db")
    candidates = CandidateService(tmp_path / "candidates.jsonl")
    dependency = JsonlMemoryDependencies(local_store=store, candidate_service=candidates,
        embedder=embedder, semantic_status={"state": "configured"}, vector_identity={"profile": "test"},
        )
    obj = JsonlMemory.from_dependencies(path, dependency)
    assert type(obj) is JsonlMemory and obj.local_store is store and obj.candidate_service is candidates
    assert obj._embedder is embedder
    assert obj._semantic_status == dependency.semantic_status and obj._semantic_status is not dependency.semantic_status
    assert obj._vector_identity == dependency.vector_identity and obj._vector_identity is not dependency.vector_identity
    assert not hasattr(obj, "dependencies") and not hasattr(obj, "source")


def test_explicit_dependency_factory_rejects_custom_subclass_or_wrong_bundle_before_io(tmp_path):
    class CustomMemory(JsonlMemory):
        pass

    with pytest.raises(TypeError):
        CustomMemory.from_dependencies(tmp_path / "subclass/memory.jsonl", JsonlMemoryDependencies())
    with pytest.raises(TypeError):
        JsonlMemory.from_dependencies(tmp_path / "wrong/memory.jsonl", object())
    assert not list(tmp_path.iterdir())


def test_formal_success_clears_only_equal_old_snapshot_and_newer_touch_survives(tmp_path, monkeypatch):
    mem, _embedder = memory(tmp_path)
    record = mem.add("user", "durable")
    mem._pending_access = {record.entry_id: 1.0, "inactive": 2.0}
    write = jsonl.write_private_text_file_atomic_unlocked
    def change_pending(path, raw, **kwargs):
        assert mem._pending_access == {record.entry_id: 1.0, "inactive": 2.0}
        mem._pending_access[record.entry_id] = 3.0
        return write(path, raw, **kwargs)
    monkeypatch.setattr(jsonl, "write_private_text_file_atomic_unlocked", change_pending)
    mem.add("user", "next durable")
    assert mem._pending_access == {record.entry_id: 3.0}
    assert mem.all()[0].last_accessed_at == 1.0


def test_ordinary_formal_permission_failure_keeps_pending_no_retry(tmp_path, monkeypatch):
    mem, _embedder = memory(tmp_path)
    mem._pending_access = {"inactive": 1.0}
    error = PermissionError("ordinary disk refusal")
    calls = []
    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise error
    monkeypatch.setattr(jsonl, "write_private_text_file_atomic_unlocked", fail)
    with pytest.raises(PermissionError) as caught:
        mem.add("user", "must not commit")
    assert caught.value is error and len(calls) == 1
    assert mem._pending_access == {"inactive": 1.0}


@pytest.mark.parametrize("at_manifest", [False, True])
def test_condense_generation_write_failure_keeps_formal_root(tmp_path, monkeypatch, at_manifest):
    mem, _ = memory(tmp_path)
    records = _over_budget_records(mem)
    before = mem.path.read_bytes()
    error = PermissionError("tier publication interrupted")
    writes = []

    manifest = mem.path.with_name(mem.path.name + ".manifest.json")
    write = jsonl.write_private_text_file_atomic_unlocked
    def fail(path, *args, **kwargs):
        writes.append(path)
        if not at_manifest or path == manifest:
            raise error
        return write(path, *args, **kwargs)

    monkeypatch.setattr(jsonl, "write_private_text_file_atomic_unlocked", fail)
    with pytest.raises(PermissionError) as caught:
        mem.condense()
    assert caught.value is error and writes
    if at_manifest:
        assert writes[-1] == manifest and any(path.is_file() for path in writes[:-1])
    assert not mem.path.with_name(mem.path.name + ".archive.jsonl").exists()
    assert mem.path.read_bytes() == before
    assert not mem.path.with_name(mem.path.name + ".manifest.json").exists()
    assert [(row.entry_id, row.content) for row in mem.all()] == [(row.entry_id, row.content) for row in records]


@pytest.mark.parametrize("operation", ["index", "search"])
def test_single_host_embedding_unknown_degrades_without_replaying_provider(tmp_path, operation):
    mem, embedder = memory(tmp_path, semantic=True)
    if operation == "search":
        record = mem.add("user", "needle fact")
    embedder.calls.clear()
    error = BoundedCallExitUnconfirmedError("original-call", "worker_exit_unconfirmed")
    embedder.error = error
    if operation == "index":
        record = mem.add("user", "needle fact")
    else:
        assert [row.entry_id for row in mem.search("needle")] == [record.entry_id]
    assert len(embedder.calls) == 1
    assert mem._semantic_errors[operation] == error.reason
    assert [row.entry_id for row in mem.all()] == [record.entry_id]


def test_single_host_formal_memory_add_search_flush_and_remove(tmp_path):
    mem = JsonlMemory(tmp_path / "memory.jsonl")
    record = mem.add("user", "original searchable fact")
    assert [row.entry_id for row in mem.search("searchable")] == [record.entry_id]
    mem.flush_access_events()
    assert mem.all()[0].last_accessed_at > 0
    mem.remove(record.entry_id)
    assert not mem.all()
