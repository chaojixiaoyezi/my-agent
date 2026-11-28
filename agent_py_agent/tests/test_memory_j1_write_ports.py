"""正式记忆写入、锁顺序、用户配额与向量投影的回归。"""
import json

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.memory_store import candidate_commit_lock as locks
from agent_py_agent.agent.memory_store import candidates as candidate_module
from agent_py_agent.agent.memory_store import operations
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.jsonl import MemoryRecord
from agent_py_agent.agent.memory_store.owner_services import (
    ExplicitRememberServices,
    remember_explicit,
)
from agent_py_agent.agent.memory_store.promotion import (
    MemoryPromotionDependencies,
    MemoryPromotionService,
)
from agent_py_agent.agent.settings.embedding_profile import embedding_identity
from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer, OwnerQuotaUnavailable
from agent_py_agent.tests.test_memory_promotion_v2 import _runtime


def observation(content="候选正文"):
    return CandidateObservation(candidate_type="long_term_fact", content=content,
        subject_key="manual.fact.test", scope=MemoryScope("personal", "personal", "本地", ""),
        origin="reviewed", confidence=1.0, proposed_action="add", promotion_target="long_term", observation_id="manual:test")


def resources(tmp_path):
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=10000000)
    service = CandidateService(tmp_path / "memory/candidates.jsonl", quota_enforcer=quota)
    return service, quota


def test_candidate_quota_preserves_identity_merge_and_byte_encoding(tmp_path, monkeypatch):
    monkeypatch.setattr(candidate_module, "utc_now_iso", lambda: "2026-10-17T00:00:00+00:00")
    default = CandidateService(tmp_path / "default/candidates.jsonl")
    service, quota = resources(tmp_path / "quota")
    first = default.observe(observation())
    again = default.observe(observation())
    c_first = service.observe(observation())
    c_again = service.observe(observation())
    assert first == c_first and again == c_again
    assert service.path.read_bytes() == default.path.read_bytes()
    assert service.path.stat().st_mode & 0o777 == 0o600
    assert not any(callable(value) for value in vars(service).values())
    assert not any(callable(value) for value in vars(quota).values())


def test_locked_snapshot_reuses_original_owned_candidate_lock_for_mark(tmp_path):
    service, quota = resources(tmp_path)
    item = service.observe(observation())
    approved = service.transition(item, "approved", reviewer="test")
    with quota.admission() as admission, service.locked_snapshot(approved):
        assert service.path.resolve() in locks._OWNED.paths
        promoted = service.mark_promoted_admitted(approved.candidate_id, admission, ("test", "memory#entry", ""))
        assert promoted.status == "promoted"
    assert service.path.resolve() not in locks._OWNED.paths
    assert service.get(item.candidate_id).status == "promoted"


def test_candidate_raw_replace_failure_keeps_original_file(tmp_path, monkeypatch):
    service, _quota = resources(tmp_path)
    item = service.observe(observation())
    before = service.path.read_bytes()
    error = PermissionError("raw physical failure")
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(candidate_module, "write_private_text_file_atomic_unlocked", fail)
    with pytest.raises(PermissionError) as caught:
        service.transition(item, "approved", reviewer="test")
    assert caught.value is error
    assert service.path.read_bytes() == before


def test_operations_persist_byte_format_and_rotate(tmp_path, monkeypatch):
    monkeypatch.setattr(operations.time, "time", lambda: 100.0)
    record = MemoryRecord(role="user", content="正文", attributes={}, entry_id="e", version=1, action="add", source="test")
    first, second = tmp_path / "default/ops.jsonl", tmp_path / "c/ops.jsonl"
    operations.append_memory_operation_events(first, [record])
    operations.append_memory_purge_event(first, entry_ids={"e"}, content_hashes={"hash"})
    operations.append_memory_operation_events(second, [record])
    operations.append_memory_purge_event(second, entry_ids={"e"}, content_hashes={"hash"})
    assert first.read_bytes() == second.read_bytes()
    assert operations._MAX_OPERATION_EVENTS == 4096
    for number in range(5):
        operations._append_operation_record(second, {"n": number}, max_records=3)
    assert [row["n"] for row in json_io.read_jsonl_objects(second)] == [2, 3, 4]
    assert all(isinstance(json.loads(line), dict) for line in second.read_text().splitlines())


def promotion_resources(tmp_path):
    old, conversations, _thread = _runtime(tmp_path)
    candidates, quota = resources(tmp_path / "bounded")
    old.long_term.quota_enforcer = quota
    deps = MemoryPromotionDependencies(candidates=candidates, long_term=old.long_term,
        persona=old.persona, lessons=old.lessons, hot=old.hot, message_verifier=old.message_verifier,
        tool_verifier=old.tool_verifier, exclusion_store=conversations)
    service = MemoryPromotionService(dependencies=deps)
    return service, quota


def test_promotion_holds_original_locks_and_quota_embedding_runs_in_maintenance(tmp_path, monkeypatch):
    from agent_py_agent.agent.retrieval.text_vector_cache import index_text

    service, quota = promotion_resources(tmp_path)
    memory = service.long_term
    candidate_path = service.candidates.path.resolve()
    quota_lock = json_io._path_lock(quota._lock_anchor)
    writes, embeds = [], []
    apply_batch = memory.apply_batch

    def observe_formal_commit(operations, *, _admission=None):
        assert candidate_path in locks._OWNED.paths
        assert quota_lock.lock.locked()
        assert _admission.enabled and _admission._enforcer is quota
        committed = apply_batch(operations, _admission=_admission)
        assert candidate_path in locks._OWNED.paths and quota_lock.lock.locked()
        writes.extend(record.entry_id for record in committed)
        return committed

    class Embedder:
        protocol = "openai_compatible_embeddings"
        model = "j1-offline"
        api_base = "https://embedding.example.invalid/v1"
        dim = 2

        def embed(self, texts):
            embeds.append((list(texts), candidate_path in locks._OWNED.paths, quota_lock.lock.locked()))
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(memory, "apply_batch", observe_formal_commit)
    memory._embedder = Embedder()
    memory._vector_identity = embedding_identity("j1-offline", memory._embedder)
    saved = remember_explicit(ExplicitRememberServices(service.candidates, service, memory), "明确记忆事实")
    assert writes == [saved.entry_id] and saved.content == "明确记忆事实"
    assert not embeds
    assert saved._extra_fields["vector_projection"] == memory._vector_obligation(saved)
    assert not memory._vector_store().stored_vectors([saved.entry_id])
    memory.index_all()
    memory.index_all()

    text = index_text(saved.content, saved.attributes)
    assert embeds == [([text], False, False)]
    assert memory._vector_store().stored_vectors([saved.entry_id])[saved.entry_id] == ([1.0, 0.0], text)


def test_ordinary_condense_oserror_keeps_original_success(tmp_path, monkeypatch):
    service, _quota = promotion_resources(tmp_path)
    def fail():
        raise OSError("ordinary condense")
    monkeypatch.setattr(service.long_term, "condense", fail)
    saved = remember_explicit(ExplicitRememberServices(service.candidates, service, service.long_term), "原普通治理失败")
    assert saved.content == "原普通治理失败"



@pytest.mark.parametrize("fail_type", [OSError, RuntimeError])
def test_quota_lock_failure_keeps_physical_cause_and_no_candidate(tmp_path, monkeypatch, fail_type):
    service, _ = resources(tmp_path)
    failure = fail_type("owner quota lock unavailable")
    def deny(*args, **kwargs):
        raise failure
    monkeypatch.setattr(owner_quota, "locked_json_path", deny)
    with pytest.raises(OwnerQuotaUnavailable) as caught:
        service.observe(observation())
    assert caught.value.__cause__ is failure
    assert not service.path.exists()
