"""验证工作流提交代次与状态页 的真实运行时合同。"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.workflows.models import StepExecutionRecord, WorkflowRunRecord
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
