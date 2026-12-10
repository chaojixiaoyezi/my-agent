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
    assert not _notices(agent, job)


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
@pytest.mark.parametrize('recover', [False, True])
def test_health_held_overnight_and_current_episode_flushed_at_most_once(tmp_path, owner, recover):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
    agent, repo, job = _case(tmp_path, owner)
    recipients = []
    deliver = agent.delivery_service.deliver
    def record_recipient(context, envelope):
        recipients.append((context.channel, context.target))
        return deliver(context, envelope)
    agent.delivery_service.deliver = record_recipient
    night = datetime(2026, 3, 7, 23, 5, tzinfo=ZoneInfo('America/Los_Angeles')).timestamp()
    morning = datetime(2026, 3, 8, 8, 0, tzinfo=ZoneInfo('America/Los_Angeles')).timestamp()
    for n in range(4):
        run = {'status': 'unknown', 'error_code': 'SCHEDULER_RUN_OUTCOME_UNKNOWN', 'run_id': f'srun_stall{n}',
               'trigger': 'due', 'cancel_reason': 'SCHEDULER_OUTPUT_STALLED', 'cancel_initiated_by': 'system'}
        def finish(current):
            if hasattr(agent.scheduler_service, 'round_supervision'):
                return apply_attention(current, run, now=night + n, timezone_name='America/Los_Angeles')
            return apply_attention(current, run, now=night + n)
        if hasattr(agent.scheduler_service, 'round_supervision'):
            repo.update_job_attention(job['job_id'], finish, now=night + n)
        else:
            repo.update_job_attention(job['job_id'], finish)
    if recover:
        repo.update_job_attention(job['job_id'], lambda cur: apply_attention(cur, {
            'run_id': 'srun_recovered', 'status': 'done', 'trigger': 'due'}, now=night + 300))
    if hasattr(agent.scheduler_service, 'round_supervision'):
        flush_attention(agent, job['job_id'], now=night + 301)
    _tick(agent, night + 302, steps=2)
    assert not _notices(agent, job) and not agent.delivery_service.sent
    _tick(agent, morning + 1, steps=5)
    attention = repo.get_job(job['job_id'])['attention']
    assert attention['self_heal']['count'] == 4
    assert len(attention['uncertain']) == 4
    if owner == 'feishu-user':
        assert len(agent.delivery_service.sent) == (0 if recover else 1)
        assert recipients == ([] if recover else [('feishu', 'ou_st_user')])
    else:
        assert len(_notices(agent, job)) == (0 if recover else 1)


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
    assert not agent.delivery_service.sent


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
@pytest.mark.parametrize('recover', [False, True])
def test_night_failure_is_current_at_sunrise_and_output_route_is_available(tmp_path, owner, recover):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
    agent, repo, job = _case(tmp_path, owner)
    night = datetime(2026, 11, 1, 1, 10, tzinfo=ZoneInfo('America/Los_Angeles')).timestamp()
    morning = datetime(2026, 11, 1, 8, 0, tzinfo=ZoneInfo('America/Los_Angeles')).timestamp()
    fixed = hasattr(agent.scheduler_service, 'round_supervision')
    for i, code in enumerate(['SYNTHETIC_A', 'SYNTHETIC_B', *([''] if recover else [])]):
        at = night + i * 60
        run = {'status': 'failed' if code else 'done', 'trigger': 'due', 'run_id': 'test-' + str(i), 'error_code': code}
        kwargs = {'timezone_name': 'America/Los_Angeles'} if fixed else {}
        repo.update_job_attention(job['job_id'], lambda current: apply_attention(current, run, now=at, **kwargs),
                                  **({'now': at} if fixed else {}))
        flush_attention(agent, job['job_id'], **({'now': at} if fixed else {}))
    assert not agent.delivery_service.sent and not _notices(agent, job)
    _tick(agent, morning, steps=5)
    assert len(agent.delivery_service.sent) == int(not recover)
    if not recover:
        assert 'SYNTHETIC_B' in agent.delivery_service.sent[0] and 'SYNTHETIC_A' not in agent.delivery_service.sent[0]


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
