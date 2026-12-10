"""无人取消的轮次停滞、观察窗口和来源会话的静默恢复。"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime
from threading import Event
from zoneinfo import ZoneInfo

import pytest

from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import (
    _child,
    _dead_pid,
    _legacy_cancelled,
)
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _case,
    _job_runs,
    _notices,
    _waiting_due_round,
)


def _tick(agent, now, *, steps=1):
    for _ in range(steps):
        service = agent.scheduler_service
        service.prepare_tick_slice(now=now, deadline=time.monotonic() + .075, limit=16, notify=lambda: None)
        future = getattr(getattr(service, 'round_supervision', None), 'future', None)
        if future is not None:
            future.result(timeout=10)


def _round(tmp_path, owner, *, readonly=False):
    agent, repo, job = _case(tmp_path, owner)
    run = _waiting_due_round(agent, repo, job)
    if readonly:
        # 此后启动的子执行使用宿主固化的只读策略。旧代执行权缺失时不能从空操作表推断只读。
        with repo._mutation_scope() as (store, admission):
            store['runs'][run['run_id']]['effect_policy'] = 'read_only'
            repo._write_store_unlocked(store, admission)
    return agent, repo, job, repo.get_active_run(run['run_id'])


def _advance(agent, start, *, ticks=2):
    for step in range(9):
        _tick(agent, start + step * 305, steps=ticks)


def _unconfirmed_child_with_operation_ledger(agent, run):
    import sqlite3
    from contextlib import closing

    child = _child(agent, run)
    db = agent.subagents.runtime_db
    row = db.agent_run_for_run_id(child.id)
    # 复用旧宿主退出未确认形状，同时保留本代原始 AgentRun 和工具操作权威。
    _legacy_cancelled(agent, child, pid=_dead_pid(), fresh_session_id=False)
    with closing(sqlite3.connect(db.db_path)) as conn, conn:
        conn.execute(f'INSERT INTO agent_runs ({",".join(row.keys())}) VALUES ({",".join("?" for _ in row)})',
                     tuple(row))
    return child


def _terminal(repo, run):
    rows = [row for row in repo.history(job_id=run['job_id'])[0] if row['run_id'] == run['run_id']]
    assert len(rows) == 1, (repo.get_active_run(run['run_id']) or {}).get('status')
    return rows[0]


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('readonly', [True, False])
def test_unconfirmed_exit_releases_due_lane_once_without_notice(tmp_path, owner, readonly):
    agent, repo, job, run = _round(tmp_path, owner)
    if readonly:
        _unconfirmed_child_with_operation_ledger(agent, run)
    else:
        _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    assert not run.get('cancel_requested_at')
    frozen = repo.get_job(job['job_id'])['next_run_at']
    now = max(frozen, run['waiting_since']) + 3600
    _advance(agent, now)
    terminal = _terminal(repo, run)
    assert terminal['cancel_initiated_by'] == 'system'
    expected = ('failed', 'SCHEDULER_OUTPUT_STALLED') if readonly else ('unknown', 'SCHEDULER_RUN_OUTCOME_UNKNOWN')
    assert (terminal['status'], terminal['error_code']) == expected
    current = _job_runs(repo, job['job_id'])
    assert sum(row.get('makeup_for') == run['run_id'] for row in current) == int(readonly)
    if not readonly:
        assert any(row['trigger'] == 'due' for row in current)
    assert repo.get_job(job['job_id'])['next_run_at'] > frozen
    assert len(agent.delivery_service.sent) == int(not readonly)
    if not readonly:
        assert '补跑一次' in agent.delivery_service.sent[0] and '不用' in agent.delivery_service.sent[0]
    if owner == 'tui-local-main':
        assert len(_notices(agent, job)) == int(not readonly)


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('shape', ['capacity', 'paused', 'live_worker', 'session_worker', 'waiting_for_agent', 'paused_for_resume'])
def test_waits_and_live_child_are_observed_without_cancellation(tmp_path, owner, shape):
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, repo, job, run = _round(tmp_path, owner, readonly=True)
    worker = None
    try:
        if shape in ('capacity', 'paused', 'live_worker', 'session_worker'):
            child = _child(agent, run)
            if shape in ('live_worker', 'session_worker'):
                worker = subprocess.Popen(['sleep', '3600'])
                _legacy_cancelled(agent, child, pid=worker.pid, birth=capture_process_birth_token(worker.pid),
                                  heartbeat_at=time.time() - 14400, fresh_session_id=shape == 'session_worker')
                def running(task):
                    task.status, task.ended_at = 'RUNNING', 0.
                agent.subagents.mutate(child.id, running)
            elif shape == 'paused':
                def pause(task):
                    task.status = 'PAUSED'
                    task.attributes['task_control'] = {'state': 'paused'}
                agent.subagents.mutate(child.id, pause)
            else:
                agent.subagents.mutate(child.id, lambda task: setattr(task, 'status', 'PENDING'))
        else:
            wf_id = round_workflow_run_id(run['run_id'], run.get('claim_epoch'))
            folder = WorkflowRunStore(agent.home_paths.owner_home_dir).run_dir(wf_id)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'run.json').write_text(json.dumps({'workflow_run_id': wf_id, 'status': shape,
                'concurrency_claim': {'phase': 'executing', 'callback_identity': {'pid': _dead_pid()}}}))
        _advance(agent, run['waiting_since'] + 4000)
        retained = repo.get_active_run(run['run_id'])
        assert retained['status'] == 'waiting' and not retained.get('cancel_requested_at')
        assert retained.get('watchdog', {}).get('state') == ('progressing' if worker else 'waiting')
        assert not _notices(agent, job)
    finally:
        if worker:
            worker.terminate()
            worker.wait(timeout=5)


@pytest.mark.parametrize('owner', OWNERS)
def test_restart_resumes_persisted_observation_and_makeup_cannot_recurse(tmp_path, owner):
    from agent_py_agent.agent.core import SimpleAgent
    agent, repo, job, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    clock = run['waiting_since'] + 4000
    _tick(agent, clock, steps=3)
    watch = repo.get_active_run(run['run_id']).get('watchdog', {})
    assert watch.get('check_at') == clock + 300 and 'cursor' in watch
    reopened = SimpleAgent(agent.config, agent.root)
    reopened.delivery_service = agent.delivery_service
    _tick(reopened, clock + 299, steps=2)
    assert reopened.scheduler_repository.get_active_run(run['run_id'])['watchdog'] == watch
    _tick(reopened, clock + 301, steps=4)
    assert _terminal(repo, run)['status'] == 'failed'
    _tick(reopened, clock + 450, steps=4)
    (makeup,) = [row for row in _job_runs(repo, job['job_id']) if row.get('makeup_for') == run['run_id']]
    service = reopened.scheduler_service
    ready = makeup['dispatch_after'] + 1
    service.enqueue_ready_runs(now=ready)
    wake = next(w for w in reopened.conversation_store.wakes.pending() if w.root_task_id == makeup['run_id'])
    claim = service.claim_wake(wake, now=ready).claim
    assert claim
    repo.mark_run_running(makeup['run_id'], claim.claim_id, now=ready)
    parked = service.park_waiting(claim, now=ready)
    _legacy_cancelled(reopened, _child(reopened, parked), pid=_dead_pid(), fresh_session_id=False)
    _advance(reopened, ready + 4000)
    assert _terminal(repo, parked)['status'] == 'failed'
    assert not any(row.get('makeup_for') == parked['run_id'] for row in _job_runs(repo, job['job_id']))


@pytest.mark.parametrize('owner', OWNERS)
def test_live_claim_acquired_during_probe_survives_stop_cas(tmp_path, owner, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.scheduler.active_run_closeout import _task_claim_scope
    agent, repo, job, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    service, store = agent.scheduler_service, agent.conversation_store
    clock = run['waiting_since'] + 4000
    started, resume = Event(), Event()
    supervisor = getattr(service, 'round_supervision', None)
    if supervisor is not None:
        from agent_py_agent.agent.conversation import task_resources
        supervisor._check(repo.get_active_run(run['run_id']), clock)
        assert repo.get_active_run(run['run_id'])['watchdog']['check_at'] == clock + 300
        observe = task_resources.observe_round
        def pause_before_cas(host, row, scope):
            facts = observe(host, row, scope)
            if not started.is_set():
                started.set()
                assert resume.wait(3)
            return facts
        monkeypatch.setattr(task_resources, 'observe_round', pause_before_cas)
    scope = _task_claim_scope(service, run['thread_id'], run['run_id'])
    with ThreadPoolExecutor(max_workers=1) as worker:
        if supervisor is None:
            work = worker.submit(_tick, agent, clock + 305)
        else:
            work = worker.submit(supervisor._check, repo.get_active_run(run['run_id']), clock + 305)
        try:
            assert started.wait(3)
            claim = store.claims.acquire({'thread_id': run['thread_id'], 'claim_scope_id': scope,
                                          'task_id': run['run_id'], 'reason': 'subagent_finished', 'lease_seconds': 600})
            assert claim
        finally:
            resume.set()
        work.result()
    retained = repo.get_active_run(run['run_id'])
    assert store.claims.load_report(run['thread_id'], claim_scope_id=scope)[0]['claim_id'] == claim['claim_id']
    assert store.tasks.load(run['run_id']).status == 'active' and not retained.get('cancel_requested_at')
    assert retained['watchdog']['state'] == 'changed' and started.is_set()


@pytest.mark.parametrize('owner', OWNERS)
def test_owner_decisions_at_three_am_are_immediate_aggregated_and_idempotent(tmp_path, owner):
    from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    agent, repo, job = _case(tmp_path, owner)
    other, _ = repo.create_job(SchedulerJobCreateRequest(name='另一监控', prompt='检查', thread_id=job['thread_id'],
        creator=job.get('creator'), schedule=job['schedule']))
    night = datetime.now().replace(hour=3, minute=0, second=0, microsecond=0).timestamp()
    recipients = []
    deliver = agent.delivery_service.deliver
    def record(context, envelope):
        recipients.append((context.channel, context.target, context.idempotency_key))
        return deliver(context, envelope)
    agent.delivery_service.deliver = record
    for n, target in enumerate([job, job, job, other, other]):
        uncertain = target == other
        row = {'status': 'unknown' if uncertain else 'failed', 'trigger': 'due',
               'error_code': 'SCHEDULER_RUN_OUTCOME_UNKNOWN' if uncertain else 'SCHEDULER_OUTPUT_STALLED',
               'run_id': f'srun_stall{n}', 'cancel_initiated_by': 'system', 'cancel_reason': 'SCHEDULER_OUTPUT_STALLED'}
        repo.update_job_attention(target['job_id'], lambda current: apply_attention(current, row, now=night), now=night)
    _tick(agent, night, steps=6)
    assert len(agent.delivery_service.sent) == 1
    text = agent.delivery_service.sent[0]
    assert all(word in text for word in (job['name'], other['name'], 'srun_stall3', 'srun_stall4', '停掉重跑',
               '交给我排查', '暂停这个监控', '已停止', '消息可能已经发出', '避免重复', '没有自动重跑', '补跑一次', '不用'))
    assert not any(word in text for word in ('/schedule', 'CLI'))
    if owner == 'feishu-user':
        assert recipients[0][:2] == ('feishu', 'ou_st_user')
    else:
        assert _notices(agent, job) == [text]
    assert len(repo.get_job(other['job_id'])['attention']['uncertain']) == 2
    _tick(agent, night + 1, steps=4)
    assert len(agent.delivery_service.sent) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_started_external_operation_overrides_readonly_legacy_and_runs_next_slot(tmp_path, owner):
    from agent_py_agent.agent.local_storage.tool_operations import (
        ToolOperationClaimRequest,
        new_tool_operation_holder,
    )
    agent, repo, job, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    receipt = agent.local_store.claim_tool_operation(ToolOperationClaimRequest(
        owner_id=agent.home_paths.owner_id, run_id=run['run_id'], task_id=run['run_id'], operation_id='write-1',
        tool='write_file', args_hash='synthetic-hash', idempotency_key='watchdog-test-write', idempotency_scope='operation',
        idempotency_namespace='watchdog-test', holder=new_tool_operation_holder(), lease_expires_at=time.time() + 60))
    assert receipt.action == 'execute'
    _advance(agent, run['waiting_since'] + 4000)
    terminal = _terminal(repo, run)
    assert terminal['status'] == 'unknown' and terminal['reexecutable'] is False
    assert not any(row.get('makeup_for') for row in _job_runs(repo, job['job_id']))
    assert any(row['trigger'] == 'due' for row in _job_runs(repo, job['job_id']))
    assert len(agent.delivery_service.sent) == 1 and '补跑一次' in agent.delivery_service.sent[0]


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('source', ['wake', 'runtime'])
def test_partial_durable_source_cannot_cancel_or_enter_failure_retry(tmp_path, owner, source):
    import sqlite3
    from contextlib import closing

    agent, repo, job, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    clock = run['waiting_since'] + 4000
    _tick(agent, clock, steps=3)
    path = (agent.conversation_store.storage.wake_task_index_path if source == 'wake' else agent.subagents.runtime_db.db_path)
    table = 'locators' if source == 'wake' else 'tool_operations'
    if source == 'wake':
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE metadata SET value='unknown' WHERE key='coverage'")
    else:
        # 破坏读者依赖的规范表，下一拍恢复同一事实；没有模型或外部工具执行。
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('ALTER TABLE task_runs RENAME TO temporarily_unreadable')
    try:
        _tick(agent, clock + 301, steps=3)
        active = repo.get_active_run(run['run_id'])
        assert active and not active.get('cancel_requested_at')
        assert active.get('watchdog', {}).get('state') == 'unknown', table
        assert not any(item['trigger'] == 'failure_retry' for item in _job_runs(repo, job['job_id']))
        assert not agent.delivery_service.sent
    finally:
        with closing(sqlite3.connect(path)) as conn, conn:
            if source == 'wake':
                conn.execute("UPDATE metadata SET value='complete' WHERE key='coverage'")
            else:
                conn.execute('ALTER TABLE temporarily_unreadable RENAME TO task_runs')
    _advance(agent, clock + 605)
    assert _terminal(repo, run)['status'] == 'failed'


@pytest.mark.parametrize('owner', OWNERS)
def test_deletion_between_stall_intent_and_stop_leaves_history_and_no_makeup(tmp_path, owner):
    agent, repo, job, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    service = agent.scheduler_service
    stop = service.cancellation_handler
    def delete_then_stop(row):
        current = repo.get_job(job['job_id'], include_deleted=True)
        if current['status'] != 'deleted':
            repo.delete_job(job['job_id'], expected_version=current['version'])
        return stop(row)
    service.cancellation_handler = delete_then_stop
    _advance(agent, run['waiting_since'] + 4000)
    assert _terminal(repo, run)['cancel_initiated_by'] == 'system'
    current = repo.get_job(job['job_id'], include_deleted=True)
    assert current['status'] == 'deleted' and not (current.get('attention') or {}).get('notices')
    assert not any(row.get('makeup_for') == run['run_id'] for row in _job_runs(repo, job['job_id']))
    assert not agent.delivery_service.sent


@pytest.mark.parametrize('owner', OWNERS)
def test_monitor_health_follows_each_policy_at_three_am(tmp_path, owner):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler.monitor_attention import apply_attention

    agent, repo, job = _case(tmp_path, owner)
    at = datetime.now().replace(hour=3, minute=0, second=0, microsecond=0).timestamp()
    for n, (status, code, word) in enumerate([
        ('failed', 'SYNTHETIC_FAILURE', 'SYNTHETIC_FAILURE'), ('done', '', '已恢复正常'),
        ('unknown', 'SCHEDULER_RUN_OUTCOME_UNKNOWN', '未确认')]):
        run = {'status': status, 'trigger': 'due', 'run_id': f'srun_night{n}', 'error_code': code}
        repo.update_job_attention(job['job_id'], lambda cur: apply_attention(cur, run, now=at), now=at)
        flush_attention(agent, job['job_id'], now=at)
        assert len(agent.delivery_service.sent) == n + 1
        assert word in agent.delivery_service.sent[-1]
    quiet_job = {**job, 'notice_policy': {'notify_on_failure': False, 'notify_on_uncertain': False,
                                          'notify_on_recovery': False}}
    for status, code in [('failed', 'SYNTHETIC_FAILURE'), ('unknown', 'SCHEDULER_RUN_OUTCOME_UNKNOWN'), ('done', '')]:
        quiet_job = apply_attention(quiet_job, {'status': status, 'trigger': 'due', 'run_id': 'srun_muted',
                                                'error_code': code}, now=at)
        assert not quiet_job['attention']['notices']


def _park_manual(agent, job, when, *, rule=''):
    repo, service = agent.scheduler_repository, agent.scheduler_service
    run = repo.reserve_manual_run(job['job_id'], rule_id=rule, now=when)
    ready = max(when, run['dispatch_after']) + 1
    service.enqueue_ready_runs(now=ready)
    wake = next(w for w in agent.conversation_store.wakes.pending(limit=0) if w.root_task_id == run['run_id'])
    claim = service.claim_wake(wake, now=ready).claim
    assert claim
    repo.mark_run_running(run['run_id'], claim.claim_id, now=ready)
    return service.park_waiting(claim, now=ready)


@pytest.mark.parametrize('owner', OWNERS)
def test_shared_dependency_suppresses_makeups_and_escalates_once_after_three_windows(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    agent, repo, anchor = _case(tmp_path, owner)
    repo.default_timezone = 'UTC'
    start = datetime.now(ZoneInfo('UTC')).replace(hour=9, minute=0, second=0).timestamp() + 86400
    jobs = [repo.create_job(SchedulerJobCreateRequest(name='合成巡检' + str(i), prompt='读取本轮结果',
            thread_id=anchor['thread_id'], creator=anchor.get('creator'), schedule={'kind': 'every', 'every_seconds': 3600,
            'anchor_at': start + 10 * 86400, 'timezone': 'UTC'}, now=start - 60))[0] for i in range(3)]
    deferred = {}
    supervisor = getattr(agent.scheduler_service, 'round_supervision', None)
    if supervisor is not None:
        observe = supervisor.observe
        def busy_then_observe(row):
            key = row['run_id']
            if row['job_id'] == jobs[-1]['job_id'] and 'cursor' in row.get('watchdog', {}) and deferred.get(key, 0) < 2:
                deferred[key] = deferred.get(key, 0) + 1
                raise BlockingIOError('observation temporarily busy')
            return observe(row)
        monkeypatch.setattr(supervisor, 'observe', busy_then_observe)
    for window in range(3):
        at = start + window * 86400
        runs = [_park_manual(agent, job, at) for job in jobs]
        for run in runs:
            # 一个有界窗口内，三个实际领取的轮次均停止推进；没有子执行或外部操作。
            assert not run.get('cancel_requested_at')
        _advance(agent, at + 4000, ticks=6)
        for job, run in zip(jobs, runs, strict=True):
            assert _terminal(repo, run)['error_code'] == 'SCHEDULER_OUTPUT_STALLED'
            assert not any(r.get('makeup_for') for r in _job_runs(repo, job['job_id']))
        assert len(agent.delivery_service.sent) == int(window == 2)
    assert all(job['name'] in agent.delivery_service.sent[0] for job in jobs)
    _tick(agent, at + 8000, steps=4)
    assert len(agent.delivery_service.sent) == 1
    assert sorted(deferred.values()) == [2, 2, 2]


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('tool', ['read_file', 'scripts', 'workflows'])
def test_direct_rule_without_dispatched_tool_uses_one_makeup(tmp_path, owner, tool):
    from agent_py_agent.agent.conversation.control_commands import _monitor_attention_text
    from agent_py_agent.agent.scheduler.monitor_attention import monitor_attention_facts
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.scheduler.tool import _job_projection
    agent, repo, anchor = _case(tmp_path, owner)
    when = time.time() + 30
    arguments = {'read_file': {'path': 'sample.txt'}, 'scripts': {'action': 'run', 'script_id': 'sample'},
                 'workflows': {'action': 'run', 'workflow_id': 'sample'}}[tool]
    rule = {'id': 'probe', 'name': '零模型读取', 'use_llm': False, 'prompt': '',
            'tool': {'name': tool, 'arguments': arguments},
            'schedule': {'kind': 'every', 'every_seconds': 3600, 'anchor_at': when + 86400, 'timezone': 'UTC'}}
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='零模型轮次', prompt='', thread_id=anchor['thread_id'],
                             schedule={}, rules=[rule], creator=anchor.get('creator'), now=when))
    run = _park_manual(agent, job, when, rule='probe')
    assert run['use_llm'] is False and run['tool']['name'] == tool
    _advance(agent, when + 4000)
    assert _terminal(repo, run)['status'] == 'failed'
    assert sum(r.get('makeup_for') == run['run_id'] for r in _job_runs(repo, job['job_id'])) == 1
    current = repo.get_job(job['job_id'])
    assert _job_projection(current, include_prompt=False)['self_heal']['count'] == 1
    assert '自动恢复 1 次' in _monitor_attention_text(monitor_attention_facts([current]))
    assert not agent.delivery_service.sent


@pytest.mark.parametrize('owner', OWNERS)
def test_runtime_events_extend_budget_but_continuous_output_reaches_hard_cap(tmp_path, owner):
    agent, repo, job, run = _round(tmp_path, owner)
    db = agent.subagents.runtime_db
    db.create_task(owner_id=agent.home_paths.owner_id, task_id=run['run_id'], thread_id=run['thread_id'])
    tree = db.create_task_run(task_id=run['run_id'])['task_run_id']
    actor = db.create_agent_run(task_run_id=tree, run_id=run['run_id'])['agent_run_id']
    attempt = db.create_attempt(actor)['attempt_id']
    clock = run['waiting_since'] + 4000
    _tick(agent, clock, steps=3)
    for n in range(2):
        db.append_event(event_type='tool.progress', task_run_id=tree, agent_run_id=actor, attempt_id=attempt,
                        payload={'sequence': n})
        _tick(agent, clock + (n + 1) * 301, steps=3)
        active = repo.get_active_run(run['run_id'])
        assert active and not active.get('cancel_requested_at')
        assert active.get('watchdog', {}).get('state') == 'progressing'
    db.append_event(event_type='tool.progress', task_run_id=tree, agent_run_id=actor, attempt_id=attempt,
                    payload={'sequence': 2})
    _advance(agent, run['started_at'] + 86401)
    assert _terminal(repo, run)['cancel_initiated_by'] == 'system'
    assert not agent.delivery_service.sent


@pytest.mark.parametrize('owner', OWNERS)
def test_next_round_budget_uses_its_successful_durable_rule_sample(tmp_path, owner):
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerJobCreateRequest,
        SchedulerRunFinish,
    )
    agent, repo, anchor = _case(tmp_path, owner)
    now = time.time()
    rules = [{'id': key, 'name': key, 'use_llm': True, 'prompt': '读取合成数据',
              'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': now + 30 * 86400, 'timezone': 'UTC'}}
             for key in ('first', 'other')]
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='耗时采样', prompt='', thread_id=anchor['thread_id'],
                             creator=anchor.get('creator'), schedule={}, rules=rules, now=now))
    durations = [660, 1150, 860, 900, 1140]
    for seconds in durations:
        run = _park_manual(agent, job, now, rule='first')
        repo.finish_waiting_run(run['run_id'], SchedulerRunFinish(status='done', now=run['started_at'] + seconds),
                                expected_waiting=run)
        now += seconds + 30
    active = _park_manual(agent, job, now, rule='first')
    other = _park_manual(agent, job, now + 2, rule='other')
    assert active.get('watchdog', {}).get('budget_seconds') == 2300
    assert other.get('watchdog', {}).get('budget_seconds') == 1200


@pytest.mark.parametrize('owner', OWNERS)
def test_provider_cooldown_is_observed_at_deadline_and_survives_reopen(tmp_path, owner):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentScheduler
    from agent_py_agent.agent.core import SimpleAgent

    agent, repo, job, run = _round(tmp_path, owner)
    host = BackgroundMainAgentScheduler({'runtime': SimpleNamespace(agent=agent), 'store': agent.conversation_store,
                                         'scheduler_service': agent.scheduler_service})
    clock = run['started_at'] + 4000
    _tick(agent, clock, steps=3)
    at = clock + 301
    cooldown = host._supply_backoff.record_failure(run['thread_id'], at)
    _tick(agent, at, steps=3)
    active = repo.get_active_run(run['run_id'])
    assert active and active.get('watchdog', {}).get('provider_until') == cooldown['next_attempt_at']
    reopened = SimpleAgent(agent.config, agent.root)
    _tick(reopened, cooldown['next_attempt_at'] - 1, steps=3)
    assert not repo.get_active_run(run['run_id']).get('cancel_requested_at')
    assert not agent.delivery_service.sent

@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('policy', ['skip', 'coalesce', 'backlog'])
def test_user_cancel_then_run_now_claims_fresh_round_while_old_exit_is_unknown(tmp_path, owner, policy):
    from agent_py_agent.agent.scheduler.tool import ScheduleTool

    agent, repo, job = _case(tmp_path, owner)
    agent.config.scheduler_interval_overlap_policy = policy
    repo.interval_overlap_policy_provider = lambda: agent.config.scheduler_interval_overlap_policy
    actor = agent._current_run_params
    old = _waiting_due_round(agent, repo, job)
    _legacy_cancelled(agent, _child(agent, old), pid=_dead_pid(), fresh_session_id=False)
    agent._current_run_params = actor
    tool = ScheduleTool(agent)
    cancel = tool.execute({'action': 'cancel', 'job_id': job['job_id'], 'expected_version': repo.get_job(job['job_id'])['version']})
    assert cancel.ok, cancel.output
    restart = tool.execute({'action': 'run_now', 'job_id': job['job_id']})
    assert restart.ok, restart.output
    new = json.loads(restart.output)['run']
    assert new['run_id'] != old['run_id'] and new['trigger'] == 'manual'
    terminal = _terminal(repo, old)
    assert terminal['status'] == 'unknown' and terminal['reexecutable'] is False
    service = agent.scheduler_service
    at = time.time() + 3
    service.enqueue_ready_runs(now=at)
    signals = agent.conversation_store.wakes.pending(limit=0)
    fresh = next(w for w in signals if w.root_task_id == new['run_id'])
    claim = service.claim_wake(fresh, now=at).claim
    assert claim and claim.run_id == new['run_id']
    repo.mark_run_running(claim.run_id, claim.claim_id, now=at)
    service.finish(claim, status='done', response='新轮已完成', now=at + 1)
    assert _terminal(repo, new)['status'] == 'done'
    assert repo.get_active_run(old['run_id']) is None
    assert not any(r.get('makeup_for') == old['run_id'] for r in _job_runs(repo, job['job_id']))

@pytest.mark.parametrize('owner', OWNERS)
def test_successful_automatic_makeup_executes_script_silently_and_records_both_rounds(tmp_path, owner):
    from agent_py_agent.agent.conversation.control_commands import _monitor_attention_text
    from agent_py_agent.agent.scheduler.monitor_attention import monitor_attention_facts
    from agent_py_agent.tests.test_scheduler_script_tool_monitor import _script_monitor

    provider, identity = ('local', 'main') if owner == 'tui-local-main' else ('feishu', 'ou_monitor_test')
    case = _script_monitor(tmp_path, tmp_path / 'home', provider, identity)
    agent, repo = case.agent, case.agent.scheduler_repository
    job = repo.get_job(case.job_id)
    actor = agent._current_run_params
    case.scripts.save_script(case.script, 'import json\nprint(json.dumps({"makeup_verified": 12345}))')
    run = _waiting_due_round(agent, repo, job)
    _advance(agent, run['waiting_since'] + 4000)
    terminal = _terminal(repo, run)
    assert terminal['error_code'] == 'SCHEDULER_OUTPUT_STALLED'
    makeup, = [r for r in _job_runs(repo, case.job_id) if r.get('makeup_for') == run['run_id']]
    # 按真实唤醒带回准确的补跑；并发到期的普通轮有自己的通知合同。
    ready = max(makeup['dispatch_after'] + 1, time.time())
    agent.scheduler_service.enqueue_ready_runs(now=ready)
    signal = next(w for w in agent.conversation_store.wakes.pending(limit=0) if w.root_task_id == makeup['run_id'])
    case.scheduler.tick_thread(signal.thread_id, now=ready)
    result = _terminal(repo, makeup)
    assert result['status'] == 'done' and '12345' in result['response']
    assert result['delivery_status'] == 'suppressed'
    assert not agent.delivery_service.attempts
    assert not any('12345' in row.content for row in agent.conversation_store.messages.recent(job['thread_id'], limit=0))
    agent._current_run_params = actor
    got = case.tool.execute({'action': 'get', 'job_id': case.job_id})
    assert got.ok
    healed = json.loads(got.output)['job']['self_heal']
    assert healed['count'] == 1 and healed['last_makeup']['run_id'] == makeup['run_id']
    assert healed['last_makeup']['for'] == run['run_id']
    assert '最近补跑成功于' in _monitor_attention_text(monitor_attention_facts([repo.get_job(case.job_id)]))


def test_cold_watchdog_query_runs_off_tick_and_yields_before_regular_store_work(tmp_path, monkeypatch):
    from threading import get_ident

    agent, repo, _ = _case(tmp_path, OWNERS[0])
    service = agent.scheduler_service
    thread = get_ident()
    began, release = Event(), Event()
    observed = []
    repo._round_check_hint = None  # 冷加载的 owner 没有本进程发表的代次提示。
    original = repo._claim_clock.round_check_page
    def query(*args, **kwargs):
        observed.append(get_ident())
        began.set()
        if get_ident() != thread:
            assert release.wait(3)
        return original(*args, **kwargs)
    monkeypatch.setattr(repo._claim_clock, 'round_check_page', query)
    calls = []
    try:
        service.prepare_tick_slice(now=time.time(), deadline=time.monotonic()+.075, limit=16, notify=lambda: calls.append('notify'))
        assert began.wait(2) and observed == [observed[0]] and observed[0] != thread
        assert not calls and service.round_supervision.future is not None
    finally:
        release.set()
        if service.round_supervision.future is not None:
            service.round_supervision.future.result(timeout=5)
    for _ in range(6):
        service.prepare_tick_slice(now=time.time(), deadline=time.monotonic()+.075, limit=16, notify=lambda: calls.append('notify'))
    assert calls


def test_prepared_wake_does_not_repeat_history_admission_and_missing_wake_is_repaired(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs

    agent, repo, job = _case(tmp_path, OWNERS[0])
    now = job['next_run_at'] + 1
    agent.scheduler_service.enqueue_ready_runs(now=now)
    run, = _job_runs(repo, job['job_id'])
    now = max(run['dispatch_after'], now) + 1
    agent.scheduler_service.enqueue_ready_runs(now=now)
    run = repo.get_active_run(run['run_id'])
    wake_id = run['wake_signal_id']
    admissions = []
    admit = repo.admit_run_dispatch
    def tracked(*args, **kwargs):
        admissions.append(args[0])
        return admit(*args, **kwargs)
    monkeypatch.setattr(repo, 'admit_run_dispatch', tracked)
    def dispatch():
        page = SchedulerTickPage(time.monotonic()+1, 16)
        return _dispatch_queued_runs(agent.scheduler_service, now=now, limit=16, page=page)
    assert dispatch() == [wake_id] and not admissions
    agent.conversation_store.wakes.mark_handled(wake_id)
    assert dispatch() and admissions == [run['run_id']]
    current = repo.get_active_run(run['run_id'])
    assert agent.conversation_store.wakes.pending_one(current['wake_signal_id']).root_task_id == run['run_id']


@pytest.mark.parametrize('owner', OWNERS)
def test_stop_then_restart_executes_pinned_workflow_with_skip_if_running(tmp_path, owner):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.assets.workflow_store import (
        WorkflowDefinition,
        WorkflowStepSpec,
        WorkflowStore,
    )
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
    from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery

    agent, repo, anchor = _case(tmp_path, owner)
    home = agent.home_paths.owner_home_dir
    scripts, workflows = ScriptStore(home, workspace_root=tmp_path), WorkflowStore(home, workspace_root=tmp_path)
    scripts.save_script(AssetDescriptor(id='round_probe', kind='script', name='计算'),
                        'import json\nprint(json.dumps({"calculated": sum(range(12))}))')
    workflow = WorkflowDefinition(AssetDescriptor(id='round_flow', kind='workflow', name='计算工作流'),
                steps=(WorkflowStepSpec(step_id='calc', name='计算', mode='deterministic_script', script_id='round_probe'),))
    workflows.save_workflow(workflow)
    at = time.time()
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='工作流重跑', prompt='', thread_id=anchor['thread_id'],
        creator=anchor['creator'], execution_target={'kind': 'workflow', 'asset_id': 'round_flow',
            'execution_definition_ref': execution_definition_ref('workflow', 'round_flow', workflows.get_workflow('round_flow')),
            'input_ref': {'inputs': {}}}, delivery={'mode': 'none'},
        schedule={'kind': 'every', 'every_seconds': 86400, 'anchor_at': at+86400, 'timezone': 'UTC'}, now=at))
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    actor = agent._current_run_params
    old = _park_manual(agent, job, at)
    _legacy_cancelled(agent, _child(agent, old), pid=_dead_pid(), fresh_session_id=False)
    agent._current_run_params = actor
    tool = ScheduleTool(agent)
    job_id = job['job_id']
    cancelled = tool.execute({'action': 'cancel', 'job_id': job_id, 'expected_version': repo.get_job(job_id)['version']})
    assert cancelled.ok, cancelled.output
    started = tool.execute({'action': 'run_now', 'job_id': job_id})
    assert started.ok, started.output
    new = json.loads(started.output)['run']
    assert _terminal(repo, old)['status'] == 'unknown' and new['run_id'] != old['run_id']
    channels = _RetryDelivery()
    channels.status = 'not_applicable' if owner == 'tui-local-main' else 'sent'
    agent.delivery_service = channels
    service, store = agent.scheduler_service, agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': service})
    ready = time.time()+3
    service.enqueue_ready_runs(now=ready)
    wake = next(w for w in store.wakes.pending(limit=0) if w.root_task_id == new['run_id'])
    scheduler.tick_thread(wake.thread_id, now=ready)
    done = _terminal(repo, new)
    assert done['status'] == 'done', (done['error_code'], done['error_message'])
    execution = WorkflowRunStore(home).load_run(round_workflow_run_id(new['run_id'], done['claim_epoch']))
    assert execution and execution.status == 'succeeded'
    assert not any(r.get('makeup_for') == old['run_id'] for r in _job_runs(repo, job_id))


@pytest.mark.parametrize('owner', OWNERS)
def test_effectful_stalls_in_same_observation_window_cross_pages_as_one_decision(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation import task_resources
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.scheduler.watchdog import CHECK_PAGE_COUNT

    agent, repo, anchor = _case(tmp_path, owner)
    at = time.time()
    actor = agent._current_run_params
    jobs, runs = [], []
    for n in range(CHECK_PAGE_COUNT + 2):
        job, _ = repo.create_job(SchedulerJobCreateRequest(name=f'待核实监控{n}', prompt='检查', thread_id=anchor['thread_id'],
            schedule={'kind': 'every', 'every_seconds': 86400, 'anchor_at': at + 3 * 86400, 'timezone': 'UTC'},
            creator=anchor['creator'], now=at))
        old = _park_manual(agent, job, at)
        _legacy_cancelled(agent, _child(agent, old), pid=_dead_pid(), fresh_session_id=False)
        jobs.append(job)
        runs.append(old)
    read_facts = task_resources.round_runtime_facts

    def evidence_after_stop(host, row, children):
        if row['run_id'] == runs[-1]['run_id'] and row.get('cancel_initiated_by') == 'system':
            raise OSError('post-stop projection unavailable')
        return read_facts(host, row, children)

    monkeypatch.setattr(task_resources, 'round_runtime_facts', evidence_after_stop)
    _advance(agent, max(old['watchdog']['check_at'] for old in runs) + 1, ticks=9)
    assert all(_terminal(repo, old)['status'] == 'unknown' for old in runs)
    assert not any(r.get('makeup_for') for job in jobs for r in _job_runs(repo, job['job_id']))
    decision, = agent.delivery_service.sent
    assert all(job['name'] in decision for job in jobs)
    assert all(old['run_id'] in decision for old in runs)
    assert '补跑一次' in decision and '不用' in decision and '停掉重跑' not in decision
    agent._current_run_params = actor
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    consent = ScheduleTool(agent).execute({'action': 'run_now', 'job_id': jobs[0]['job_id']})
    assert consent.ok, consent.output
    fresh = json.loads(consent.output)['run']
    repo_run = repo.get_active_run(fresh['run_id'])
    service = agent.scheduler_service
    service.enqueue_ready_runs(now=repo_run['dispatch_after']+1)
    signal = next(w for w in agent.conversation_store.wakes.pending(limit=0) if w.root_task_id == fresh['run_id'])
    claim = service.claim_wake(signal, now=repo_run['dispatch_after']+1).claim
    assert claim and claim.run_id != runs[0]['run_id'] and claim.run['trigger'] == 'manual'
    assert len(agent.delivery_service.sent) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_notice_stored_before_upgrade_is_eligible_on_first_three_am_dispatch(tmp_path, owner):
    from agent_py_agent.agent.conversation.runtime import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.core import SimpleAgent
    agent, repo, job = _case(tmp_path, owner)
    at = datetime.now().replace(hour=3, minute=0, second=0).timestamp()
    with repo._mutation_scope() as (store, admission):
        record = store['jobs'][job['job_id']]
        record['attention'] = {'notices': [{'event': 'first_failure', 'cause_key': 'synthetic',
            'text': '此前的运行失败', 'notice_id': 'held-before-upgrade', 'created_at': at - 60,
            'attempts': 0, 'status': 'pending', 'not_before': at + 18000}]}
        store['health_due'] = {job['job_id']: at + 18000}
        repo._write_store_unlocked(store, admission)
    reopened = SimpleAgent(agent.config, agent.root)
    reopened.delivery_service = agent.delivery_service
    _tick(reopened, at, steps=5)
    store = reopened.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=reopened, store=store, channels=reopened.delivery_service)
    worker = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store})
    signal, = [signal for signal in store.wakes.pending() if signal.metadata.get('scheduler_attention_delivery')]
    worker.tick_thread(signal.thread_id, now=at)
    assert reopened.delivery_service.sent == ['此前的运行失败']


def test_unchanged_history_skips_maintenance_but_new_append_and_replaced_index_are_rechecked(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
    agent, repo, job = _case(tmp_path, OWNERS[0])
    now = time.time()
    run = _park_manual(agent, job, now)
    repo.finish_waiting_run(run['run_id'], SchedulerRunFinish(status='done', now=now+30), expected_waiting=run)
    calls = []
    maintain = repo._history_index.maintain
    def counted(**kwargs):
        calls.append(True)
        return maintain(**kwargs)
    monkeypatch.setattr(repo._history_index, 'maintain', counted)
    for _ in range(3):
        assert repo._advance_history_index_slice(deadline=time.monotonic()+1)['complete']
    assert len(calls) == 1
    new = _park_manual(agent, job, now+40)
    repo.finish_waiting_run(new['run_id'], SchedulerRunFinish(status='done', now=now+60), expected_waiting=new)
    before = len(calls)
    assert repo._advance_history_index_slice(deadline=time.monotonic()+1)['complete']
    assert len(calls) == before + 1
    from shutil import copyfile
    index = repo._history_index.path
    temporary = index.with_suffix('.replacement')
    copyfile(index, temporary)
    temporary.replace(index)
    assert repo._advance_history_index_slice(deadline=time.monotonic()+1)['complete']
    assert len(calls) == before + 2


@pytest.mark.parametrize('owner', OWNERS)
def test_explicit_stop_midway_through_system_recovery_consumes_original_makeup(tmp_path, owner):
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    agent, repo, job = _case(tmp_path, owner)
    actor = agent._current_run_params
    old = _waiting_due_round(agent, repo, job)
    now = old['watchdog']['check_at'] + 1
    fenced = repo.update_round_check(old, {**old['watchdog'], 'claim_id': '', 'effects_possible': False,
        'original_claim_id': old.get('claim_id') or '', 'check_at': now}, cancel_at=now)
    assert fenced and fenced['cancel_initiated_by'] == 'system'
    agent._current_run_params = actor
    tool = ScheduleTool(agent)
    cancelled = tool.execute({'action': 'cancel', 'job_id': job['job_id'], 'expected_version': repo.get_job(job['job_id'])['version']})
    assert cancelled.ok, cancelled.output
    replacement = tool.execute({'action': 'run_now', 'job_id': job['job_id']})
    assert replacement.ok, replacement.output
    assert _terminal(repo, old)['cancel_reason'] == 'SCHEDULER_OUTPUT_STALLED'
    _tick(agent, now+600, steps=6)
    assert not any(r.get('makeup_for') == old['run_id'] for r in _job_runs(repo, job['job_id']))


@pytest.mark.parametrize('owner', OWNERS)
def test_successful_model_makeup_keeps_result_in_history_without_a_chat_message(tmp_path, owner):
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery

    agent, repo, anchor = _case(tmp_path, owner)
    agent.config.enable_tools = False
    at = time.time()
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='模型监控', prompt='给出本次检查结果', thread_id=anchor['thread_id'],
        creator=anchor['creator'], execution={'mode': 'isolated'}, delivery={'mode': 'origin'},
        schedule={'kind': 'every', 'every_seconds': 86400, 'anchor_at': at + 3*86400, 'timezone': 'UTC'}, now=at))
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    old = _park_manual(agent, job, at)
    _advance(agent, old['watchdog']['check_at'] + 1, ticks=4)
    makeup, = [r for r in _job_runs(repo, job['job_id']) if r.get('makeup_for') == old['run_id']]
    channels = _RetryDelivery()
    channels.status = 'not_applicable' if owner == 'tui-local-main' else 'sent'
    agent.backend = _Backend()
    agent.delivery_service = channels
    service, store = agent.scheduler_service, agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': service})
    ready = makeup['dispatch_after'] + 1
    service.enqueue_ready_runs(now=ready)
    wake = next(w for w in store.wakes.pending(limit=0) if w.root_task_id == makeup['run_id'])
    scheduler.tick_thread(wake.thread_id, now=ready)
    terminal = _terminal(repo, makeup)
    assert terminal['status'] == 'done' and terminal['response'] == '已按计划完成。'
    assert terminal['delivery_status'] == 'suppressed' and not channels.attempts
    assert not any('已按计划完成。' in row.content for row in store.messages.recent(job['thread_id'], limit=0))


@pytest.mark.parametrize('owner', OWNERS)
def test_explicit_restart_preserves_live_old_executor(tmp_path, owner):
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token

    agent, repo, job = _case(tmp_path, owner)
    actor = agent._current_run_params
    run = _waiting_due_round(agent, repo, job)
    # 用当前进程的身份表示仍存活的共享宿主，原取消合同不会对它发信号。
    import os
    _legacy_cancelled(agent, _child(agent, run), pid=os.getpid(), birth=capture_process_birth_token(os.getpid()),
                      session_status='running', fresh_session_id=False)
    agent._current_run_params = actor
    tool = ScheduleTool(agent)
    cancelled = tool.execute({'action': 'cancel', 'job_id': job['job_id'], 'expected_version': repo.get_job(job['job_id'])['version']})
    assert cancelled.ok, cancelled.output
    new = tool.execute({'action': 'run_now', 'job_id': job['job_id']})
    assert not new.ok and repo.get_active_run(run['run_id'])['status'] == 'waiting'
    assert not any(row['trigger'] == 'manual' for row in _job_runs(repo, job['job_id']))


@pytest.mark.parametrize('owner', OWNERS)
def test_transient_projection_deadline_keeps_the_original_observation_window(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.task_resources import RuntimeRepository
    from agent_py_agent.agent.scheduler.watchdog import STALL_WINDOW_SECONDS

    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    supervisor = agent.scheduler_service.round_supervision
    original = RuntimeRepository._runtime_connection
    expires = [True]

    def bounded_read(reader, *, deadline=None):
        if reader.read_only and deadline is not None and expires:
            expires.pop()
            deadline = time.monotonic() - 1
        return original(reader, deadline=deadline)

    monkeypatch.setattr(RuntimeRepository, '_runtime_connection', bounded_read)
    initial = run['watchdog']['check_at']
    supervisor._check(run, initial)
    current = repo.get_active_run(run['run_id'])
    assert not expires and current['watchdog']['state'] == 'progressing'
    assert current['watchdog']['check_at'] == initial + STALL_WINDOW_SECONDS

    # 两次读都过期时保留原执行身份和首个有效游标，直到完整证据恢复。
    expires.extend((True, True))
    due = current['watchdog']['check_at']
    supervisor._check(current, due)
    waiting = repo.get_active_run(run['run_id'])
    assert not expires and waiting['watchdog']['state'] == 'unknown'
    assert waiting['watchdog']['reason_code'] == 'projection_read_deadline'
    assert waiting['watchdog']['cursor'] == current['watchdog']['cursor']
    assert not waiting.get('cancel_requested_at') and not agent.delivery_service.sent
    supervisor._check(waiting, waiting['watchdog']['check_at'])
    assert _terminal(repo, run)['status'] == 'failed'


@pytest.mark.parametrize('owner', OWNERS)
def test_busy_tool_evidence_reopens_once_before_extending_the_window(tmp_path, owner, monkeypatch):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.conversation import task_resources
    from agent_py_agent.agent.scheduler.watchdog import STALL_WINDOW_SECONDS

    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    due = run['watchdog']['check_at']
    original = task_resources.round_runtime_facts
    path = tmp_path / 'contended-evidence.sqlite3'
    with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path, timeout=0)) as reader:
        writer.execute('CREATE TABLE evidence (item INTEGER)')
        writer.execute('BEGIN EXCLUSIVE')

        def during_write(host, current, children):
            try:
                reader.execute('SELECT item FROM evidence').fetchall()
            finally:
                writer.rollback()
            return original(host, current, children)

        monkeypatch.setattr(task_resources, 'round_runtime_facts', during_write)
        agent.scheduler_service.round_supervision._check(run, due)
    observed = repo.get_active_run(run['run_id'])
    assert observed['watchdog']['state'] == 'progressing' and 'cursor' in observed['watchdog']
    assert observed['watchdog']['check_at'] == due + STALL_WINDOW_SECONDS
    assert not observed.get('cancel_requested_at')
