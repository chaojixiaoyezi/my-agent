"""跨进程工作流队列、审核代次、进程证明和文件描述符见证。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.workflow_review_dispatch import _review_dispatch_generation
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.conversation.background_execution import (
    collect_background_execution_result,
)
from agent_py_agent.agent.conversation.goal_progress_fuse import (
    FUSE_METADATA_KEY,
    WAKE_SNAPSHOT_KEY,
    goal_progress_snapshot,
    slice_progress_evidence,
)
from agent_py_agent.agent.conversation.runtime import _frozen_goal_slice_report_fields
from agent_py_agent.agent.workflows import concurrency_policy as policy
from agent_py_agent.agent.workflows import run_list_index, script_runner
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.orphan_maintenance import recover_local_queue_page
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore, _RunBusy
from agent_py_agent.tests.test_goal_progress_fuse import _goal_store


def _definition():
    return {
        'descriptor': {'id': 'b3-durable', 'kind': 'workflow', 'name': '队列接手',
                       'access_targets': [], 'data_sources': [], 'credential_refs': [], 'io_contract': {}},
        'steps': [{'step_id': 'extract', 'name': '确定性输出', 'mode': 'deterministic_script',
                   'script_id': 'b3-queue-proof'}],
    }


_submit_initial_queue = """
import json
import sys
from agent_py_agent.agent.workflows.engine import WorkflowEngine
engine = WorkflowEngine(sys.argv[1])
definition = json.loads(sys.argv[2])
for run_id in sys.argv[3:]:
    queued = engine.run_workflow(definition, {'value': run_id}, concurrency_policy='queue', workflow_run_id=run_id)
    assert queued['status'] == 'queued', queued
    print(queued['workflow_run_id'], flush=True)
"""


def _wait_run(engine, run_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        run = engine.store.load_run(run_id)
        if run.status in ('succeeded', 'failed', 'cancelled', 'skipped'):
            return run
        time.sleep(.02)
    pytest.fail(f'{run_id} remains {engine.store.load_run(run_id).status}')


@pytest.mark.skipif(not policy._supported(), reason='requires cross-process filesystem gate')
def test_dead_submitter_tickets_keep_fifo_cancel_proof_and_original_nonce(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    engine = WorkflowEngine(tmp_path)
    ScriptStore(tmp_path).save_script(AssetDescriptor('b3-queue-proof', 'script', '队列证明'),
        'printf \'%s\\n\' \'{"value":7}\'\n', entrypoint='run.sh', interpreter='sh')
    order, original = [], WorkflowEngine._drive
    busy, start = Event(), WorkflowEngine._execute_frozen_start

    def contend(self, run_id, definition, **options):
        if run_id == 'first' and not busy.is_set():
            busy.set()
            raise _RunBusy('模拟同一资产 claim 的短探针持锁')
        return start(self, run_id, definition, **options)

    def observe(self, record, definition, first):
        order.append(record.workflow_run_id)
        return original(self, record, definition, first)

    monkeypatch.setattr(WorkflowEngine, '_drive', observe)
    monkeypatch.setattr(WorkflowEngine, '_execute_frozen_start', contend)

    def holder():
        entered.set()
        assert release.wait(40)

    with ThreadPoolExecutor(max_workers=3) as pool:
        future = pool.submit(policy.dispatch, tmp_path, 'workflow', 'b3-durable', 'holder', 'queue', holder)
        try:
            assert entered.wait(5)
            run_ids = ('first', 'cancelled', 'second')
            child = subprocess.run([sys.executable, '-B', '-c',
                _submit_initial_queue, str(tmp_path), json.dumps(_definition()), *run_ids],
                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=30)
            assert child.returncode == 0 and child.stdout.splitlines() == list(run_ids), child.stderr
            scope = policy._scope(tmp_path, 'workflow', 'b3-durable', 'first')
            with policy._gate(scope) as directory:
                tickets = {row['run_id']: row['nonce'] for row in policy._queue(scope, directory)}
            engine.cancel_workflow_run('cancelled', expected_revision=engine.store.load_run('cancelled').revision,
                                       operation_key='b3-fifo-cancel-ab91')
            # 原持有者还活跃时，显式 resume 和两个维护者只能登记承办，不能绕过资产占用。
            assert engine.resume_workflow_run('first')['status'] == 'queued'
            attempts = [pool.submit(recover_local_queue_page, tmp_path) for _ in range(2)]
            assert all(attempt.result(8)['examined'] >= 2 for attempt in attempts)
            assert order == []
        finally:
            release.set()
        future.result(10)
    for run_id in ('first', 'second'):
        run = _wait_run(engine, run_id)
        assert run.status == 'succeeded', run.to_dict()
        assert run.inputs == {'value': run_id}
        assert run.steps[0].output_snapshot == {'value': 7}
    assert engine.store.load_run('cancelled').status == 'cancelled'
    assert busy.is_set() and order == ['first', 'second']
    for run_id in order:
        claim = engine.store._read(run_id, 'run.json')['concurrency_claim']
        assert claim['record']['nonce'] == tickets[run_id]


@pytest.mark.parametrize('child_state', ['done', 'running', 'unknown', None])
def test_review_dispatch_reuses_live_batch_or_derives_same_next_key(child_state):
    original = 'workflow-review-dispatch-candidate'
    requirement = SimpleNamespace(author_principal_id='author')
    run = SimpleNamespace(owner_id='local/main')
    prior = SimpleNamespace(result={'ok': True, 'result_envelope': {'schedule_lifecycle': {
        'recorded_run_ids': ['child'], 'start_status': 'accepted'}}})

    def lookup(run_id):
        if run_id == 'author':
            return {'agent_run_id': 'parent-internal'}
        return {'parent_agent_run_id': 'parent-internal', 'status': child_state} if child_state else None

    runtime = SimpleNamespace(agent_run_for_run_id=lookup)
    operations = SimpleNamespace(get_tool_operation=lambda **query: prior if query['operation_id'] == original else None)
    key, receipt = _review_dispatch_generation(operations, runtime, run, requirement, original)
    if child_state == 'done':
        assert key != original and receipt is None
        assert _review_dispatch_generation(operations, runtime, run, requirement, original) == (key, None)
    elif child_state == 'running':
        assert key == original and receipt['child_run_ids'] == ['child']
    else:
        assert receipt['code'] == 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN'


def test_script_cleanup_timeout_and_visible_group_are_never_confirmed(monkeypatch):
    def wait(timeout):
        assert 0 <= timeout <= .5
        raise subprocess.TimeoutExpired('script', timeout)

    process = SimpleNamespace(pid=77, returncode=None, wait=wait)
    monkeypatch.setattr(script_runner, '_terminate', lambda *args, **kw: (False, None))
    result = script_runner._cleanup_process(process, birth='original-birth')
    assert result['exception_type'] == 'TimeoutExpired'
    assert result['birth_token'] == 'original-birth'
    assert result['leader_exited'] is False and result['effect_outcome'] == 'unknown'

    if os.name == 'posix':
        process.returncode = 0
        process.wait = lambda timeout: 0
        monkeypatch.setattr(script_runner, '_script_group_gone', lambda pid: False)
        assert script_runner._cleanup_process(process)['group_gone'] is False


@pytest.mark.skipif(os.name != 'posix', reason='POSIX descriptor witness')
def test_projection_fd_probes_do_not_scale_and_replacement_fails_closed(tmp_path, monkeypatch):
    from agent_py_agent.agent.io import sqlite_pool

    path = tmp_path / 'data/f05.sqlite'
    connect, fstat = sqlite_pool.open_budgeted_sqlite, os.fstat
    test_thread = get_ident()
    low_fd_counts, high_fd_counts = [], []
    attempts = low_fd_counts

    def observed_open(file, *args, before_connect=None, **kwargs):
        if file != path or get_ident() != test_thread:
            return connect(file, *args, before_connect=before_connect, **kwargs)

        def start_attempt():
            attempts.append(0)
            before_connect()

        return connect(file, *args, before_connect=start_attempt, **kwargs)

    def count(fd):
        if get_ident() == test_thread:
            attempts[-1] += 1
        return fstat(fd)

    class ProjectionOS:
        def __getattr__(self, name):
            return count if name == 'fstat' else getattr(os, name)

    with monkeypatch.context() as patched:
        patched.setattr(run_list_index, 'os', ProjectionOS())
        patched.setattr(sqlite_pool, 'open_budgeted_sqlite', observed_open)
        with run_list_index.index_connection(tmp_path, path.name) as conn:
            conn.execute('CREATE TABLE observations (value TEXT)')
        with ExitStack() as stack:
            for _ in range(256):
                stack.enter_context(open(os.devnull, 'rb'))
            attempts = high_fd_counts
            with run_list_index.index_connection(tmp_path, path.name) as conn:
                conn.execute('INSERT INTO observations VALUES (?)', ('one',))

    # 每次真实打开最多两次父目录校验与打开前后各八个 FD 槽，目录变动只触发有界重开。
    for counts in (low_fd_counts, high_fd_counts):
        assert 1 <= len(counts) <= 3, counts
        assert all(0 < count <= 18 for count in counts), counts

    with monkeypatch.context() as patched:
        patched.setattr(run_list_index, 'lowest_free_descriptor', lambda: None)
        with run_list_index.index_connection(tmp_path, 'f05.sqlite') as conn:
            assert conn.execute('SELECT value FROM observations').fetchone()[0] == 'one'

    alias = path.with_suffix('.hardlink')
    os.link(path, alias)
    with pytest.raises(ValueError, match='链接'):
        with run_list_index.index_connection(tmp_path, path.name):
            pytest.fail('hardlink opened')
    alias.unlink()

    def substituted(file, target, *, before_connect, **kwargs):
        alternate = path.with_suffix('.old')
        before_connect()
        path.rename(alternate)
        path.touch()
        try:
            return connect(file, target, **kwargs)
        finally:
            path.unlink()
            alternate.rename(path)

    monkeypatch.setattr(sqlite_pool, 'open_budgeted_sqlite', substituted)
    with pytest.raises(PermissionError, match='DATASOURCE_SQLITE_PATH_REPLACED'):
        with run_list_index.index_connection(tmp_path, path.name):
            pytest.fail('replacement opened')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX descriptor witness')
def test_publication_reopens_after_sibling_run_changes_private_ancestor(tmp_path, monkeypatch):
    store = WorkflowRunStore(tmp_path)
    opened, sibling_published = Event(), Event()
    connect = sqlite3.connect
    primary_connections = []

    def pause_first_primary_connect(target, **options):
        if primary_connections and target.endswith('/primary/publication.sqlite3?mode=rw'):
            with pytest.raises(sqlite3.ProgrammingError, match='closed database'):
                primary_connections[0].execute('SELECT 1')
        connection = connect(target, **options)
        if target.endswith('/primary/publication.sqlite3?mode=rw'):
            primary_connections.append(connection)
            if len(primary_connections) == 1:
                opened.set()
                assert sibling_published.wait(5), '同级运行未发表'
        return connection

    def publish(run_id):
        with store._publication_writer(run_id) as conn:
            conn.execute('INSERT INTO publication VALUES (1,?)', (run_id,))

    # 模拟 unix VFS 复用库 FD 或新 FD 超出有界探测窗口，仍走真实 SQLite 打开与写入。
    monkeypatch.setattr(run_list_index, 'lowest_free_descriptor', lambda: None)
    monkeypatch.setattr(sqlite3, 'connect', pause_first_primary_connect)
    with ThreadPoolExecutor(max_workers=1) as pool:
        primary = pool.submit(publish, 'primary')
        try:
            assert opened.wait(5), '主运行尚未打开发表库'
            publish('sibling')
        finally:
            sibling_published.set()
        primary.result(timeout=5)

    assert len(primary_connections) == 2
    for run_id in ('primary', 'sibling'):
        with store._publication_reader(run_id) as conn:
            assert conn.execute('SELECT body FROM publication').fetchall() == [(run_id,)]


@pytest.mark.skipif(os.name != 'posix', reason='POSIX descriptor witness')
@pytest.mark.parametrize('replace_leaf', [False, True])
def test_projection_retry_never_yields_unproven_connection(tmp_path, monkeypatch, replace_leaf):
    from agent_py_agent.agent.io import sqlite_pool

    connect = sqlite_pool.open_budgeted_sqlite
    connections = []

    def churn(file, target, **options):
        if connections and replace_leaf:
            file.rename(file.with_suffix('.old'))
            file.touch()
        connection = connect(file, target, **options)
        connections.append(connection)
        stamp = file.parent.stat().st_ctime_ns
        sibling = file.with_name(f'sibling-{len(connections)}')
        for _ in range(100):
            sibling.touch()
            if file.parent.stat().st_ctime_ns != stamp:
                return connection
            # 连续目录操作可能落在同一文件系统时钟刻度，需要观察到真实的下一代。
            sibling.unlink()
            time.sleep(.005)
        connection.close()
        pytest.fail('测试未能推进目录 ctime')

    monkeypatch.setattr(run_list_index, 'lowest_free_descriptor', lambda: None)
    monkeypatch.setattr(sqlite_pool, 'open_budgeted_sqlite', churn)
    error_type = PermissionError if replace_leaf else BlockingIOError
    error_code = ('DATASOURCE_SQLITE_PATH_REPLACED' if replace_leaf
                  else 'WORKFLOW_PROJECTION_SQLITE_OPEN_WITNESS_CHANGED')
    with pytest.raises(error_type, match=error_code):
        with run_list_index.index_connection(tmp_path, 'publication.sqlite3'):
            pytest.fail('未举证的连接进入了 SQL 调用方')
    assert len(connections) == (1 if replace_leaf else 3)
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match='closed database'):
            connection.execute('SELECT 1')


def test_same_goal_read_counts_idle_after_frozen_report_and_restart(tmp_path):
    store, thread, goal = _goal_store(tmp_path)
    signal = SimpleNamespace(metadata={WAKE_SNAPSHOT_KEY: goal_progress_snapshot(goal, 'active')})
    agent = SimpleNamespace()

    for index, cursor in enumerate(('page-a', 'page-b', 'page-b', 'page-b', 'page-b')):
        result = SimpleNamespace(archive_tool_calls=[{'tool': 'read_file', 'ok': True, 'handler_executed': True,
            'parameters': {'cursor': cursor}, 'output_hash': 'a' * 64, 'call_id': str(index)}])
        projected = collect_background_execution_result(agent, result, {}, observe_goal_tools=True)
        report = SimpleNamespace(**_frozen_goal_slice_report_fields({
            'tool_call_count': 1, 'tool_success_count': 1, 'material_progress_count': 0,
            'goal_tool_progress': projected.goal_tool_progress,
        }))
        current = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
        evidence = slice_progress_evidence(signal, report, current, 'active')
        updated, tripped = store.goals.record_continuation_fuse({
            'thread_id': thread.thread_id, 'goal_id': goal.goal_id, 'task_id': goal.task_id,
            'wake_signal_id': f'b3-wake-{index}', 'idle_limit': 3, 'progressed': evidence['progressed'],
            'disposition': {'action': 'continue', 'basis': 'test', 'goal_revision': current.revision,
                            'progress_evidence': evidence},
        })
        assert updated.metadata[FUSE_METADATA_KEY]['idle_slices'] == max(0, index - 1)
        assert tripped is (index == 4)
    assert updated.status == 'paused'


@pytest.mark.skipif(os.name != 'posix', reason='POSIX group and exact instance proof')
def test_script_lease_late_probe_waits_for_original_group_and_known_descendants(monkeypatch):
    from agent_py_agent.agent.tooling import process_registry as registry_module

    process = SimpleNamespace(pid=70, returncode=None, poll=lambda: None)
    lease = SimpleNamespace(exit_confirmed=True, exit_probe=None)
    disappearance = {'group': False, 'descendant': False}
    monkeypatch.setattr(registry_module.process_registry, 'retain_child_reap', lambda child: None)
    monkeypatch.setattr(script_runner, '_script_group_gone', lambda pid: disappearance['group'])
    monkeypatch.setattr(registry_module, '_process_instance_terminated',
                        lambda pid, birth: (pid, birth) == (71, 'original') and disappearance['descendant'])
    cleanup = {'termination': {'tree_observation_complete': True, 'unresolved_pids': [71],
                               'unresolved_instances': [{'pid': 71, 'birth_token': 'original'}]}}
    script_runner._record_script_lease_exit(lease, process, cleanup)
    assert not lease.exit_confirmed and not lease.exit_probe()
    process.returncode = -9
    disappearance['group'] = True
    assert not lease.exit_probe()
    disappearance['descendant'] = True
    assert lease.exit_probe()


def test_windows_natural_exit_keeps_result_and_leader_slot_without_tree_claim(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent.tooling import process_registry as registry_module

    class WindowsOS:
        name = 'nt'

        def __getattr__(self, name):
            return getattr(os, name)

    lease = SimpleNamespace(state='active', exit_confirmed=False, exit_probe=None)
    process = SimpleNamespace(pid=80, returncode=0, poll=lambda: 0)

    @contextmanager
    def slot(**options):
        yield lease

    @contextmanager
    def prepare(self, script_id, inputs, timeout, sources, network, *, capture):
        yield {'io_contract': {}}, {}, (['fixture-script'], tmp_path, {}, '{}', 1)

    def spawn(*args, stdout, start_new_session, **kwargs):
        assert not start_new_session
        stdout.write(b'{"value": 7}')
        stdout.flush()
        return process

    def expect_no_signal(*args, **kwargs):
        pytest.fail('naturally ended Windows child was sent through tree terminator')

    monkeypatch.setattr(script_runner, 'os', WindowsOS())
    monkeypatch.setattr(registry_module, 'capture_owned_process_birth', lambda pid: 'original')
    monkeypatch.setattr(script_runner.subprocess, 'Popen', spawn)
    monkeypatch.setattr(script_runner.ScriptRunner, '_prepare', prepare)
    monkeypatch.setattr(script_runner, '_cleanup_process', expect_no_signal)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: SimpleNamespace(slot=slot))
    result = script_runner.ScriptRunner(tmp_path).run_script('fixture-script', record_summary=False)
    assert result.ok and result.output_data == {'value': 7}
    assert lease.exit_confirmed and lease.exit_probe is None
    assert result.to_dict()['process_cleanup_observation'] == {
        'leader_exited': True, 'tree_reaped': False, 'tree_coverage': 'unverified',
        'code': 'SCRIPT_WINDOWS_PROCESS_TREE_UNOBSERVED',
    }
