"""验证并发 HTTP 查询只投影一次完整提案卡片，下一请求重新读取权威文件。"""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

from agent_py_agent.agent.business_spaces import v13_w11_skills_learning as web
from agent_py_agent.agent.capability import skill_proposals as skills
from agent_py_agent.agent.capability.skill_snapshot import skill_content_sha256
from agent_py_agent.tests import test_consolidated_c9_g1 as c9
from agent_py_agent.tests.test_r2_page_learning_candidates import _observe_follower_wait, _page

v13_native = c9.v13_native


def test_warm_skill_page_shares_bodies_and_projection_for_32_http_clients(v13_native, monkeypatch):
    server, agent = v13_native
    for index in range(3):
        c9._seed_lesson(agent, f"并发读取提案 {index}")
    params = {"kind": "skill", "status": "pending", "limit": 2}
    status, body = _page(server, **params)
    assert status == 200, body
    started, resume = Event(), Event()
    waiting = _observe_follower_wait(monkeypatch, count=31)
    original_page, original_show = skills.SkillProposalService.page, skills.SkillProposalService.show
    original_card = web._proposal_row
    pages, bodies, cards = [], [], []

    def page(service, **options):
        pages.append(True)
        started.set()
        assert resume.wait(20)
        return original_page(service, **options)

    def show(service, proposal_id):
        bodies.append(proposal_id)
        return original_show(service, proposal_id)

    def card(proposal):
        cards.append(proposal.proposal_id)
        return original_card(proposal)

    monkeypatch.setattr(skills.SkillProposalService, "page", page)
    monkeypatch.setattr(skills.SkillProposalService, "show", show)
    monkeypatch.setattr(web, "_proposal_row", card)
    with ThreadPoolExecutor(max_workers=32) as clients:
        first = clients.submit(_page, server, **params)
        try:
            assert started.wait(10)
            peers = [clients.submit(_page, server, **params) for _ in range(31)]
            assert waiting.wait(15)
        finally:
            resume.set()
        replies = [response.result(timeout=20) for response in [first, *peers]]
    assert all(status == 200 and body["data"] == replies[0][1]["data"] for status, body in replies)
    assert len(replies[0][1]["data"]["items"]) == 2
    assert len(pages) == 1 and len(bodies) == 3 and cards == bodies


def test_one_cold_builder_and_31_busy_http_receipts(v13_native, monkeypatch):
    server, agent = v13_native
    c9._seed_lesson(agent)
    started, resume = Event(), Event()
    original_read = skills._read_proposal
    reads = []

    def read(path):
        reads.append(path)
        started.set()
        assert resume.wait(25)
        return original_read(path)

    monkeypatch.setattr(skills, "_read_proposal", read)
    with ThreadPoolExecutor(max_workers=32) as clients:
        first = clients.submit(_page, server, kind="skill", limit=1)
        try:
            assert started.wait(10)
            peers = [clients.submit(_page, server, kind="skill", limit=1) for _ in range(31)]
            for peer in peers:
                status, response = peer.result(timeout=15)
                assert status == 503 and response["error"]["code"] == "HOST_NOT_READY", response
                assert {"key": "reason", "value": "SKILL_PROPOSAL_INDEX_BUSY"} in response["error"]["details"]
            assert len(reads) == 1
        finally:
            resume.set()
        status, result = first.result(timeout=10)
        assert status == 200 and len(result["data"]["items"]) == 1
    assert len(reads) == 2


def test_next_http_read_sees_in_place_proposal_edit(v13_native):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    query = {"kind": "skill", "limit": 1}
    status, before = _page(server, **query)
    assert status == 200 and before["data"]["items"][0]["summary"] == proposal.draft.description
    draft = replace(proposal.draft, description="外部编辑的提案摘要")
    digest = skill_content_sha256(skills.render_skill_markdown(proposal.target.skill_name, draft))
    edited = replace(proposal, draft=replace(draft, sha256=digest), revision=proposal.revision + 1)
    directory = skills.SkillProposalService(c9._user_paths(agent)).directory
    path = directory / (proposal.proposal_id + ".json")
    path.write_text(json.dumps(edited.to_record()), encoding="utf-8")
    status, after = _page(server, **query)
    assert status == 200 and after["data"]["items"][0]["summary"] == draft.description


def test_warm_readers_receive_same_corrupt_leaf_reason_and_reread_after_repair(v13_native, monkeypatch):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    query = {"kind": "skill", "limit": 1}
    assert _page(server, **query)[0] == 200
    path = skills.SkillProposalService(c9._user_paths(agent)).directory / (proposal.proposal_id + ".json")
    original = path.read_bytes()
    path.write_bytes(b"{")
    started, resume = Event(), Event()
    waiting = _observe_follower_wait(monkeypatch)
    show = skills.SkillProposalService.show
    reads = []

    def hold(service, proposal_id):
        reads.append(proposal_id)
        started.set()
        assert resume.wait(20)
        return show(service, proposal_id)

    monkeypatch.setattr(skills.SkillProposalService, "show", hold)
    with ThreadPoolExecutor(max_workers=2) as clients:
        first = clients.submit(_page, server, **query)
        try:
            assert started.wait(10)
            second = clients.submit(_page, server, **query)
            assert waiting.wait(10)
        finally:
            resume.set()
        for call in (first, second):
            status, response = call.result(timeout=10)
            assert status == 503 and response["error"]["code"] == "HOST_NOT_READY"
            assert {"key": "reason", "value": skills.CODE_CORRUPT} in response["error"]["details"]
    assert reads == [proposal.proposal_id]
    path.write_bytes(original)
    assert _page(server, **query)[0] == 200
