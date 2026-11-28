"""同一目录 tick 下核验正式安装、孤儿裁剪和有界索引积压。"""
import errno
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.capability import skill_proposal_cache
from agent_py_agent.agent.capability import skill_proposal_index as index
from agent_py_agent.agent.capability import skill_proposals as skills
from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed
from agent_py_agent.tests.test_r4_skill_proposal_index import (
    _freeze_directory_tick,
    _independent_writer,
    _write_in_independent_process,
)
from agent_py_agent.tests.test_skill_proposals import _numbered_proposal, _proposal_ctx


def _all_rows(service, *, status=None, attempts, limit):
    for _ in range(attempts):
        try:
            return service.page(status=status, limit=limit)[0]
        except index.ProposalIndexUnavailable as exc:
            assert exc.code == 'SKILL_PROPOSAL_INDEX_WARMING'
    pytest.fail('索引在覆盖所有原件的切片数内未完成')


def test_same_tick_user_confirmation_and_prune_keep_authoritative_filter_membership(tmp_path, monkeypatch):
    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    _freeze_directory_tick(monkeypatch, service.directory)
    orphan = _numbered_proposal(ctx.proposal, 8)
    assert service._create_if_absent(orphan) == orphan
    assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == (orphan, ctx.proposal)
    assert service.page(status=skills.PROPOSAL_COMMITTED, limit=2)[0] == ()
    outcome = service.confirm(ctx.proposal.proposal_id, ctx.proposal.revision)
    assert outcome.ok and outcome.proposal.status == skills.PROPOSAL_COMMITTED
    installed = ctx.home.owner_home_dir / 'skills' / ctx.proposal.target.skill_name / 'SKILL.md'
    installed_body = installed.read_bytes()
    assert installed_body and service.page(status=skills.PROPOSAL_COMMITTED, limit=2)[0] == (outcome.proposal,)
    assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == (orphan,)

    path = service.directory / (orphan.proposal_id + '.json')
    unlink, reached, release = Path.unlink, Event(), Event()

    def before_unlink(leaf, *args, **kwargs):
        if leaf == path:
            reached.set()
            assert release.wait(10)
        return unlink(leaf, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', before_unlink)
    with ThreadPoolExecutor(max_workers=1) as worker:
        job = worker.submit(service.prune_orphaned, batch_count=16)
        try:
            assert reached.wait(10)
            assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == (orphan,)
        finally:
            release.set()
        assert job.result(timeout=10) == 1
    assert not path.exists() and installed.read_bytes() == installed_body
    assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == ()
    assert service.page(status=skills.PROPOSAL_COMMITTED, limit=2)[0] == (outcome.proposal,)


def test_overflow_and_independent_journal_share_a_bounded_page_budget(tmp_path, monkeypatch):
    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    budget = 4
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', budget)
    _freeze_directory_tick(monkeypatch, service.directory)
    seeds = [_numbered_proposal(ctx.proposal, n) for n in range(17)]
    for row in seeds:
        assert service._create_if_absent(row) == row
    assert _all_rows(service, status=skills.PROPOSAL_REJECTED, limit=17, attempts=34) == ()
    projection = index.index_for(service.directory)

    # 同一索引正在由读者使用。写者可提交原件，但不能替读者取得投影锁以清空积压。
    rejected = []
    with _independent_writer(budget) as writer, projection.lock:
        for row in seeds[:budget * 2 - 1]:
            outcome = service.reject(row.proposal_id, row.revision)
            assert outcome.ok
            rejected.append(outcome.proposal)
            with projection.hint_lock:
                assert len(projection.stale_names) <= budget
        for row in seeds[-budget:]:
            _, changed = writer.submit(_write_in_independent_process, ctx.home, row, True).result(timeout=30)
            rejected.append(changed)
        with projection.hint_lock:
            local = set(projection.stale_names)
        journal = skill_proposal_cache.read_proposal_publication(service.directory, budget)
        assert journal is not None and journal[3] is False
        # 每个正式拒绝产生准备、结清两条有序提示，四个序号覆盖最后两个原件。
        last_two = [row.proposal_id + '.json' for row in seeds[-2:]]
        assert journal[2] == (last_two[0], last_two[0], last_two[1], last_two[1])
        recent = set(journal[2])
        assert local and local.isdisjoint(recent) and len(local | recent) > budget

    page, refresh = index.directory_page, index._refresh
    visited, from_directory, checked = [], [], []

    def observe_page(*args, **kwargs):
        names, cursor, complete = page(*args, **kwargs)
        visited.append(cursor['last_scanned'])
        from_directory.extend(names)
        return names, cursor, complete

    def observe_leaf(db, path, *args, **kwargs):
        checked.append(path.name)
        return refresh(db, path, *args, **kwargs)

    monkeypatch.setattr(index, 'directory_page', observe_page)
    monkeypatch.setattr(index, '_refresh', observe_leaf)
    expected = tuple(sorted(rejected, key=lambda r: (r.created_at, r.proposal_id), reverse=True))
    for _ in range(3 * len(seeds)):
        visited.clear()
        from_directory.clear()
        checked.clear()
        try:
            result = service.page(status=skills.PROPOSAL_REJECTED, limit=len(seeds))[0]
        except index.ProposalIndexUnavailable as exc:
            assert exc.code in ('SKILL_PROPOSAL_INDEX_WARMING', 'SKILL_PROPOSAL_INDEX_CHANGED')
        else:
            assert result == expected
            break
        finally:
            # 扫描过的目录项与精确点读共享预算。目录扫描随后核验的同一项只计一次。
            point_reads = (Counter(checked) - Counter(from_directory)).total()
            assert point_reads + sum(visited) <= budget, (checked, visited, from_directory)
            assert len(checked) <= budget
    else:
        pytest.fail('同一目录下积压超过容量后未能有界恢复')


@pytest.mark.parametrize('fault_type', [OSError, ToolCancelled], ids=['source-eio', 'cancelled'])
def test_fault_during_partial_index_read_retires_connection_and_recovers_all_originals(tmp_path, monkeypatch, fault_type):
    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    budget = 3
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', budget)
    seeds = [_numbered_proposal(ctx.proposal, n) for n in range(8)]
    for row in seeds:
        assert service._create_if_absent(row) == row
    projection = index.index_for(service.directory)
    with projection.pool.checkout() as physical:
        assert not physical_sqlite_close_confirmed(physical)

    read = skills._read_proposal
    error = OSError(errno.EIO, 'proposal body') if fault_type is OSError else ToolCancelled('proposal read')
    started = []

    def fail_on_second_body(path):
        started.append(path.name)
        if len(started) == 2:
            raise error
        return read(path)

    with monkeypatch.context() as once:
        once.setattr(skills, '_read_proposal', fail_on_second_body)
        with pytest.raises(fault_type) as raised:
            _all_rows(service, attempts=2 * len(seeds), limit=len(seeds) + 1)
    assert raised.value is error and len(started) == 2
    assert physical_sqlite_close_confirmed(physical)
    expected = tuple(reversed(seeds)) + (ctx.proposal,)
    assert _all_rows(service, attempts=2 * len(seeds), limit=len(expected)) == expected
    with projection.pool.checkout() as replacement:
        assert replacement is not physical and replacement.execute('select 1').fetchone() == (1,)
