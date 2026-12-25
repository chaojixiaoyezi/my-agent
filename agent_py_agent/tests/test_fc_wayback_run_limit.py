"""退回 1208：带“每轮最长时间”的监控先列出来，要求了才去掉时限；不认领、不执行任何轮次。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository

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


def offline(home, *options):
    command = [sys.executable, '-B', '-m', 'agent_py_agent.cli.prepare_runtime_db_rollback',
               '--owner-home', str(home), '--skip-gateway', *options]
    proc = subprocess.run(command, text=True, capture_output=True)
    assert proc.stdout.strip(), proc.stderr
    return proc.returncode, json.loads(proc.stdout)


def read_by_1208(store: bytes) -> dict:
    """1208 自己的解析器怎么看这份账本：名字对应（错误，编号、状态、下次时间）。"""
    old = os.environ.get('MY_AGENT_RELEASE_1208_EXPORT', '').strip()
    if not old:
        pytest.fail('需要环境变量 MY_AGENT_RELEASE_1208_EXPORT 指向 1208 的源码目录')
    script = """import json, sys
from pathlib import Path
from agent_py_agent.agent.scheduler import repository
assert Path(repository.__file__).resolve().is_relative_to(Path.cwd().resolve())
store = json.load(sys.stdin)
rows = {}
for raw in store['jobs'].values():
    job, error = repository.parse_scheduler_job(raw, store['owner'])
    rows[raw['name']] = [error, None if job is None else [job['job_id'], job['status'], job['next_run_at']]]
print(json.dumps(rows))
"""
    proc = subprocess.run([sys.executable, '-B', '-c', script], cwd=old, input=store.decode(),
                          env={**os.environ, 'PYTHONPATH': str(old)}, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


@pytest.mark.parametrize('options', [(), ('--apply',)], ids=['preview', 'apply'])
def test_monitors_with_a_run_limit_are_listed_and_nothing_is_changed(tmp_path, options):
    home, scheduler, _plain = records(tmp_path, timed=True)
    before = scheduler.store_path.read_bytes()
    code, receipt = offline(home, *options)
    assert (code, receipt['state'], receipt['error_code'], receipt['effect_outcome']) == (
        2, 'refused', 'SCHEDULER_RUN_LIMIT_UNSUPPORTED', 'not_started')
    assert '--drop-run-limits' in receipt['next_action']
    assert {row['name']: row['settings'] for row in receipt['monitors_losing_settings']} == {
        '作业时限': [{'rule_id': '', 'run_timeout_seconds': 22}], '双规则': [{'rule_id': 'first', 'run_timeout_seconds': 43}]}
    assert scheduler.store_path.read_bytes() == before


# 去掉时限以后，1208 认得每一条监控，编号、状态、下次时间都没变；不去掉时它把这两条整条停用。
def test_dropping_the_limits_lets_1208_run_every_monitor(tmp_path):
    home, scheduler, _plain = records(tmp_path, timed=True)
    before = scheduler.store_path.read_bytes()
    refused = read_by_1208(before)
    assert refused['作业时限'] == refused['双规则'] == ['SCHEDULER_JOB_INVALID', None] and refused['无时限'][0] == ''
    code, preview = offline(home, '--drop-run-limits')
    assert (code, preview['state'], len(preview['monitors_losing_settings'])) == (0, 'preview', 2)
    assert scheduler.store_path.read_bytes() == before
    code, receipt = offline(home, '--drop-run-limits', '--apply')
    assert (code, receipt['state'], receipt['effect_outcome']) == (0, 'ready', 'committed')
    assert receipt['monitors_losing_settings'] == preview['monitors_losing_settings']
    old, new = json.loads(before), json.loads(scheduler.store_path.read_bytes())
    assert read_by_1208(scheduler.store_path.read_bytes()) == {
        job['name']: ['', [job['job_id'], job['status'], job['next_run_at']]] for job in old['jobs'].values()}
    for job in old['jobs'].values():
        for holder in (job, *(job.get('rules') or ())):
            (holder.get('policy') or {}).pop('run_timeout_seconds', None)
    assert new == old
    code, again = offline(home, '--apply')
    assert (code, again['state']) == (0, 'ready') and 'monitors_losing_settings' not in again


@pytest.mark.parametrize('options', [(), ('--apply',)], ids=['preview', 'apply'])
def test_plain_job_keeps_existing_behavior_and_can_still_be_read(tmp_path, options):
    home, scheduler, job_id = records(tmp_path, timed=False)
    before = scheduler.store_path.read_bytes()
    code, receipt = offline(home, *options)
    assert code == 0 and receipt['state'] in {'ready', 'preview'}
    assert 'monitors_losing_settings' not in receipt and scheduler.store_path.read_bytes() == before
    assert scheduler.get_job(job_id)['name'] == '无时限'


# 一份两个版本都读不了的监控账本，不能拦住这个人的对话、文件退回去；回执里要说。
def test_a_broken_monitor_store_does_not_block_the_way_back(tmp_path):
    home, scheduler, _plain = records(tmp_path, timed=False)
    scheduler.store_path.write_bytes(b'{"jobs": ')
    code, receipt = offline(home, '--apply')
    assert (code, receipt['state'], receipt['scheduler_store_unreadable']) == (0, 'ready', 'JSONDecodeError')
    assert scheduler.store_path.read_bytes() == b'{"jobs": '
