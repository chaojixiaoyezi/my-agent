"""原生写入持续到达时，核验旧暖页与同窗口未加锁的外部文件变更。"""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event

import pytest

from agent_py_agent.agent.capability import skill_proposal_index as index
from agent_py_agent.agent.capability import skill_proposals as skills
from agent_py_agent.tests import test_consolidated_c9_g1 as c9
from agent_py_agent.tests.test_r2_page_learning_candidates import _page
from agent_py_agent.tests.test_skill_proposals import _proposal_ctx

v13_native = c9.v13_native


@pytest.mark.parametrize('read_deleted_page', [False, True])
def test_warm_pages_reconcile_external_create_and_delete_during_continuous_writes(tmp_path, monkeypatch, read_deleted_page):
    ctx = _proposal_ctx(tmp_path)
    service, template = ctx.service, ctx.proposal
    budget = 3
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', budget)

    def proposal(number, status=skills.PROPOSAL_PENDING):
        source = replace(template.source, candidate_id=f'memory-candidate-verify-{number}')
        identifier = skills.skill_proposal_id(source.candidate_id, source.content_hash)
        return replace(template, source=source, proposal_id=identifier, status=status,
                       created_at=f'2099-01-01T00:00:00.{number:06d}+00:00')

    def path(row):
        return service.directory / (row.proposal_id + '.json')

    writers = [proposal(n) for n in range(15)]
    survivor = proposal(200, skills.PROPOSAL_REJECTED)
    removed = proposal(201, skills.PROPOSAL_COMMITTED)
    external = proposal(202)
    for row in [*writers, removed, survivor]:
        path(row).write_bytes(skills._encode_record(row))
    staged = tmp_path / 'new-external.json'
    staged.write_bytes(skills._encode_record(external))

    atomic_write = skills.write_json_file_atomic_unlocked

    def native_write_with_external_changes(target, payload):
        atomic_write(target, payload)
        if target == path(writers[0]):
            # 原生写持锁，下一句返回后才会采集 after；子进程不参与该锁。
            subprocess.run([sys.executable, '-c',
                            'import os,sys; os.replace(sys.argv[1], sys.argv[2]); os.unlink(sys.argv[3])',
                            staged, path(external), path(removed)], check=True, timeout=10, cwd=tmp_path)

    monkeypatch.setattr(skills, 'write_json_file_atomic_unlocked', native_write_with_external_changes)
    page, refresh, read = index.directory_page, index._refresh, skills._read_proposal
    metadata, checked, bodies = [], [], []
    connection = None

    def count_page(*args, **kwargs):
        names, cursor, exhausted = page(*args, **kwargs)
        metadata.extend(names)
        return names, cursor, exhausted

    def count_refresh(db, leaf, read_body, epoch):
        nonlocal connection
        if connection is None:
            connection = db
        assert db is connection, '核验进度必须跨请求前进，不能靠关闭旧投影重建'
        checked.append(leaf.name)
        return refresh(db, leaf, read_body, epoch)

    def count_body(leaf):
        bodies.append(leaf.name)
        return read(leaf)

    monkeypatch.setattr(index, 'directory_page', count_page)
    monkeypatch.setattr(index, '_refresh', count_refresh)
    monkeypatch.setattr(skills, '_read_proposal', count_body)

    for _ in range(len(writers)):
        try:
            rows, _ = service.page(limit=1, status=skills.PROPOSAL_COMMITTED)
            break
        except index.ProposalIndexUnavailable as exc:
            assert exc.code == 'SKILL_PROPOSAL_INDEX_WARMING'
    else:
        pytest.fail('初始索引未建成')
    assert rows == (removed,)

    @contextmanager
    def one_action():
        metadata.clear()
        checked.clear()
        bodies.clear()
        yield
        assert len(metadata) <= budget
        assert len(checked) <= budget + 1  # 另有一个当次原生写入的精确 ID。
        assert len(bodies) <= budget + 2  # 写时须读当前版本，读页须复验展示行。

    for number, row in enumerate(writers):
        with one_action():
            assert service.reject(row.proposal_id, row.revision).ok
        if read_deleted_page and number == 0:
            with one_action():
                try:
                    old_page, _ = service.page(limit=1, status=skills.PROPOSAL_COMMITTED)
                    assert not old_page
                except index.ProposalIndexUnavailable as exc:
                    assert exc.code == 'SKILL_PROPOSAL_INDEX_CHANGED'
        with one_action():
            stable, _ = service.page(limit=1, status=skills.PROPOSAL_REJECTED)
            assert stable == (survivor,)
    assert not path(removed).exists() and path(external).exists()
    # 之前可返回的记录已经外删；未曾点查的新增项也要在不断写入的核验车道被发现。
    with one_action():
        committed, _ = service.page(limit=1, status=skills.PROPOSAL_COMMITTED)
        assert not committed
    with one_action():
        pending, _ = service.page(limit=1, status=skills.PROPOSAL_PENDING)
        assert pending == (external,)


def test_native_reject_after_key_selection_preserves_eight_warm_http_pages(v13_native, monkeypatch):
    server, agent = v13_native
    _, template = c9._seed_lesson(agent)
    service = skills.SkillProposalService(c9._user_paths(agent))
    projection = index.index_for(service.directory)
    monkeypatch.setattr(skills, '_S1_PRUNE_MAX_INSPECT_COUNT', 3)
    ids = []
    for n in range(12):
        source = replace(template.source, candidate_id=f'memory-candidate-racing-native-{n}')
        identifier = skills.skill_proposal_id(source.candidate_id, source.content_hash)
        row = replace(template, source=source, proposal_id=identifier, created_at=f'2099-01-01T00:00:00.{n:06d}+00:00')
        assert service._create_if_absent(row) == row
        ids.append(identifier)
    query = {'kind': 'skill', 'status': 'pending', 'limit': 1}
    for _ in ids:
        status, before = _page(server, **query)
        if status == 200:
            break
        assert {'key': 'reason', 'value': 'SKILL_PROPOSAL_INDEX_WARMING'} in before['error']['details']
    assert status == 200 and before['data']['items'][0]['candidate_id'] == ids[-1]
    with projection.pool.checkout() as db:
        progress = db.proposal_progress
        original_build, generation = progress.build, progress.generation

    selected, verify_body = Event(), Event()
    original_show = skills.SkillProposalService.show

    def hold_selected(reader, identifier):
        if identifier == ids[-1] and not selected.is_set():
            selected.set()
            assert verify_body.wait(10)
        return original_show(reader, identifier)

    monkeypatch.setattr(skills.SkillProposalService, 'show', hold_selected)
    with ThreadPoolExecutor(max_workers=1) as worker:
        old = worker.submit(_page, server, **query)
        try:
            assert selected.wait(10), '读取者尚未从 G1 选出目标行'
            # 模拟另一个在役索引读者。写者的非阻塞核验不能取得锁，真实原档已经提交。
            with projection.lock:
                assert service.reject(ids[-1], template.revision).ok
                after = index.directory_generation(service.directory)
                assert progress.generation == generation and after != generation
                with projection.hint_lock:
                    assert (generation, after, ids[-1] + '.json') in projection.changes
        finally:
            verify_body.set()
        status, changed = old.result(timeout=10)
    assert status == 503 and {'key': 'reason', 'value': 'SKILL_PROPOSAL_INDEX_CHANGED'} in changed['error']['details']

    for expected in reversed(ids[-9:-1]):
        status, page = _page(server, **query)
        assert status == 200, page.get('error', {}).get('details', [])
        assert [r['candidate_id'] for r in page['data']['items']] == [expected]
        query['cursor'] = page['data']['next_cursor']
    with projection.pool.checkout() as db:
        assert db.proposal_progress is progress and progress.complete and progress.build is original_build
