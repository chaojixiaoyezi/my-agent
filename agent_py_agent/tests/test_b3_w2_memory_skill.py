"""记忆与 Skill 自学习五条生产路径的行为回归。"""
from __future__ import annotations

import errno
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import skill_proposals as proposals
from agent_py_agent.agent.capability.pack_verifier_runner import PackVerificationResult
from agent_py_agent.agent.capability.skill_learning import (
    SkillLearningRuntime,
    SkillLearningService,
    SkillLearningSettings,
)
from agent_py_agent.agent.capability.skill_learning_host_feedback import observe_pack_verification
from agent_py_agent.agent.capability.skill_learning_maintenance import (
    maintain_learning,
    pending_third_strike_due,
)
from agent_py_agent.agent.capability.skill_learning_request import lesson_candidate_request
from agent_py_agent.agent.capability.skill_learning_store import (
    CODE_MAINTENANCE_OBSERVE_ONLY,
    MAX_REQUEST_ATTEMPT_COUNT,
    SkillLearningEvent,
    SkillLearningStore,
    SkillLearningStoreError,
)
from agent_py_agent.agent.conversation.learning_source import (
    TRIGGER_USER_DIALOGUE,
    subagent_projection,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import (
    CandidateService,
    CandidateStoreCorruptError,
)
from agent_py_agent.agent.memory_store.promotion import _delegate_procedural_candidates
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.managed_user_governance import (
    ManagedUserGovernanceService,
    _managed_memory_stores,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_admin_managed_users_governance import managed
from agent_py_agent.tests.test_skill_learning import NAME, _ctx, _output, _runtime
from agent_py_agent.tests.test_skill_learning_host_feedback import _adopt, _host, _publish_update
from agent_py_agent.tests.test_skill_learning_maintenance import _learned, _legacy_auto_lesson

_FIXTURES = (managed,)


def _observe(candidates, *, label="first"):
    return candidates.observe(CandidateObservation(
        candidate_type="lesson",
        content=(
            "# Procedure\n\n## Steps\n"
            "1. Read the source file.\n2. Validate the output before publication.\n" + label
        ),
        subject_key="source-check-" + label,
        scope=MemoryScope("project", "project:test", applies_when="Review the completed procedure"),
        origin="subagent_lesson",
        source_task_ids=("task-real",),
        source_run_ids=("run-real",),
        promotion_target="lesson",
        learning_source=subagent_projection(
            trigger_kind=TRIGGER_USER_DIALOGUE, run_ids=("run-real",), task_ids=("task-real",),
        ),
    ))


def _pack_strike(ctx, tmp_path, index, *, mode="observe"):
    run = f"run-{index}"
    _adopt(ctx, f"task-{index}", run)
    agent, _ = _host(ctx, tmp_path, run)
    agent.config.self_learning_maintenance_mode = mode
    observe_pack_verification(
        agent, agent._current_run_params, PackVerificationResult("v", "p", "failed", valid=False), f"proof-{index}",
    )


@pytest.mark.parametrize("settlement", ["retire", "rollback", "user_edit"])
def test_pack_observe_persists_third_strike_until_autonomous(tmp_path, settlement):
    ctx = _learned(tmp_path)
    initial = ctx.store.load_registry().skills[NAME]
    if settlement == "rollback":
        seeded = replace(initial, maintenance={
            **initial.maintenance, "state": "active", "quality": "established", "established_at": time.time(),
        })
        with ctx.store.state_lock():
            registry = ctx.store.load_registry()
            ctx.store.save_registry(replace(registry, skills={NAME: seeded}))
        assert _publish_update(ctx).event == "updated"
    current = ctx.store.load_registry().skills[NAME]
    for index in range(2):
        _pack_strike(ctx, tmp_path, index)
    with ctx.store.state_lock():
        before_third = ctx.store.load_registry()
        ctx.store.save_registry(replace(before_third, maintenance_cursor={"phase": "receipts", "started_at": time.time()}))
    _pack_strike(ctx, tmp_path, 2)
    path = ctx.store.skill_path(NAME)
    original = path.read_bytes()
    pending = ctx.store.load_registry()
    intent = pending.skills[NAME].maintenance["pending_third_strike"]
    assert (intent["sha256"], intent["receipt_id"]) == (current.sha256, "pack:proof-2")
    assert pending_third_strike_due(pending) and not pending.maintenance_cursor
    assert path.read_bytes() == original and not pending.blocked_names

    restarted = SkillLearningStore.for_home(ctx.home)
    if settlement == "user_edit":
        path.write_bytes(original + b"\nUser edit\n")
    for _ in range(2):
        maintain_learning(restarted, mode="autonomous", batch_ms=5000)
    settled = restarted.load_registry()
    assert not pending_third_strike_due(settled)
    if settlement == "retire":
        assert NAME in settled.blocked_names and NAME not in settled.skills and not path.exists()
    elif settlement == "rollback":
        row = settled.skills[NAME]
        assert row.sha256 == initial.sha256 and row.revision == current.revision + 1
        assert row.maintenance["activation_id"] != intent["activation_id"]
    else:
        assert not settled.blocked_names
        assert path.read_bytes() == original + b"\nUser edit\n"
        assert settled.skills[NAME].maintenance["ownership"] == "user_modified"


def test_observe_defers_prepared_third_strike_recovery(tmp_path, monkeypatch):
    ctx = _learned(tmp_path)
    _pack_strike(ctx, tmp_path, 0)
    _pack_strike(ctx, tmp_path, 1)
    original_save = SkillLearningStore.save_registry

    def crash_after_preparing(store, registry):
        original_save(store, registry)
        if (registry.pending_operation or {}).get("phase") == "prepared":
            exc = OSError("prepared third strike")
            exc._skill_lifecycle_published = True
            raise exc

    with monkeypatch.context() as patch:
        patch.setattr(SkillLearningStore, "save_registry", crash_after_preparing)
        with pytest.raises(OSError, match="prepared third strike"):
            _pack_strike(ctx, tmp_path, 2, mode="autonomous")

    restarted = SkillLearningStore.for_home(ctx.home)
    original = restarted.skill_path(NAME).read_bytes()
    with restarted.state_lock(), pytest.raises(SkillLearningStoreError) as failure:
        restarted._prepare_clean_registry_locked(restarted.load_registry())
    assert failure.value.code == CODE_MAINTENANCE_OBSERVE_ONLY
    maintain_learning(restarted, mode="observe")
    assert restarted.skill_path(NAME).read_bytes() == original
    maintain_learning(restarted, mode="autonomous", batch_ms=5000)
    assert NAME in restarted.load_registry().blocked_names


def test_curator_uses_owner_live_intake_without_changing_disabled_candidate(tmp_path):
    cfg = AgentConfig(my_agent_home=str(tmp_path / "home"), enable_self_learning=False)
    agent = SimpleAgent(cfg, root=tmp_path, defer_mcp_connect=True)
    candidates = agent.memory_candidates
    original = _observe(candidates)
    store = agent._skill_learning_service.store

    for enabled, expected in [(False, "SKILL_LEARNING_DISABLED"), (True, "DELEGATED_TO_SKILL_CARRIER")]:
        agent.config.enable_self_learning = enabled
        result = _delegate_procedural_candidates(
            agent.memory_promotion, (original,), reviewer="curator", automatic=True,
        )[original.candidate_id]
        assert result.reason_code == expected
        if not enabled:
            assert candidates.get(original.candidate_id) == original and not store.has_requests()
    queued = store.pending_requests()
    assert len(queued) == 1
    another = _observe(candidates, label="disabled-again")
    agent.config.enable_self_learning = False
    result = _delegate_procedural_candidates(
        agent.memory_promotion, (another,), reviewer="curator", automatic=True,
    )[another.candidate_id]
    assert result.reason_code == "SKILL_LEARNING_DISABLED"
    assert candidates.get(another.candidate_id) == another and store.pending_requests() == queued


def test_managed_candidate_approval_reuses_live_skill_admission(managed):
    root, _admin, home = managed
    _memory, candidates = _managed_memory_stores(home)
    candidate = _observe(candidates)
    cfg = SimpleNamespace(enable_self_learning=False)
    service = ManagedUserGovernanceService(root, config_provider=lambda: cfg)
    store = SkillLearningStore(home.skill_learning_dir, home.home_dir / "skills")

    refused = service.mutate_memories("alice", "approve_candidate", candidate_id=candidate.candidate_id)
    assert refused["promotion"]["reason_code"] == "SKILL_LEARNING_DISABLED"
    assert not store.has_requests()
    assert candidates.get(candidate.candidate_id).content_hash == candidate.content_hash

    cfg.enable_self_learning = True
    accepted = service.mutate_memories("alice", "approve_candidate", candidate_id=candidate.candidate_id)
    assert accepted["promotion"]["reason_code"] == "DELEGATED_TO_SKILL_CARRIER"
    assert len(store.pending_requests()) == 1


def test_consumed_candidate_version_recovers_after_fifo_discard_crash(tmp_path, monkeypatch):
    ctx = _runtime(tmp_path, _output("skip"))
    candidates = CandidateService(ctx.home.owner_memory_candidates_jsonl)
    candidate = _observe(candidates)
    [queued] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    request = lesson_candidate_request(candidate)

    def fail_discard(_path):
        raise OSError("FIFO cleanup interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(ctx.store, "discard_request", fail_discard)
        with pytest.raises(OSError, match="FIFO cleanup interrupted"):
            ctx.service.run_pending()
    assert ctx.store.lesson_completion(request)["event"] == "skipped"
    monkeypatch.setattr(ctx.store, "events", lambda **_kwargs: [])
    assert ctx.service.run_pending().status == "skipped"
    [replayed] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    assert replayed["status"] == "consumed" and replayed["completion_ref"] == queued["completion_ref"]
    assert len(ctx.backend.prompts) == 1 and not ctx.store.has_requests()
    new_version = replace(candidate, content_hash="f" * 64)
    assert ctx.store.enqueue(lesson_candidate_request(new_version)) == "queued"


@pytest.mark.parametrize("count,event,code", [(1, "skipped", ""), (10, "rejected", "SKILL_LEARNING_OUTPUT_INVALID")])
def test_refilled_queue_reports_durable_result_without_model(tmp_path, monkeypatch, count, event, code):
    store = SkillLearningStore(tmp_path / "learning", tmp_path / "skills")
    requests = [lesson_candidate_request(SimpleNamespace(candidate_id=f"candidate-{i}", content_hash="1" * 64))
                for i in range(count)]
    for request in requests:
        assert store.enqueue(request) == "queued"
        store.record_lesson_completion(request, SkillLearningEvent(
            event, code, request_key=request["request_key"], effect_outcome="committed"))
    runtime = SkillLearningRuntime(backend=None, snapshot_provider=lambda: pytest.fail("不应重做模型材料"))
    service = SkillLearningService(store, SkillLearningSettings(maintenance_mode="observe"), runtime)
    result = service.run_pending()
    assert (result.status, result.code, result.request_key, result.effect_outcome) == (
        event, code, requests[0]["request_key"], "committed")
    assert not store.has_requests() and all(store.lesson_completion(req)["event"] == event for req in requests)
    monkeypatch.setattr(store, "inspect_request", lambda *a, **kw: pytest.fail("不应重读已结记录"))
    assert store.pending_requests(refill=True) == []
    assert service.run_pending().status == "idle"


def test_pre_model_source_rejection_can_replay_same_version(tmp_path, monkeypatch):
    ctx = _runtime(tmp_path, _output("skip"))
    candidate = _observe(CandidateService(ctx.home.owner_memory_candidates_jsonl))
    assert ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    with monkeypatch.context() as patch:
        # 模拟原候选暂时不存在，恢复时仍使用原版本。
        def missing(*_args, **_kwargs):
            raise KeyError(candidate.candidate_id)

        patch.setattr(CandidateService, "get", missing)
        assert ctx.service.run_pending().code == "SKILL_PROPOSAL_SOURCE_MISSING"
    assert not ctx.backend.prompts
    [queued] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    assert queued["status"] == "queued"
    assert ctx.service.run_pending().status == "skipped"


def test_busy_source_is_retried_without_starting_model(tmp_path):
    ctx = _runtime(tmp_path, _output("skip"))
    candidates = CandidateService(ctx.home.owner_memory_candidates_jsonl)
    candidate = _observe(candidates)
    [entry] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    with ThreadPoolExecutor(max_workers=1) as worker, candidates._locked_candidates():
        result = worker.submit(ctx.service.run_pending).result(timeout=10)
    assert (result.status, result.reason, result.effect_outcome) == ("retry", "source_lock_busy", "not_started")
    assert result.request_key == entry["request_key"] and not ctx.backend.prompts
    assert ctx.service.run_pending().status == "skipped"


def test_corrupt_source_quarantines_key_keeps_candidate_and_recovers(tmp_path, monkeypatch):
    ctx = _runtime(tmp_path, _output("skip"), _output("skip"))
    candidates = CandidateService(ctx.home.owner_memory_candidates_jsonl)
    candidate = _observe(candidates)
    [entry] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    withdrawn = candidates.transition(candidate, "withdrawn", reviewer="curator", review_note="DELEGATED_TO_SKILL_CARRIER")
    assert ctx.service.enqueue_from_finalize(_ctx("healthy")) == "queued"

    def unreadable(*_args, **_kwargs):
        raise CandidateStoreCorruptError("test source corruption")

    with monkeypatch.context() as patch:
        patch.setattr(CandidateService, "get", unreadable)
        for _ in range(MAX_REQUEST_ATTEMPT_COUNT - 1):
            assert ctx.service.run_pending().status == "retry"
        result = ctx.service.run_pending()
        assert (result.status, result.code, result.effect_outcome, result.request_key) == (
            "quarantined", proposals.CODE_SOURCE_UNREADABLE, "not_started", entry["request_key"],
        )
        assert not ctx.backend.prompts
        assert ctx.service.run_pending().status == "skipped"
        assert len(ctx.backend.prompts) == 1
    assert candidate.candidate_id not in candidates.retention_candidates(before=datetime.now(timezone.utc) + timedelta(days=1))
    assert candidates.delete_terminal(
        [candidate.candidate_id], expected_snapshots={candidate.candidate_id: withdrawn},
    ) == 0
    os.utime(candidates.path)
    assert ctx.service.run_pending().status == "skipped"
    assert len(ctx.backend.prompts) == 2 and ctx.store.quarantined_source(entry["request_key"]) is None


def test_untraversable_source_parent_keeps_healthy_fifo_and_recovers(tmp_path, monkeypatch):
    ctx = _runtime(tmp_path, _output("skip"), _output("skip"))
    candidates = CandidateService(ctx.home.owner_memory_candidates_jsonl)
    candidate = _observe(candidates)
    [entry] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    key = entry["request_key"]
    assert ctx.service.enqueue_from_finalize(_ctx("independent")) == "queued"
    folder = candidates.path.parent
    mode = folder.stat().st_mode
    try:
        with monkeypatch.context() as patch:
            if os.name == "posix" and os.geteuid() != 0:
                folder.chmod(0)
            else:
                from pathlib import Path
                lstat = Path.lstat

                def denied(path):
                    if path.parent == folder:
                        raise PermissionError(errno.EACCES, "source parent")
                    return lstat(path)

                def denied_source(*args, **kwargs):
                    raise PermissionError(errno.EACCES, "source parent")

                patch.setattr(Path, "lstat", denied)
                patch.setattr(CandidateService, "get", denied_source)
            for attempt in range(MAX_REQUEST_ATTEMPT_COUNT):
                result = ctx.service.run_pending()
                assert result.status == ("quarantined" if attempt + 1 == MAX_REQUEST_ATTEMPT_COUNT else "retry")
                assert (result.code, result.request_key, result.source_errno, result.effect_outcome) == (
                    proposals.CODE_SOURCE_UNREADABLE, key, errno.EACCES, "not_started")
            receipt = ctx.store.quarantined_source(key)
            assert (receipt["source_errno"], receipt["effect_outcome"]) == (errno.EACCES, "not_started")
            assert not ctx.backend.prompts
            assert ctx.service.run_pending().status == "skipped"
            assert len(ctx.backend.prompts) == 1
            cursor = ctx.store.quarantine_scan_cursor()
            assert cursor["unresolved"] and all(
                stamp["status"] == "unresolved" and stamp["errno"] == errno.EACCES for stamp in cursor["source_stamp"])
            assert not ctx.service._quarantine_scan_due(ctx.service.settings)
            assert ctx.service.run_pending().status == "idle"
            assert ctx.store.quarantine_scan_cursor() == cursor
    finally:
        folder.chmod(mode)
    result = ctx.service.run_pending()
    assert (result.status, result.request_key) == ("skipped", key)
    assert ctx.store.quarantined_source(key) is None and len(ctx.backend.prompts) == 2


def test_quarantine_still_recovers_after_copy_before_fifo_discard(tmp_path, monkeypatch):
    ctx = _runtime(tmp_path, _output("skip"))
    candidate = _observe(CandidateService(ctx.home.owner_memory_candidates_jsonl))
    [entry] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    path = ctx.store.pending_requests()[0]
    request = ctx.store.read_request(path)
    ctx.store.save_quarantine_scan_cursor({"unresolved": False, "checked_at": time.time()})
    event = SkillLearningEvent(
        "quarantined", proposals.CODE_SOURCE_UNREADABLE,
        request_key=entry["request_key"], effect_outcome="not_started",
    )

    def interrupt(_path):
        raise OSError("interrupted after durable quarantine")

    with monkeypatch.context() as patch:
        patch.setattr(ctx.store, "_discard_request_locked", interrupt)
        with pytest.raises(OSError, match="interrupted after durable quarantine"):
            ctx.store.quarantine_source(path, request, event)
    assert ctx.store.quarantined_source(entry["request_key"]) and ctx.store.pending_requests() == [path]
    assert ctx.service.has_maintenance_work()
    assert ctx.service.run_pending().status == "skipped"
    assert ctx.store.quarantined_source(entry["request_key"]) is None
    assert len(ctx.backend.prompts) == 1 and not ctx.store.has_requests()


def test_post_model_source_failure_keeps_saved_draft_for_replay(tmp_path, monkeypatch):
    ctx = _runtime(tmp_path, _output("skip"))
    candidate = _observe(CandidateService(ctx.home.owner_memory_candidates_jsonl))
    [entry] = ctx.service.enqueue_lesson_candidates([candidate])["queued"]
    actual_generate = ctx.backend.generate_structured
    candidate_get = CandidateService.get
    source_available = True

    def source_get(service, *args, **kwargs):
        if not source_available:
            raise CandidateStoreCorruptError("source unreadable after model response")
        return candidate_get(service, *args, **kwargs)

    def generate(*args, **kwargs):
        nonlocal source_available
        response = actual_generate(*args, **kwargs)
        source_available = False
        return response

    monkeypatch.setattr(CandidateService, "get", source_get)
    monkeypatch.setattr(ctx.backend, "generate_structured", generate)
    result = ctx.service.run_pending()
    assert (result.status, result.request_key, result.effect_outcome) == ("retry", entry["request_key"], "committed")
    assert ctx.store.read_request(ctx.store.pending_requests()[0])["stage"] == "draft"
    source_available = True
    assert ctx.service.run_pending().status == "skipped"
    assert len(ctx.backend.prompts) == 1


def test_abandoned_proposal_publication_hint_does_not_block_adoption(tmp_path):
    ctx, store, original = _legacy_auto_lesson(tmp_path)
    service = ctx.service
    path = service.directory / f"{ctx.proposal.proposal_id}.json"
    with service._locked() as admission:
        assert proposals.skill_proposal_cache.note_proposal_change(
            path, limit=proposals._S1_PRUNE_MAX_INSPECT_COUNT, pending=True, admission=admission,
        )
    service.adopt_pending_committed(store, batch_count=20, interval_seconds=3600)
    assert store.load_registry().skills[original.name].maintenance["ownership"] == "machine"
    assert not service.adoption_due(store, interval_seconds=3600)


def test_proposal_adoption_watermark_skips_history_and_checks_new_revision(tmp_path, monkeypatch):
    ctx, store, original = _legacy_auto_lesson(tmp_path)
    service = ctx.service
    opened = []
    original_read = proposals._read_proposal

    def read(path):
        opened.append(path.stem)
        return original_read(path)

    monkeypatch.setattr(proposals, "_read_proposal", read)
    assert service.adoption_due(store, interval_seconds=3600)
    service.adopt_pending_committed(store, batch_count=20, interval_seconds=3600)
    first = store.load_registry().skills[original.name]
    assert first.maintenance["ownership"] == "machine" and opened
    opened.clear()
    for _ in range(3):
        assert not service.adoption_due(store, interval_seconds=3600)
        service.adopt_pending_committed(store, batch_count=20, interval_seconds=3600)
    assert not opened
    committed = service.show(ctx.proposal.proposal_id)
    opened.clear()
    with service._locked():
        proposals._write_record(service.directory / f"{committed.proposal_id}.json", replace(committed, revision=3))
    assert service.adoption_due(store, interval_seconds=3600)
    service.adopt_pending_committed(store, batch_count=20, interval_seconds=3600)
    assert set(opened) == {committed.proposal_id}
    assert store.load_registry().skills[original.name] == first


def test_source_fifo_error_reports_exact_key_and_effect(tmp_path, monkeypatch):
    details = []
    result = SimpleNamespace(
        status="quarantined", code=proposals.CODE_SOURCE_UNREADABLE,
        request_key="f" * 16, effect_outcome="not_started", reason="CandidateStoreCorruptError",
    )
    agent = SimpleNamespace(skill_learning=SimpleNamespace(run_pending=lambda: result))
    monkeypatch.setattr(gateway_loops, "_print_gateway_loop_error", lambda _context, _label, exc: details.append(exc._gateway_segment_detail))
    gateway_loops._run_skill_learning(agent, "test-owner")
    assert details and details[0]["request_key"] == result.request_key
    assert details[0]["effect_outcome"] == "not_started" and details[0]["next_action"]
