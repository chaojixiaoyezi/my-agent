"""正常停写副本：只建合成定义/预约和读回执，不认领或执行轮次。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository

OLD = '155d6e71a514093a82a6c9c988487b53176a606f'
SCHEDULE = {'kind': 'every', 'every_seconds': 60, 'anchor_at': 1000.0, 'timezone': 'UTC'}


def records(tmp_path, *, timed):
    home = tmp_path / 'owners' / 'local' / 'main'
    home.mkdir(parents=True)
    RuntimeRepository(home / 'runtime.db')
    scheduler = SchedulerRepository(home / 'data' / 'scheduler',
                                    owner_provider='local', owner_kind='main', owner_id='local/main', default_timezone='UTC')

    def create(name, *, policy=None, rules=None):
        return scheduler.create_job(SchedulerJobCreateRequest(
            name=name, prompt='合成读数', schedule=SCHEDULE, thread_id='fixture-thread', now=900,
            source_request_id=name, policy=policy, rules=rules))[0]

    ordinary = create('无时限')
    if timed:
        create('作业时限', policy={'run_timeout_seconds': 22})
        create('双规则', rules=[
            {'id': 'first', 'name': '有时限规则', 'use_llm': True, 'prompt': '读取样例',
             'schedule': SCHEDULE, 'policy': {'run_timeout_seconds': 43}},
            {'id': 'second', 'name': '无时限规则', 'use_llm': True, 'prompt': '读取样例', 'schedule': SCHEDULE},
        ])
        scheduler.reserve_due_runs(now=1000.0)
    return home, scheduler, ordinary['job_id']


def offline(home, *, apply=False):
    command = [sys.executable, '-B', '-m', 'agent_py_agent.cli.prepare_runtime_db_rollback',
               '--owner-home', str(home), '--skip-gateway']
    if apply:
        command.append('--apply')
    proc = subprocess.run(command, text=True, capture_output=True)
    assert proc.stdout.strip(), proc.stderr
    return proc.returncode, json.loads(proc.stdout)


@pytest.mark.parametrize('apply', [False, True], ids=['preview', 'apply'])
def test_nonzero_limits_are_listed_without_changing_definitions_or_reserved_runs(tmp_path, apply):
    home, scheduler, plain_id = records(tmp_path, timed=True)
    before = scheduler.store_path.read_bytes()
    state = json.loads(before)
    db = home / 'runtime.db'
    def runtime_rows():
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
            return list(connection.iterdump())

    db_before = runtime_rows()
    code, receipt = offline(home, apply=apply)
    assert (code, receipt['state'], receipt['error_code'], receipt['effect_outcome']) == (
        2, 'refused', 'SCHEDULER_RUN_LIMIT_UNSUPPORTED', 'not_started')
    limits = receipt['scheduler_run_limits']
    assert limits['job_count'] == 2 and limits['definition_count'] == 2
    assert {(j['name'], j['job_id']) for j in limits['jobs']} == {
        (j['name'], j['job_id']) for j in state['jobs'].values() if j['job_id'] != plain_id}
    assert {j['name']: j['rule_ids'] for j in limits['jobs']} == {'作业时限': [], '双规则': ['first']}
    frozen = {r['run_id'] for r in state['runs'].values() if r.get('run_timeout_seconds')}
    assert limits['frozen_run_count'] == len(frozen) == 2
    assert {r['run_id'] for r in limits['runs']} == frozen
    assert '1208' in receipt['next_action'] and '保留' in receipt['next_action']
    assert scheduler.store_path.read_bytes() == before and runtime_rows() == db_before
    jobs, errors = scheduler.list_jobs()
    assert not errors
    assert {(j['job_id'], j['status'], j['next_run_at']) for j in jobs} == {
        (j['job_id'], j['status'], j['next_run_at']) for j in state['jobs'].values()}


@pytest.mark.parametrize('apply', [False, True], ids=['preview', 'apply'])
def test_plain_job_keeps_existing_behavior_and_can_still_be_read(tmp_path, apply):
    home, scheduler, job_id = records(tmp_path, timed=False)
    before = scheduler.store_path.read_bytes()
    code, receipt = offline(home, apply=apply)
    assert code == 0 and receipt['state'] in {'ready', 'preview'}
    assert 'scheduler_run_limits' not in receipt and scheduler.store_path.read_bytes() == before
    assert scheduler.get_job(job_id)['name'] == '无时限'


def test_pinned_1208_rejects_original_limited_definitions_and_reads_plain_job(tmp_path):
    value = os.environ.get('MY_AGENT_ROLLBACK_SRC')
    if not value or not Path(value).is_dir():
        pytest.skip('set MY_AGENT_ROLLBACK_SRC to the clean 1208 checkout')
    old = Path(value).resolve(strict=True)
    assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=old, text=True).strip() == OLD
    assert not subprocess.check_output(['git', '--no-optional-locks', 'status', '--porcelain', '--', 'agent_py_agent'], cwd=old)
    _, scheduler, plain_id = records(tmp_path, timed=True)
    before = scheduler.store_path.read_bytes()
    script = """import json, sys
from pathlib import Path
from agent_py_agent.agent.scheduler import repository
assert Path(repository.__file__).resolve().is_relative_to(Path.cwd())
s = json.load(sys.stdin)
rows = {}
for raw in s['jobs'].values():
    j, error = repository.parse_scheduler_job(raw, s['owner'])
    rows[raw['name']] = [error, None if j is None else [j['job_id'], j['status'], j['next_run_at']]]
print(json.dumps(rows))
"""
    result = subprocess.run([sys.executable, '-B', '-c', script], cwd=old, input=before.decode(),
                            env={**os.environ, 'PYTHONPATH': str(old)}, capture_output=True, text=True, check=True)
    rows = json.loads(result.stdout)
    assert rows['作业时限'] == rows['双规则'] == ['SCHEDULER_JOB_INVALID', None]
    plain = scheduler.get_job(plain_id)
    assert rows['无时限'] == ['', [plain_id, plain['status'], plain['next_run_at']]]
    assert scheduler.store_path.read_bytes() == before
