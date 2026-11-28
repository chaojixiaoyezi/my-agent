"""真实 V13 调用覆盖候选混排、S1 裁剪锁序与原档版本。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from agent_py_agent.agent.business_spaces import v13_w11_skills_learning as web
from agent_py_agent.agent.capability import skill_proposals as skill
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.tests import test_consolidated_c9_g1 as c9

v13_native = c9.v13_native


def _page(server, **params):
    return c9.v13_call(server, "learning.candidates.list", params, user=c9.USER)


def test_mixed_native_candidates_project_only_a_bounded_page(v13_native, monkeypatch):
    server, agent = v13_native
    seeded = [c9._seed_lesson(agent, f"隔离的不同来源经验正文 {i}") for i in range(8)]
    expected = sorted(
        [(candidate.created_at, candidate.candidate_id, "memory") for candidate, _ in seeded]
        + [(proposal.created_at, proposal.proposal_id, "skill") for _, proposal in seeded],
        key=lambda row: (row[:2], row[2] == "memory"), reverse=True,
    )
    counts = dict(memory=0, skill=0)
    memory, proposal = web._memory_row, web._proposal_row

    def count_memory(candidate, now):
        counts["memory"] += 1
        return memory(candidate, now)

    def count_proposal(row):
        counts["skill"] += 1
        return proposal(row)

    monkeypatch.setattr(web, "_memory_row", count_memory)
    monkeypatch.setattr(web, "_proposal_row", count_proposal)
    cursor, actual = None, []
    for _ in range(len(expected) + 1):
        counts.update(memory=0, skill=0)
        status, body = _page(server, limit=1, cursor=cursor) if cursor else _page(server, limit=1)
        assert status == 200, body
        assert counts["memory"] <= 2 and counts["skill"] <= 2, counts
        data = body["data"]
        actual.extend((row["created_at"], row["candidate_id"], row["kind"]) for row in data["items"])
        cursor = data["next_cursor"]
        if cursor is None:
            assert data["coverage"] == "complete"
            break
        assert data["coverage"] == "partial"
    else:
        raise AssertionError("candidate cursor did not finish")
    assert actual == expected

    candidate, _ = seeded[0]
    CandidateService(c9._user_paths(agent).owner_memory_candidates_jsonl).transition(
        candidate.candidate_id, "rejected", reviewer="test",
    )
    status, body = _page(server, status="rejected")
    assert status == 200, body
    assert [row["candidate_id"] for row in body["data"]["items"]] == [candidate.candidate_id]
    status, body = _page(server, kind="skill", status="previewed")
    assert status == 200 and body["data"]["items"] == [], body


def test_skill_cursor_keeps_order_and_expires_after_native_write(v13_native):
    server, agent = v13_native
    proposals = [c9._seed_lesson(agent, f"筛选和游标经验 {i}")[1] for i in range(3)]
    ordered = sorted((row.proposal_id for row in proposals), reverse=True)
    status, body = _page(server, kind="skill", status="pending", limit=1)
    assert status == 200, body
    cursor = body["data"]["next_cursor"]
    assert [row["candidate_id"] for row in body["data"]["items"]] == ordered[:1]
    status, body = _page(server, kind="skill", status="pending", limit=2, cursor=cursor)
    assert status == 200, body
    assert [row["candidate_id"] for row in body["data"]["items"]] == ordered[1:]
    status, body = _page(server, kind="skill", status="rejected", cursor=cursor)
    assert status == 410 and body["error"]["code"] == "CURSOR_EXPIRED", body
    proposals_service = skill.SkillProposalService(c9._user_paths(agent))
    assert proposals_service.reject(ordered[1], 1).ok
    status, body = _page(server, kind="skill", status="pending", limit=2, cursor=cursor)
    assert status == 410 and body["error"]["code"] == "CURSOR_EXPIRED", body
    status, body = _page(server, kind="skill", status="rejected")
    assert status == 200, body
    assert [row["candidate_id"] for row in body["data"]["items"]] == [ordered[1]]


def test_maintenance_checkpoint_does_not_expire_proposal_cursor(v13_native, monkeypatch):
    from agent_py_agent.agent.user_space import directory_paging

    server, agent = v13_native
    for i in range(3):
        c9._seed_lesson(agent, f"维护游标不是候选变动 {i}")
    service = skill.SkillProposalService(c9._user_paths(agent))
    status, body = _page(server, kind="skill", limit=1)
    assert status == 200, body
    user_cursor = body["data"]["next_cursor"]

    actual_page = directory_paging.directory_page

    def tiny_page(root, parts, cursor, limit, **options):
        return actual_page(root, parts, cursor, 1, **options)

    with monkeypatch.context() as patch:
        patch.setattr(directory_paging, "directory_page", tiny_page)
        assert service.prune_orphaned() == 0
        checkpoint = service.directory.with_name(skill._PRUNE_CURSOR_NAME)
        first = skill._read_prune_cursor(checkpoint)
        assert first
        assert service.prune_orphaned() == 0
        assert skill._read_prune_cursor(checkpoint) != first
    status, body = _page(server, kind="skill", limit=1, cursor=user_cursor)
    assert status == 200, body


def test_curator_source_io_allows_list_and_proposal_cas(v13_native, monkeypatch):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    service = skill.SkillProposalService(c9._user_paths(agent))
    source_started, allow_source = threading.Event(), threading.Event()

    def gated_source(_service, _source):
        source_started.set()
        assert allow_source.wait(10)
        raise skill.SkillProposalError(skill.CODE_SOURCE_MISSING)

    monkeypatch.setattr(skill, "_verify_source", gated_source)
    with ThreadPoolExecutor(max_workers=2) as pool:
        prune = pool.submit(service.prune_orphaned)
        assert source_started.wait(5)
        try:
            read = pool.submit(_page, server, kind="skill", limit=1)
            status, body = read.result(timeout=5)
            assert status == 200, body
            assert body["data"]["items"][0]["candidate_id"] == proposal.proposal_id
            assert service.reject(proposal.proposal_id, 1).ok
        finally:
            allow_source.set()
        assert prune.result(timeout=10) == 0
    assert service.show(proposal.proposal_id).status == skill.PROPOSAL_REJECTED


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


def test_same_owner_cold_projection_is_single_flight(v13_native, monkeypatch):
    server, agent = v13_native
    c9._seed_lesson(agent)
    building, proceed = threading.Event(), threading.Event()
    original = skill._read_proposal

    def gated_read(path):
        if not building.is_set():
            building.set()
            assert proceed.wait(10)
        return original(path)

    monkeypatch.setattr(skill, "_read_proposal", gated_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(_page, server, kind="skill", limit=1)
        try:
            assert building.wait(5)
            peer = pool.submit(_page, server, kind="skill", limit=1)
            status, body = peer.result(timeout=5)
            assert status == 503 and body["error"]["code"] == "HOST_NOT_READY", body
        finally:
            proceed.set()
        status, body = initial.result(timeout=10)
        assert status == 200, body
    status, body = _page(server, kind="skill", limit=1)
    assert status == 200, body


def test_cold_skill_index_advances_with_bounded_native_reads(v13_native, monkeypatch):
    server, agent = v13_native
    for i in range(5):
        c9._seed_lesson(agent, f"有界恢复经验 {i}")
    monkeypatch.setattr(skill, "_S1_PRUNE_MAX_INSPECT_COUNT", 3)
    original = skill._read_proposal
    reads = 0

    def track(path):
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(skill, "_read_proposal", track)
    first_status, first = _page(server, kind="skill", limit=1)
    assert first_status == 503 and first["error"]["code"] == "HOST_NOT_READY", first
    assert reads <= 3
    for _ in range(10):
        reads = 0
        status, body = _page(server, kind="skill", limit=1)
        assert reads <= 5
        if status == 200:
            break
        assert status == 503, body
    else:
        raise AssertionError("legacy proposal projection never became ready")
    assert len(body["data"]["items"]) == 1
    reads = 0
    status, body = _page(server, kind="skill", limit=1, cursor=body["data"]["next_cursor"])
    assert status == 200 and reads == 2, body
