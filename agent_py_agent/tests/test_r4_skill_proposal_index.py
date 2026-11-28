"""技能提案写入与原地编辑都必须在有界查询内反映到原生排序和 HTTP 游标。"""
import errno
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from agent_py_agent.agent.capability import skill_proposal_cache
from agent_py_agent.agent.capability import skill_proposal_index as index
from agent_py_agent.agent.capability import skill_proposals as skills
from agent_py_agent.tests import test_consolidated_c9_g1 as c9
from agent_py_agent.tests.test_r2_page_learning_candidates import _page
from agent_py_agent.tests.test_skill_proposals import _numbered_proposal, _proposal_ctx

v13_native = c9.v13_native


def _freeze_directory_tick(monkeypatch, directory):
    native = Path.lstat
    first = native(directory)

    class SameTick:
        st_mtime_ns = first.st_mtime_ns
        st_ctime_ns = first.st_ctime_ns

        def __init__(self, info):
            self.info = info

        def __getattr__(self, key):
            return getattr(self.info, key)

        def __getitem__(self, key):
            return self.info[key]

    def observed(path, *args, **kwargs):
        info = native(path, *args, **kwargs)
        if path == directory and os.path.samestat(first, info):
            return SameTick(info)
        return info

    monkeypatch.setattr(Path, 'lstat', observed)


@pytest.mark.parametrize('warm_during_commit', [False, True], ids=['already-warm', 'warm-before-link'])
def test_same_tick_create_and_reject_are_visible_on_the_first_page(tmp_path, monkeypatch, warm_during_commit):
    ctx = _proposal_ctx(tmp_path)
    service, original = ctx.service, ctx.proposal
    fresh = _numbered_proposal(original, 101)
    _freeze_directory_tick(monkeypatch, service.directory)

    def warm():
        assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == (original,)

    if warm_during_commit:
        entered, release = Event(), Event()
        link = os.link
        target = service.directory / (fresh.proposal_id + '.json')

        def pause_link(source, destination, *args, **kwargs):
            if Path(destination) == target:
                entered.set()
                assert release.wait(10)
            return link(source, destination, *args, **kwargs)

        monkeypatch.setattr(os, 'link', pause_link)
        assert not index.has_warm_projection(service.directory)
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(service._create_if_absent, fresh)
            try:
                assert entered.wait(10)
                warm()
            finally:
                release.set()
            assert writer.result(timeout=10) == fresh
    else:
        warm()
        assert service._create_if_absent(fresh) == fresh

    assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == (fresh, original)
    assert service.reject(original.proposal_id, original.revision).ok
    assert service.page(status=skills.PROPOSAL_PENDING, limit=2)[0] == (fresh,)
    rejected, = service.page(status=skills.PROPOSAL_REJECTED, limit=2)[0]
    assert rejected == service.show(original.proposal_id)
    assert rejected.status == skills.PROPOSAL_REJECTED


def _independent_writer(budget):
    return ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context('spawn'),
                               initializer=_set_writer_budget, initargs=(budget,))


def _set_writer_budget(budget):
    # spawn 会重新导入包。两端必须使用相同的测试预算，才能读写同一格式的提示。
    skills._S1_PRUNE_MAX_INSPECT_COUNT = budget


def _write_in_independent_process(home, row, reject):
    service = skills.SkillProposalService(home)
    if reject:
        assert service.reject(row.proposal_id, row.revision).ok
    else:
        with service._locked():
            assert service._create_if_absent(row) == row
    return os.getpid(), service.show(row.proposal_id)


def test_warmed_reader_keeps_serving_fresh_pages_during_independent_writes(tmp_path, monkeypatch):
    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    budget = 3
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', budget)
    seeded = [_numbered_proposal(ctx.proposal, n) for n in range(12)]
    for row in seeded:
        assert service._create_if_absent(row) == row

    prior = service.directory.stat()
    with _independent_writer(budget) as writer:
        # 冷库每读一片都有另一个进程提交。即使没有静默期，在同一目录也必须读完。
        for n in range(2 * len(seeded)):
            row = _numbered_proposal(ctx.proposal, 30 + n)
            writer.submit(_write_in_independent_process, ctx.home, row, False).result(timeout=30)
            try:
                rows, _ = service.page(status=skills.PROPOSAL_PENDING, limit=1)
            except index.ProposalIndexUnavailable as exc:
                assert exc.code == 'SKILL_PROPOSAL_INDEX_WARMING'
            else:
                assert rows == (row,)
                break
        else:
            pytest.fail('外部正式写入使同一目录反复从第一片重扫')
        for n in range(4):
            row = _numbered_proposal(ctx.proposal, 100 + n)
            for reject, status in [(False, skills.PROPOSAL_PENDING), (True, skills.PROPOSAL_REJECTED)]:
                pid, actual = writer.submit(_write_in_independent_process, ctx.home, row, reject).result(timeout=30)
                assert pid != os.getpid() and actual.status == status
                assert os.path.samestat(prior, service.directory.stat())
                assert service.page(status=status, limit=1)[0] == (actual,)


@pytest.mark.parametrize('hidden_status', [skills.PROPOSAL_PENDING, skills.PROPOSAL_REJECTED],
                         ids=['joins-filter', 'moves-to-first'])
def test_http_cursor_expires_only_after_an_indexed_key_changes(v13_native, monkeypatch, hidden_status):
    server, agent = v13_native
    _, template = c9._seed_lesson(agent)
    service = skills.SkillProposalService(c9._user_paths(agent))
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', 3)
    hidden = _numbered_proposal(template, 0, status=hidden_status)
    others = [_numbered_proposal(template, n, status=skills.PROPOSAL_REJECTED) for n in range(1, 8)]
    for row in [hidden, *others]:
        assert service._create_if_absent(row) == row
    query = {'kind': 'skill', 'status': 'rejected', 'limit': 1}

    def first(expected):
        for _ in range(3 * (len(others) + 2)):
            status, body = _page(server, **query)
            if status == 200:
                if [item['candidate_id'] for item in body['data']['items']] == [expected.proposal_id]:
                    return body['data']['next_cursor']
            else:
                assert status == 503 and body['error']['code'] == 'HOST_NOT_READY', body
                assert any(item['key'] == 'reason' and item['value'] in {
                    'SKILL_PROPOSAL_INDEX_WARMING', 'SKILL_PROPOSAL_INDEX_CHANGED',
                } for item in body['error']['details']), body
        pytest.fail(f'有界切片未发现原件 {expected.proposal_id}')

    cursor = first(others[-1])
    assert cursor
    # 无变动的多轮核验本身不改变逻辑视图或使可用的第二页过期。
    for _ in range(len(others) + 2):
        assert first(others[-1]) == cursor
    status, page = _page(server, cursor=cursor, **query)
    assert status == 200 and [item['candidate_id'] for item in page['data']['items']] == [others[-2].proposal_id]

    path = service.directory / (hidden.proposal_id + '.json')
    before, directory_before = path.stat(), service.directory.stat()
    edited = replace(hidden, status=skills.PROPOSAL_REJECTED, created_at='2300-01-01T00:00:00+00:00',
                     revision=hidden.revision + 1)
    path.write_bytes(skills._encode_record(edited))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.path.samestat(before, path.stat())
    assert service.directory.stat().st_mtime_ns == directory_before.st_mtime_ns
    assert service.show(hidden.proposal_id) == edited
    new_cursor = first(edited)
    assert new_cursor and new_cursor != cursor
    status, expired = _page(server, cursor=cursor, **query)
    assert status == 410 and expired['error']['code'] == 'CURSOR_EXPIRED', expired


def _reject_without_advisory_write(home, row):
    service = skills.SkillProposalService(home)
    observations = []

    def no_space(*args, **kwargs):
        observations.append(service.show(row.proposal_id).status)
        raise OSError(errno.ENOSPC, 'proposal hint')

    with patch.object(skill_proposal_cache, 'write_bytes_atomic_beneath', no_space):
        outcome = service.reject(row.proposal_id, row.revision)
    assert outcome.ok and observations == [skills.PROPOSAL_PENDING, skills.PROPOSAL_REJECTED]
    return service.show(row.proposal_id)


def test_failed_advisory_write_keeps_committed_source_and_reader_recovers(tmp_path, monkeypatch):
    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    budget = 3
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', budget)
    seeded = [_numbered_proposal(ctx.proposal, n) for n in range(9)]
    for row in seeded:
        assert service._create_if_absent(row) == row
    for _ in range(2 * len(seeded)):
        try:
            assert service.page(status=skills.PROPOSAL_REJECTED, limit=1)[0] == ()
            break
        except index.ProposalIndexUnavailable as exc:
            assert exc.code == 'SKILL_PROPOSAL_INDEX_WARMING'
    else:
        pytest.fail('原始拒绝视图未就绪')

    with _independent_writer(budget) as writer:
        rejected = writer.submit(_reject_without_advisory_write, ctx.home, seeded[0]).result(timeout=30)
    assert rejected.status == skills.PROPOSAL_REJECTED and rejected.revision == seeded[0].revision + 1
    for _ in range(2 * len(seeded)):
        try:
            rows, _ = service.page(status=skills.PROPOSAL_REJECTED, limit=1)
        except index.ProposalIndexUnavailable as exc:
            assert exc.code in ('SKILL_PROPOSAL_INDEX_WARMING', 'SKILL_PROPOSAL_INDEX_CHANGED')
        else:
            if rows == (rejected,):
                return
    pytest.fail('缺少派生提示时，有界核验未重新发现权威文件里的拒绝')


def _interrupt_between_publication_phases(home, row, pipe, budget):
    _set_writer_budget(budget)
    native_write = skills.write_json_file_atomic_unlocked

    def pause(path, payload):
        pipe.send('prepared')
        assert pipe.poll(20) and pipe.recv() == 'replace'
        native_write(path, payload)
        pipe.send('replaced')
        assert pipe.poll(20) and pipe.recv() == 'exit'
        os._exit(73)

    with patch.object(skills, 'write_json_file_atomic_unlocked', pause):
        skills.SkillProposalService(home).reject(row.proposal_id, row.revision)


def test_unsettled_portable_publication_rechecks_leaf_after_same_tick_replace(tmp_path, monkeypatch):
    from types import SimpleNamespace

    ctx = _proposal_ctx(tmp_path)
    service, budget = ctx.service, 3
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', budget)
    for n in range(16):
        assert service._create_if_absent(_numbered_proposal(ctx.proposal, n))
    _freeze_directory_tick(monkeypatch, service.directory)
    # 仅让侧车观察者缺少 POSIX 共享锁能力，规范写仍走独立进程的完整正式准入。
    monkeypatch.setattr(skill_proposal_cache, 'json_io', SimpleNamespace(fcntl=None))
    query = {'status': skills.PROPOSAL_REJECTED, 'limit': 1}
    for _ in range(24):
        try:
            assert service.page(**query)[0] == ()
            break
        except index.ProposalIndexUnavailable as error:
            assert error.code == 'SKILL_PROPOSAL_INDEX_WARMING'
    else:
        pytest.fail('规范提案冷索引未收敛')

    scanned = []
    directory_page = index.directory_page

    def collect(*args, **kwargs):
        names, cursor, exhausted = directory_page(*args, **kwargs)
        scanned.extend(name for name in names if not name.startswith('.') and name.endswith('.json'))
        return names, cursor, exhausted

    with monkeypatch.context() as capture:
        capture.setattr(index, 'directory_page', collect)
        for _ in range(4):
            assert service.page(**query)[0] == ()
            if scanned:
                break
    # 使用刚完成核验的规范叶；下一拍目录续点在其后，不靠全扫碰巧发现变化。
    assert scanned
    target = service.show(Path(scanned[0]).stem)
    fork = multiprocessing.get_context('spawn')
    reader, writer = fork.Pipe()
    process = fork.Process(target=_interrupt_between_publication_phases, args=(ctx.home, target, writer, budget))
    process.start()
    writer.close()

    def observe(expected):
        try:
            assert service.page(**query)[0] == expected
        except index.ProposalIndexUnavailable as error:
            assert error.code in {'SKILL_PROPOSAL_INDEX_WARMING', 'SKILL_PROPOSAL_INDEX_CHANGED'}

    try:
        assert reader.poll(20) and reader.recv() == 'prepared'
        publication = skill_proposal_cache.read_proposal_publication(service.directory, budget)
        assert publication[3] and publication[2][-1] == target.proposal_id + '.json'
        before = index.proposal_source_stamp(service.directory)
        observe(())
        reader.send('replace')
        assert reader.poll(20) and reader.recv() == 'replaced'
        rejected = service.show(target.proposal_id)
        assert rejected.status == skills.PROPOSAL_REJECTED and rejected.revision == target.revision + 1
        assert index.proposal_source_stamp(service.directory) == before
        observe((rejected,))
        reader.send('exit')
        process.join(10)
        assert process.exitcode == 73
        assert skill_proposal_cache.read_proposal_publication(service.directory, budget) == publication
        observe((rejected,))
    finally:
        reader.close()
        if process.is_alive():
            process.terminate()
        process.join(10)
        process.close()
