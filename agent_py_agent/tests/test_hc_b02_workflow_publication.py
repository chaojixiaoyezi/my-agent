"""验证工作流提交代次、状态页与正式 SDK 的真实运行时合同。"""
import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent import runtime_sdk
from agent_py_agent.agent.assets.datasource_store import DatasourceStore
from agent_py_agent.agent.assets.descriptor import DataSourceSpec
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.workflows.datasource_runtime import bind_runtime_datasources
from agent_py_agent.agent.workflows.models import StepExecutionRecord, WorkflowRunRecord
from agent_py_agent.agent.workflows.run_list_index import RunListIndex
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore


def _create(store, count, *, run_id='run', status='running', started=10):
    store.owner_home.mkdir(mode=0o700, exist_ok=True)
    steps = tuple(StepExecutionRecord(f's{i}', f'步骤{i}', 'llm_skill_analysis', 'pending', 0, 0, 0, False)
                  for i in range(count))
    record = WorkflowRunRecord(run_id, 'workflow', 'owner', 'manual', status, started, 0, 0,
                               steps=steps, total_steps=count)
    snapshot = {'descriptor': {'id': 'workflow'}, 'steps': [{'step_id': step.step_id} for step in steps]}
    store.create_run(record, snapshot)
    return record


def test_step_and_revision_commit_together_with_uncommitted_writer(tmp_path, monkeypatch):
    store = WorkflowRunStore(tmp_path / 'owner')
    run = _create(store, 2)
    store.save_step_result('run', run.steps[0])
    old = store.load_run('run')
    target = replace(old.steps[0], status='succeeded', output_snapshot={'value': 'published'},
                     escalation_result={'effect_outcome': 'applied'})
    staged, allow_commit = Event(), Event()
    original = store._put_published_step

    def put_then_wait(conn, step, position):
        original(conn, step, position)
        staged.set()
        assert allow_commit.wait(5)

    monkeypatch.setattr(store, '_put_published_step', put_then_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.save_step_result, 'run', target)
        try:
            assert staged.wait(5)
            before = store.load_run('run')
            assert before.revision == old.revision and before.steps[0].status == 'pending'
        finally:
            allow_commit.set()
        new = future.result(timeout=5)
    assert new.revision == old.revision + 1
    assert new.steps[0].output_snapshot == {'value': 'published'}
    assert new.steps[0].escalation_result['effect_outcome'] == 'applied'
    assert new.completed_steps == 1


def test_process_exit_after_step_mutation_leaves_prior_committed_generation(tmp_path):
    store = WorkflowRunStore(tmp_path / 'owner')
    run = _create(store, 1)
    store.save_step_result('run', run.steps[0])
    old = store.load_run('run')
    code = '''
import os
import sys
from dataclasses import replace
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
store = WorkflowRunStore(sys.argv[1])
step = replace(store.load_run('run').steps[0], status='succeeded')
original = store._put_published_step
def crash(*args):
    original(*args)
    os._exit(42)
store._put_published_step = crash
store.save_step_result('run', step)
'''
    checkout = str(Path(__file__).resolve().parents[2])
    completed = subprocess.run([sys.executable, '-c', code, str(store.owner_home)],
                               env={**os.environ, 'PYTHONPATH': checkout}, capture_output=True, timeout=30)
    assert completed.returncode == 42, completed.stderr.decode()
    after = WorkflowRunStore(store.owner_home).load_run('run')
    assert after.revision == old.revision
    assert after.steps[0].status == 'pending' and after.completed_steps == 0


@pytest.mark.parametrize('count', [10, 100, 1000])
def test_step_publication_byte_and_open_cost_track_increments(tmp_path, monkeypatch, count, record_property):
    store = WorkflowRunStore(tmp_path / 'owner')
    run = _create(store, count)
    store.save_step_result('run', run.steps[0])
    run = store.load_run('run')
    byte_count = connections = 0
    encode, writer = store._encode_publication, store._publication_writer

    def encode_count(value):
        nonlocal byte_count
        raw = encode(value)
        byte_count += len(raw.encode())
        return raw

    def count_writer(run_id):
        nonlocal connections
        connections += 1
        return writer(run_id)

    monkeypatch.setattr(store, '_encode_publication', encode_count)
    monkeypatch.setattr(store, '_publication_writer', count_writer)
    monkeypatch.setattr(store, '_legacy_run_snapshot', lambda *_: pytest.fail('已迁移运行不读取旧步骤'))
    started = time.perf_counter()
    for i in range(count):
        run = store.save_step_result('run', replace(run.steps[i], status='succeeded'), known_run=run)
    elapsed = time.perf_counter() - started
    record_property(f'{count}_steps', json.dumps({'encoded_bytes': byte_count, 'write_connections': connections,
                                                 'wall_seconds': elapsed}))
    assert connections == count
    assert byte_count <= 3000 * count
    assert store.load_run('run').completed_steps == count


def test_migration_keeps_legacy_step_and_rejects_late_terminal_step(tmp_path):
    store = WorkflowRunStore(tmp_path / 'owner')
    prior = _create(store, 2)
    folder = store.run_dir('run')
    (folder / 'steps/s0.json').write_text(json.dumps(replace(prior.steps[0], status='succeeded').to_dict()))
    updated = store.save_step_result('run', replace(prior.steps[1], status='running'))
    assert [step.status for step in updated.steps] == ['succeeded', 'running']
    assert store.load_workflow_snapshot('run')['descriptor']['id'] == 'workflow'
    record = replace(updated, status='cancelled')
    store.save_run(record)
    with pytest.raises(ValueError, match='WORKFLOW_RUN_TERMINAL'):
        store.save_step_result('run', replace(updated.steps[1], status='succeeded'))
    assert store.load_run('run').revision == record.revision
    assert store.load_run('run').status == 'cancelled'


def test_status_multi_state_is_keyset_read_only_and_reports_legacy_gap(tmp_path, monkeypatch):
    store = WorkflowRunStore(tmp_path / 'owner')
    cold = WorkflowRunStore(tmp_path / 'cold')
    states = ('running', 'queued', 'paused_for_resume')
    assert cold.status_page(statuses=states)['coverage'] == 'partial'
    assert not cold.owner_home.exists()
    for i, state in enumerate(states):
        record = _create(store, 1, run_id=f'run{i}', status=state, started=20 - i)
        store.save_step_result(record.workflow_run_id, record.steps[0])
    index = RunListIndex(store.owner_home)
    with index.connection() as conn:
        conn.executemany('INSERT INTO legacy VALUES (?)', ((f'legacy-{i}',) for i in range(100000)))
    monkeypatch.setattr(RunListIndex, 'connection', lambda *_: pytest.fail('状态读取不能打开写连接'))
    monkeypatch.setattr(WorkflowRunStore, '_lock', lambda *_: pytest.fail('状态读取不能等待运行锁'))
    before = {p: p.stat().st_mtime_ns for p in store.owner_home.rglob('*') if p.is_file()}
    tool = WorkflowsTool(store.owner_home)
    one = tool._status({'limit': 2})
    assert [row['workflow_run_id'] for row in one['runs']] == ['run0', 'run1']
    assert one['coverage'] == 'partial' and one['truncated'] and one['read_count'] == 2
    two = tool._status({'limit': 2, 'status_cursor': one['next_cursor']})
    assert [row['workflow_run_id'] for row in two['runs']] == ['run2']
    assert not two['truncated'] and two['read_count'] == 1 and two['next_cursor'] is None
    assert {p: p.stat().st_mtime_ns for p in store.owner_home.rglob('*') if p.is_file()} == before


@pytest.fixture
def datasource(tmp_path):
    store = DatasourceStore(tmp_path / 'owner')
    store.owner_home.mkdir()
    path = store.owner_home / 'values.sqlite3'
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('CREATE TABLE data(id INTEGER PRIMARY KEY, value BLOB)')
        conn.executemany('INSERT INTO data VALUES (?,?)', ((i, b'a' * 300) for i in range(1500)))
    store.save_datasource({'datasource_id': 'data', 'kind': 'sqlite', 'title': '数据', 'database_path': str(path)})
    return store, path


def test_sdk_pages_bound_bytes_and_release_reader_after_early_close(datasource):
    store, path = datasource
    spec = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read_write'})
    with bind_runtime_datasources(store, [spec]):
        assert runtime_sdk.query_sql('data', 'SELECT id FROM data WHERE id=?', [1]) == [{'id': 1}]
        with runtime_sdk.query_sql_pages('data', 'SELECT * FROM data ORDER BY id', max_rows=5, max_bytes=1000) as pages:
            page = next(pages)
            assert [row['id'] for row in page.rows] == [0, 1, 2] and page.bytes_read <= 1000
            assert [row['id'] for row in next(pages).rows] == [3, 4, 5]
        with pytest.raises(StopIteration):
            next(pages)
        with closing(sqlite3.connect(path, timeout=0)) as writer, writer:
            writer.execute('BEGIN EXCLUSIVE')
            writer.execute('DELETE FROM data WHERE id=0')
        with pytest.raises(PermissionError, match='READ_ONLY'):
            with runtime_sdk.query_sql_pages('data', 'DELETE FROM data'):
                pytest.fail('分页入口不能写入')


def test_sdk_one_shot_overflow_rollback_and_readonly_continuation(datasource):
    store, path = datasource
    read = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read'})
    write = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read_write'})
    with bind_runtime_datasources(store, [read]):
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded) as error:
            runtime_sdk.query_sql('data', 'SELECT id FROM data ORDER BY id')
        assert error.value.reason == 'rows' and error.value.continuation['method'] == 'query_sql_pages'
        with runtime_sdk.query_sql_pages('data', 'SELECT id FROM data ORDER BY id') as pages:
            assert sum(len(page.rows) for page in pages) == 1500
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded, match='row_bytes'):
            with runtime_sdk.query_sql_pages('data', 'SELECT value FROM data', max_bytes=100) as pages:
                next(pages)
    with bind_runtime_datasources(store, [write]):
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded) as reader_error:
            runtime_sdk.query_sql('data', 'SELECT id FROM data ORDER BY id')
        assert reader_error.value.continuation['method'] == 'query_sql_pages'
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded) as error:
            runtime_sdk.query_sql('data', "UPDATE data SET value=X'02' RETURNING id")
        assert error.value.outcome == 'rolled_back'
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('SELECT count(*) FROM data WHERE length(value)=300').fetchone() == (1500,)

def test_sdk_page_deadline_interrupts_sql_and_connection_closes(datasource):
    store, path = datasource
    spec = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read'})
    sql = ('WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<100000000) '
           'SELECT sum(n) FROM seq')
    with bind_runtime_datasources(store, [spec]):
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded, match='timeout'):
            with runtime_sdk.query_sql_pages('data', sql, timeout=0.01) as pages:
                next(pages)
        assert runtime_sdk.query_sql('data', 'SELECT id FROM data WHERE id=1') == [{'id': 1}]
    with closing(sqlite3.connect(path, timeout=0)) as conn:
        conn.execute('BEGIN EXCLUSIVE')
