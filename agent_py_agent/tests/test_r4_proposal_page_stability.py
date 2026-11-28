"""提案分页只对当前页及前瞻的规范变化失效，认证读者不丢弃稳定正文。"""
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.business_spaces import learning_candidate_flights as flights
from agent_py_agent.agent.business_spaces import v13_w11_skills_learning as web
from agent_py_agent.agent.capability import skill_proposal_cache as cache
from agent_py_agent.agent.capability import skill_proposal_index as index
from agent_py_agent.agent.capability import skill_proposals as skills
from agent_py_agent.tests import test_consolidated_c9_g1 as c9
from agent_py_agent.tests.test_r2_page_learning_candidates import _observe_follower_wait, _page
from agent_py_agent.tests.test_r4_skill_proposal_index import (
    _freeze_directory_tick,
    _independent_writer,
    _interrupt_between_publication_phases,
    _write_in_independent_process,
)
from agent_py_agent.tests.test_skill_proposals import _numbered_proposal

v13_native = c9.v13_native


def _warm(server, query):
    for _ in range(10):
        status, response = _page(server, **query)
        if status == 200:
            return response["data"]
        assert status == 503 and {"key": "reason", "value": "SKILL_PROPOSAL_INDEX_WARMING"} in response["error"]["details"]
    pytest.fail("705 条提案未能在原生索引的十次有界扫描内完成")


def _read_while_rejecting(server, query, monkeypatch, hook, writer, home, rejected):
    ready, resume = Event(), Event()
    parent, name = hook
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as readers:
        waiting = _observe_follower_wait(patch)
        original = getattr(parent, name)

        def pause_after_read(*args, **kwargs):
            result = original(*args, **kwargs)
            if not ready.is_set():
                ready.set()
                assert resume.wait(30)
            return result

        patch.setattr(parent, name, pause_after_read)
        leader = readers.submit(_page, server, **query)
        try:
            assert ready.wait(15)
            follower = readers.submit(_page, server, **query)
            assert waiting.wait(15)
            pid, updated = writer.submit(_write_in_independent_process, home, rejected, True).result(20)
            assert pid != os.getpid() and updated.status == skills.PROPOSAL_REJECTED
        finally:
            resume.set()
        return leader.result(20), follower.result(20)


def test_confirmed_page_survives_unrelated_reject_during_index_body_and_flight(v13_native, monkeypatch):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    home = c9._user_paths(agent)
    service = skills.SkillProposalService(home)
    pending = [_numbered_proposal(proposal, n) for n in range(704)]
    for row in pending:
        (service.directory / (row.proposal_id + ".json")).write_bytes(skills._encode_record(row))
    result = service.confirm(proposal.proposal_id, proposal.revision)
    assert result.ok and result.proposal.status == skills.PROPOSAL_COMMITTED
    query = {"kind": "skill", "status": "confirmed", "limit": 1}
    page = _warm(server, query)
    assert [item["candidate_id"] for item in page["items"]] == [proposal.proposal_id]
    assert page["next_cursor"] is None
    memory = _warm(server, {"kind": "memory", "limit": 1})
    assert memory["items"]
    with _independent_writer(skills._S1_PRUNE_MAX_INSPECT_COUNT) as writer:
        hooks = [(index.ProposalIndex, "_scan"), (skills.SkillProposalService, "show"), (web, "_proposal_row")]
        for hook, row in zip(hooks, pending[:3], strict=True):
            for code, reply in _read_while_rejecting(server, query, monkeypatch, hook, writer, home, row):
                assert code == 200, reply
                assert reply["data"] == page
            assert service.show(proposal.proposal_id) == result.proposal
    assert _warm(server, {"kind": "memory", "limit": 1}) == memory


@pytest.mark.parametrize("position", [0, 1], ids=["page-item", "lookahead"])
def test_changed_selected_row_or_lookahead_rejects_stale_cards_and_cursor(v13_native, monkeypatch, position):
    server, agent = v13_native
    proposals = [c9._seed_lesson(agent, f"前瞻边界 {n}")[1] for n in range(2)]
    ordered = sorted(proposals, key=lambda row: (row.created_at, row.proposal_id), reverse=True)
    query = {"kind": "skill", "status": "pending", "limit": 1}
    before = _warm(server, query)
    assert before["next_cursor"] and [i["candidate_id"] for i in before["items"]] == [ordered[0].proposal_id]
    with _independent_writer(skills._S1_PRUNE_MAX_INSPECT_COUNT) as writer:
        replies = _read_while_rejecting(server, query, monkeypatch, (web, "_proposal_row"),
                                        writer, c9._user_paths(agent), ordered[position])
    for code, reply in replies:
        assert code == 503 and reply["error"]["code"] == "HOST_NOT_READY", reply
        assert {"key": "reason", "value": "SKILL_PROPOSAL_INDEX_CHANGED"} in reply["error"]["details"]
    code, expired = _page(server, **query, cursor=before["next_cursor"])
    assert code == 410 and expired["error"]["code"] == "CURSOR_EXPIRED", expired
    fresh = _warm(server, query)
    assert [i["candidate_id"] for i in fresh["items"]] == [ordered[1 - position].proposal_id]
    assert fresh["next_cursor"] is None



def _pause_follower_after_publication(monkeypatch, waiting, release):
    flight_class = flights._Flight

    class HoldFollower(Event):
        def wait(self, timeout=None):
            waiting.set()
            published = super().wait(timeout)
            if published:
                assert release.wait(30)
            return published

    monkeypatch.setattr(flights, "_Flight", lambda: flight_class(finished=HoldFollower()))


def test_follower_rechecks_after_leader_already_delivered(v13_native, monkeypatch):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    query = {"kind": "skill", "status": "pending", "limit": 1}
    before = _warm(server, query)
    assert [i["candidate_id"] for i in before["items"]] == [proposal.proposal_id]
    leader_read, follower_waiting, release_leader, release_follower = (Event() for _ in range(4))
    project = web._proposal_row

    def hold_card(row):
        card = project(row)
        leader_read.set()
        assert release_leader.wait(30)
        return card

    monkeypatch.setattr(web, "_proposal_row", hold_card)
    _pause_follower_after_publication(monkeypatch, follower_waiting, release_follower)
    with _independent_writer(skills._S1_PRUNE_MAX_INSPECT_COUNT) as writer, ThreadPoolExecutor(2) as clients:
        leader = clients.submit(_page, server, **query)
        try:
            assert leader_read.wait(15)
            follower = clients.submit(_page, server, **query)
            assert follower_waiting.wait(15)
            release_leader.set()
            code, reply = leader.result(20)
            assert code == 200 and reply["data"] == before
            pid, changed = writer.submit(_write_in_independent_process, c9._user_paths(agent), proposal, True).result(20)
            assert pid != os.getpid() and changed.status == skills.PROPOSAL_REJECTED
        finally:
            release_leader.set()
            release_follower.set()
        code, reply = follower.result(20)
    assert code == 503 and {"key": "reason", "value": "SKILL_PROPOSAL_INDEX_CHANGED"} in reply["error"]["details"]
    assert _warm(server, query)["items"] == []


def test_follower_rechecks_unsettled_leaf_even_after_writer_dies_on_same_tick(v13_native, monkeypatch):
    server, agent = v13_native
    _, proposal = c9._seed_lesson(agent)
    home = c9._user_paths(agent)
    service = skills.SkillProposalService(home)
    budget = skills._S1_PRUNE_MAX_INSPECT_COUNT
    _freeze_directory_tick(monkeypatch, service.directory)
    monkeypatch.setattr(cache, "json_io", SimpleNamespace(fcntl=None))
    query = {"kind": "skill", "status": "rejected", "limit": 1}
    assert not _warm(server, query)["items"]
    context = multiprocessing.get_context("spawn")
    pipe, other = context.Pipe()
    writer = context.Process(target=_interrupt_between_publication_phases, args=(home, proposal, other, budget))
    writer.start()
    other.close()
    waiting, release, captured, publish = (Event() for _ in range(4))
    try:
        assert pipe.poll(20) and pipe.recv() == "prepared"
        journal = cache.read_proposal_publication(service.directory, budget)
        assert journal[3] and journal[2][-1] == proposal.proposal_id + ".json"
        assert not _warm(server, query)["items"]
        stamp = index.proposal_source_stamp(service.directory)
        native_page = skills.SkillProposalService.page

        def hold_empty_page(self, **kwargs):
            value = native_page(self, **kwargs)
            assert not value[0]
            captured.set()
            assert publish.wait(30)
            return value

        with monkeypatch.context() as patch, ThreadPoolExecutor(2) as clients:
            _pause_follower_after_publication(patch, waiting, release)
            patch.setattr(skills.SkillProposalService, "page", hold_empty_page)
            leader = clients.submit(_page, server, **query)
            try:
                assert captured.wait(15)
                follower = clients.submit(_page, server, **query)
                assert waiting.wait(15)
                publish.set()
                code, result = leader.result(20)
                assert code == 200 and not result["data"]["items"]
                pipe.send("replace")
                assert pipe.poll(20) and pipe.recv() == "replaced"
                pipe.send("exit")
                writer.join(15)
                assert writer.exitcode == 73
                assert service.show(proposal.proposal_id).status == skills.PROPOSAL_REJECTED
                assert cache.read_proposal_publication(service.directory, budget) == journal
                assert index.proposal_source_stamp(service.directory) == stamp
            finally:
                publish.set()
                release.set()
            code, result = follower.result(20)
        assert code == 503 and {"key": "reason", "value": "SKILL_PROPOSAL_INDEX_CHANGED"} in result["error"]["details"]
        assert [card["candidate_id"] for card in _warm(server, query)["items"]] == [proposal.proposal_id]
    finally:
        pipe.close()
        if writer.is_alive():
            writer.terminate()
        writer.join(15)
        writer.close()


def test_settled_unrelated_write_advances_only_local_serial_during_body_read(v13_native, monkeypatch):
    server, agent = v13_native
    _, target = c9._seed_lesson(agent)
    _, unrelated = c9._seed_lesson(agent, "只改变无关条目的进程内通知")
    home = c9._user_paths(agent)
    service = skills.SkillProposalService(home)
    _freeze_directory_tick(monkeypatch, service.directory)
    assert service.confirm(target.proposal_id, target.revision).ok
    query = {"kind": "skill", "status": "confirmed", "limit": 1}
    before = _warm(server, query)
    assert [item["candidate_id"] for item in before["items"]] == [target.proposal_id]
    settled, local_publish, captured, finish = (Event() for _ in range(4))
    native_change, native_show = index.proposal_change, skills.SkillProposalService.show

    @contextmanager
    def hold_local_serial(path):
        with native_change(path) as native_publish:
            def delayed(row):
                settled.set()
                assert local_publish.wait(30)
                native_publish(row)
            yield delayed

    def hold_body(self, proposal_id):
        row = native_show(self, proposal_id)
        if row.proposal_id == target.proposal_id:
            captured.set()
            assert finish.wait(30)
        return row

    monkeypatch.setattr(index, "proposal_change", hold_local_serial)
    monkeypatch.setattr(skills.SkillProposalService, "show", hold_body)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(service.reject, unrelated.proposal_id, unrelated.revision)
        try:
            assert settled.wait(15)
            journal = cache.read_proposal_publication(service.directory, skills._S1_PRUNE_MAX_INSPECT_COUNT)
            assert not journal[3] and journal[2][-1] == unrelated.proposal_id + ".json"
            start = index.proposal_source_stamp(service.directory)
            reader = pool.submit(_page, server, **query)
            assert captured.wait(15)
            local_publish.set()
            assert writer.result(20).ok
            end = index.proposal_source_stamp(service.directory)
            assert start[:2] == end[:2] and end[2] == start[2] + 1
        finally:
            local_publish.set()
            finish.set()
        code, result = reader.result(20)
    assert code == 200 and result["data"] == before
