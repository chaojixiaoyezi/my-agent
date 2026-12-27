"""读到任务中途用完本片时，不越过这份原件。"""
import json
import logging
import os
import sqlite3
import time
from collections import Counter
from concurrent.futures import CancelledError
from contextlib import ExitStack, closing

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common.json_io import check_io_deadline
from agent_py_agent.agent.io import sqlite_probe
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import home_indexes, task_record_pack


@pytest.fixture(params=['local/main', 'providers/feishu/users/ou_wake'])
def home(tmp_path, request):
    return tmp_path / 'owners' / request.param


def _tasks(home, *, old, count=3, width=1):
    for i in range(count):
        folder = home / f'workspace/runtime/workspaces/w{i % width}/conversations/tasks'
        folder.mkdir(parents=True, exist_ok=True)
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


def _projection(home, count):
    with home_indexes.task_ref_projection(home) as (scope, db):
        db.executemany("INSERT INTO task_refs VALUES (?,?,?,'publisher')", (
            (scope.owner_id, f"task-{i}", f"tasks/2026-12-01/legacy-{i}") for i in range(count)
        ))
    return scope


def _open_files(*files):
    ids = {(st.st_dev, st.st_ino) for st in files}
    with os.scandir('/dev/fd') as entries:
        opened = (os.fstat(int(entry.name)) for entry in entries if entry.name.isdigit())
        return sum((st.st_dev, st.st_ino) in ids for st in opened)


@pytest.mark.skipif(os.name == 'nt', reason='通过 /dev/fd 核对只读连接的真实描述符')
@pytest.mark.parametrize('when', ['inside', 'between'])
@pytest.mark.parametrize('change', ['replace', 'lock', 'damage', 'remove'])
def test_slice_locator_changes(home, monkeypatch, when, change):
    _tasks(home, old=True)
    path = _projection(home, 3).projection
    other = path.with_suffix('.next')
    with closing(sqlite3.connect(other)) as db:
        db.execute('CREATE TABLE task_refs(owner_id,task_id,path,origin)')
    if change == 'damage':
        other.write_bytes(b'broken database' * 100)
    files = path.stat(), other.stat()
    indexed = discovery._discovery_indexed_state_path
    attempts, found = [], []

    with ExitStack() as stack:
        def swap():
            if change == 'remove':
                path.unlink()
            else:
                other.replace(path)
            if change == 'lock':
                stack.enter_context(closing(sqlite3.connect(path))).execute('BEGIN EXCLUSIVE')

        def lookup(root, key, read):
            attempts.append(key)
            if len(attempts) == 3:
                check_io_deadline(0)
            parts = indexed(root, key, read)
            found.append(parts)
            if len(attempts) == 1 and when == 'inside':
                swap()
            return parts

        monkeypatch.setattr(discovery, '_discovery_indexed_state_path', lookup)
        first = discovery.unfinished_task_ids_slice(home, entry_limit=128, time_budget=5)
        assert first.cursor and first.cursor.pending_read and all(found) and len(found) == 2
        assert not _open_files(files[0])
        if when == 'between':
            swap()
        last = discovery.unfinished_task_ids_slice(home, cursor=first.cursor, entry_limit=128, time_budget=5)
    assert attempts[2] == attempts[3] and last.cursor is None and not _open_files(*files)
    if change in ('lock', 'damage'):
        assert last.stop_reason == 'source_unreadable' and last.deferred_task_ids == (attempts[2],)
        assert set(last.task_ids) == set(attempts[:2])
    else:
        assert last.complete and set(last.task_ids) == set(attempts) and found[2] is None


@pytest.mark.skipif(os.name == 'nt', reason='通过 /dev/fd 核对取消时的真实描述符')
def test_cancel_locator_lookup(home, monkeypatch):
    _tasks(home, old=True)
    file = _projection(home, 3).projection.stat()
    indexed = discovery._discovery_indexed_state_path

    def cancel(root, key, read):
        assert indexed(root, key, read) and _open_files(file)
        raise CancelledError

    monkeypatch.setattr(discovery, '_discovery_indexed_state_path', cancel)
    with pytest.raises(CancelledError):
        discovery.unfinished_task_ids_slice(home, entry_limit=128, time_budget=5)
    assert not _open_files(file)


def _open_runs(home, count):
    repo = RuntimeRepository(home / 'runtime.db')
    owner = home_indexes.task_ref_lookup_scope(home).owner_id
    for i in range(count):
        key = f'task-{i}'
        run = repo.record_run_creation(owner_id=owner, goal='wake', conversation_task_id=key, run_id=key, role='main')
        repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done", attempt_id=run["attempt_id"])
    return repo


@pytest.mark.parametrize('count,width', [(20, 5), (200, 50)])
def test_slice_file_calls(home, monkeypatch, count, width):
    _tasks(home, old=True, count=count, width=width)
    scope = _projection(home, count)
    runs = count // 2
    repo = _open_runs(home, runs)
    calls = Counter()

    def track(module, name, locator=False):
        original = getattr(module, name)

        def counted(*args, **kwargs):
            if not locator or str(args[0]).startswith(str(scope.projection)):
                calls[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)

    for name in ('stat', 'lstat'):
        track(os, name, True)
    for name in ('open_budgeted_sqlite', '_opened_sqlite_header'):
        track(sqlite_probe, name, True)
    track(home_indexes, 'task_ref_lookup_scope')
    track(discovery, 'read_bytes_beneath')
    track(discovery, '_task_run_link_generation')
    track(discovery.nofollow_fs, 'list_names_beneath')
    track(task_record_pack, 'has_packed_stream')
    scan = discovery.unfinished_task_ids_slice(home, reader=repo, entry_limit=50000, time_budget=30)
    print(count, width, calls, calls.total() / count)
    assert scan.complete and set(scan.task_ids) == {f'task-{i}' for i in range(runs, count)}
    assert calls['read_bytes_beneath'] == 2 * count + runs
    assert calls['task_ref_lookup_scope'] == calls['_opened_sqlite_header'] == 1
    assert calls['open_budgeted_sqlite'] == 2  # 冷 WAL 先借描述符读头，再开只读快照。
    assert calls['list_names_beneath'] == width and calls['has_packed_stream'] == 1
    assert not calls['_task_run_link_generation']
    assert calls.total() <= 5 * count


@pytest.mark.parametrize('count', [2, 4], ids=['list', 'point'])
@pytest.mark.parametrize('before,after', [(None, 'completed'), ('completed', None), ('completed', 'interrupted')])
@pytest.mark.parametrize('before_commit', [False, True])
def test_slice_link_change(home, monkeypatch, count, before, after, before_commit):
    from agent_py_agent.tests.support.slice_clock import slice_clock

    path = _tasks(home, old=False, count=count) / 'task-1.json'
    repo = _open_runs(home, 2)
    snapshot = discovery._task_run_link_snapshot_steps
    clock = slice_clock(monkeypatch, discovery)

    def change(status):
        if status is None:
            return path.unlink()
        path.write_text(json.dumps(dict(task_id='task-1', status=status)))

    def pause(stores, task_id, **kwargs):
        for proof in snapshot(stores, task_id, **kwargs):
            if proof is not None and task_id == ('task-1' if before_commit else 'task-0'):
                clock.now += 10
            yield proof

    change(before)
    monkeypatch.setattr(discovery, '_task_run_link_snapshot_steps', pause)
    first = discovery.unfinished_task_ids_slice(home, reader=repo, entry_limit=256, time_budget=5)
    assert first.cursor is not None
    change(after)
    last = discovery.unfinished_task_ids_slice(home, cursor=first.cursor, entry_limit=256, time_budget=5)
    assert last.complete
    with repo._runtime_connection() as conn:
        reasons = [json.loads(row[0])['reason'] for row in conn.execute(
            "SELECT payload_json FROM runtime_events WHERE event_type='task_run.closed'")]
    expected = f'conversation_task_{after}' if after else 'no_conversation_task'
    assert reasons == ([] if before_commit else [expected])


@pytest.mark.parametrize('channel', ['local_main', 'feishu'])
def test_slice_reads_packed_links(tmp_path, channel):
    from unittest.mock import patch

    from agent_py_agent.tests import test_fr_monitor_task_record_pack as monitor

    env = monitor._home(tmp_path, channel, 'workspace')
    monitor._activate(env)
    keys = [monitor._run(env, i) for i in range(2)]
    monitor._maintain(env, time.time() + monitor.GRACE + 60)
    repo = RuntimeRepository(env.root / 'runtime.db')
    for key in keys:
        assert not env.store.storage.task_path(key).exists()
        run = repo.record_run_creation(owner_id=env.home.owner_id, conversation_task_id=key, run_id=key, role='main')
        repo.settle_agent_run(agent_run_id=run['agent_run_id'], status='done', attempt_id=run['attempt_id'])
    with patch.object(task_record_pack, 'has_packed_stream', wraps=task_record_pack.has_packed_stream) as probe:
        assert discovery.unfinished_task_ids_slice(env.root, reader=repo, entry_limit=256, time_budget=5).complete
        probe.assert_called_once_with(env.root, task_record_pack.TASK_RECORD_STREAM)
    with repo._runtime_connection() as conn:
        closed = {json.loads(r[0])['task_id']: json.loads(r[0])['reason'] for r in conn.execute(
            "SELECT payload_json FROM runtime_events WHERE event_type='task_run.closed'")}
    assert closed == dict.fromkeys(keys, 'conversation_task_completed')
