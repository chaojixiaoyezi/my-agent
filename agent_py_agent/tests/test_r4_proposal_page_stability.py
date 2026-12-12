"""提案分页只对当前页及前瞻的规范变化失效，认证读者不丢弃稳定正文。"""
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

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
