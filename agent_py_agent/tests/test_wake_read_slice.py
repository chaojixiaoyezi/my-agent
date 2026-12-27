"""读到任务中途用完本片时，不越过这份原件。"""
import json
import logging
import time
from collections import Counter

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common.json_io import check_io_deadline
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture(params=['local/main', 'providers/feishu/users/ou_wake'])
def home(tmp_path, request):
    return tmp_path / 'owners' / request.param


def _tasks(home, *, old):
    folder = home / 'workspace/runtime/workspaces/main/conversations/tasks'
    folder.mkdir(parents=True)
    for i in range(3):
        key = f'task-{i}'
        target = ('tasks' if old else 'runs') + f'/2026-12-01/legacy-{i}'
        state = home / target / 'work/state.json'
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({'task_id': key, 'status': 'RUNNING'}))
        link = {'task_id': key, 'status': 'active'}
        if not old:
            link['task_path'] = target
        (folder / f'{key}.json').write_text(json.dumps(link))
    return folder


def _scan(home):
    repo = RuntimeRepository(home / 'runtime.db')
    queue = discovery.WakeReconcileQueue(home, time.time())
    cursor = None
    for turn in range(64):
        scan = discovery.unfinished_task_ids_slice(
            home, entry_limit=128, time_budget=5, cursor=cursor, reader=repo, queue=queue,
        )
        if scan.cursor is None:
            return scan, turn
        assert scan.stop_reason == 'budget' and queue.finished is None
        cursor = scan.cursor
    pytest.fail('扫描未从本次读取继续')


@pytest.mark.parametrize('source', ['link', 'ledger', 'locator', 'legacy'])
def test_expiry_revisits_middle_task_without_losing_page(home, source, monkeypatch, caplog):
    _tasks(home, old=source in ('legacy', 'locator'))
    caplog.set_level(logging.WARNING)
    read = discovery._unfinished_task_record
    locate = discovery._discovery_indexed_state_path
    attempts = []
    processed = Counter()

    def expire_middle(key):
        attempts.append(key)
        if len(attempts) in (2, 3):
            check_io_deadline(time.monotonic() - 1)

    def record(root, path, mode, task_id):
        if (source == 'legacy' and task_id is None) or source == mode:
            expire_middle(path)
        generation, row = read(root, path, mode, task_id)
        if mode == 'ledger' and row:
            processed[row['task_id']] += 1
        return generation, row

    def indexed(root, task_id, read):
        if source == 'locator':
            expire_middle(task_id)
        return locate(root, task_id, read)

    monkeypatch.setattr(discovery, '_unfinished_task_record', record)
    monkeypatch.setattr(discovery, '_discovery_indexed_state_path', indexed)
    scan, turn = _scan(home)
    assert turn >= 2 and scan.complete
    assert attempts[1] == attempts[2] == attempts[3]
    assert sorted(scan.task_ids) == ['task-0', 'task-1', 'task-2']
    assert not scan.deferred_task_ids and processed == Counter(scan.task_ids)
    assert 'WAKE_TASK_UNREADABLE' not in caplog.text


@pytest.mark.parametrize('legacy', [False, True])
def test_real_read_failure_still_warns_once(home, monkeypatch, caplog, legacy):
    _tasks(home, old=legacy)
    read = discovery._unfinished_task_record

    def unavailable(root, path, mode, task_id):
        if mode == 'ledger' and path.parents[1].name == 'legacy-1':
            raise BlockingIOError(11, 'source unavailable')
        return read(root, path, mode, task_id)

    monkeypatch.setattr(discovery, '_unfinished_task_record', unavailable)
    for _ in range(2):
        scan, _ = _scan(home)
        assert sorted(scan.task_ids) == ['task-0', 'task-2']
    warnings = [r.message for r in caplog.records if 'WAKE_TASK_UNREADABLE' in r.message]
    assert len(warnings) == 1 and 'source unavailable' in warnings[0]
