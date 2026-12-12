"""原生技能提案服务的 S1 裁剪与确认锁序回归；经业务 HTTP 的候选分页用例已随业务空间移除。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from agent_py_agent.agent.capability import skill_proposals as skill
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.tests import test_consolidated_c9_g1 as c9

v13_native = c9.v13_native


def test_prune_retains_proposal_if_source_reappears_before_unlink(v13_native, monkeypatch):
    _, agent = v13_native
    candidate, proposal = c9._seed_lesson(agent)
    service = skill.SkillProposalService(c9._user_paths(agent))
    baseline = service.candidates_path.read_bytes()
    service.candidates_path.write_bytes(b"")
    waiting, proceed = threading.Event(), threading.Event()
    original = service._locked

    @contextmanager
    def gated_lock():
        waiting.set()
        assert proceed.wait(10)
        with original():
            yield

    monkeypatch.setattr(service, "_locked", gated_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        prune = pool.submit(service.prune_orphaned)
        try:
            assert waiting.wait(5)
            service.candidates_path.write_bytes(baseline)
            assert CandidateService(service.candidates_path).get(candidate.candidate_id) == candidate
        finally:
            proceed.set()
        assert prune.result(timeout=10) == 0
    assert service.show(proposal.proposal_id).status == skill.PROPOSAL_PENDING


def test_confirmation_revalidates_source_when_writer_waits(v13_native, monkeypatch):
    _, agent = v13_native
    candidate, proposal = c9._seed_lesson(agent)
    service = skill.SkillProposalService(c9._user_paths(agent))
    waiting, proceed = threading.Event(), threading.Event()
    original = service._locked

    @contextmanager
    def gated_lock():
        waiting.set()
        assert proceed.wait(10)
        with original():
            yield

    monkeypatch.setattr(service, "_locked", gated_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        confirm = pool.submit(service.confirm, proposal.proposal_id, 1)
        try:
            assert waiting.wait(5)
            CandidateService(service.candidates_path).redact_content(content_hashes={candidate.content_hash})
        finally:
            proceed.set()
        outcome = confirm.result(timeout=10)
    assert not outcome.ok and outcome.code == skill.CODE_SOURCE_REDACTED
    assert service.show(proposal.proposal_id).status == skill.PROPOSAL_PENDING
    assert not (service.skills_root / proposal.target.skill_name).exists()
