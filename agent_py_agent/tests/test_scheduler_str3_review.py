"""回归原调度、会话、历史索引和资源停止流水线。"""
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.scheduler.control import cancel_scheduled_task
from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import (
    _child,
    _child_failures,
    _dead_pid,
    _legacy_cancelled,
)
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _case,
    _notices,
    _publish_legacy_attention,
    _stuck_round,
    _ticker,
    _waiting_due_round,
)


def _prepare(agent, clock, now):
    clock[0] += 3
    agent.scheduler_service.prepare_tick_slice(now=now, deadline=clock[0] + 30, limit=16, notify=lambda: None)


def _attention_wakes(store):
    return [row for row in store.wakes.pending() if row.metadata.get('scheduler_attention_delivery') is True]


def _commit_settlement(agent, repo, job, run, monkeypatch):
    clock = [1000.0]
    _ticker(agent, monkeypatch, clock=clock)
    current = float(job['next_run_at']) - 120
    for _ in range(12):
        _prepare(agent, clock, current)
        if repo.get_active_run(run['run_id']) is None:
            break
    archived = repo.effect_run(run['run_id'])
    assert archived and archived['status'] == 'unknown'
    assert not _attention_wakes(agent.conversation_store)
    notice, = repo.get_job(job['job_id'])['attention']['notices']
    assert (notice['status'], notice['attempts']) == ('pending', 0)
    return clock, current


def _request_cancel(agent, repo, job, run, *, runner=None):
    from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token

    child = _child(agent, run)
    pid = runner.pid if runner is not None else _dead_pid()
    birth = capture_process_birth_token(pid) if runner is not None else ''
    _legacy_cancelled(agent, child, pid=pid, birth=birth, session_status='running', fresh_session_id=False)
    repo.cancel_job_runs(job['job_id'], expected_version=repo.get_job(job['job_id'])['version'])
    facts = cancel_scheduled_task(agent, repo, repo.get_active_run(run['run_id']))
    assert facts['status'] == 'cancel_requested' and _child_failures(facts), facts
    agent.conversation_store.wakes.mark_handled(run['wake_signal_id'])
    return repo.get_active_run(run['run_id'])


def _notice_job(agent, repo, existing_job, *, route):
    from agent_py_agent.agent.conversation.execution_threads import ensure_execution_thread
    from agent_py_agent.agent.scheduler.delivery_policy import available_delivery_targets
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.user_space.identity_store import (
        ProviderIdentityRecord,
    )
    from agent_py_agent.tests.support.home_records import seed_provider_identity

    store, home = agent.conversation_store, agent.home_paths
    source = store.threads.require(existing_job.get('source_thread_id') or existing_job['thread_id'])
    repo.pause_job(existing_job['job_id'], expected_version=existing_job['version'])
    delivery, destination = {'mode': 'origin'}, source
    feishu_owner = home.owner_kind == 'user'
    if route.startswith('fallback'):
        actor_id = 'ou_st_user' if feishu_owner else 'ou_admin'
        if feishu_owner:
            seed_provider_identity(home, ProviderIdentityRecord(provider='feishu', provider_subject_id=actor_id,
                                                               owner_kind='user', owner_id=actor_id))
        destination = store.threads.get_or_create({'channel': 'feishu', 'channel_conversation_id': 'oc_notice',
            'channel_user_id': actor_id, 'canonical_user_id': actor_id, 'owner_id': home.owner_id,
            'owner_home': str(home.owner_home_dir)})
        row = next(row for row in available_delivery_targets(agent) if row['thread_id'] == destination.thread_id)
        delivery = {'mode': 'bound', 'targets': [{'target_kind': 'channel_binding', 'binding_id': row['binding_id']}]}
    thread = ensure_execution_thread(agent, source.thread_id, 'notice-job', kind='scheduled') if route == 'fallback-work' else source
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='合成提醒', prompt='合成检查', thread_id=thread.thread_id,
        source_thread_id=source.thread_id,
        creator=existing_job['creator'], delivery=delivery, execution={'mode': 'isolated' if route == 'isolated' else 'followup'},
        schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'}, now=900))
    if route.startswith('fallback'):
        additional = store.threads.bind_channel({'thread_id': destination.thread_id, 'channel': 'feishu',
            'channel_conversation_id': 'oc_other_notice', 'channel_user_id': 'ou_str3_unselected'})
        assert additional.channel_bindings[-1].channel_user_id == 'ou_str3_unselected'
        store.storage.thread_path(source.thread_id).unlink()
    return job, destination


def _delivery_receipts(agent, monkeypatch):
    from agent_py_agent.agent.adapter import feishu
    from agent_py_agent.agent.delivery import DeliveryService, build_default_channel_registry

    adapter = feishu.FeishuAdapter({'feishu_session_lock_enabled': False})
    monkeypatch.setattr(adapter, '_get_tenant_access_token', lambda: 'synthetic-only')
    sent = []

    def send(_method, _path, body, _token):
        sent.append((body['receive_id'], body['uuid']))
        return {'code': 0, 'data': {'message_id': 'om_str3_notice'}}

    monkeypatch.setattr(feishu, '_feishu_msg_api_with_retry', send)
    registry = build_default_channel_registry(agent.config)
    registry.register_adapter('feishu', adapter, capabilities=registry.capabilities_for('feishu'))
    agent.delivery_service = DeliveryService(registry)
    return sent


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('route', ('normal', 'isolated', 'fallback', 'fallback-work'))
@pytest.mark.parametrize('wake_kind', ('immediate', 'legacy', 'restart'))
def test_settlement_notice_reaches_exact_delivery_thread(tmp_path, owner, route, wake_kind, monkeypatch):
    from agent_py_agent.agent.scheduler.recovery import prepare_repository

    agent, repo, existing_job = _case(tmp_path, owner)
    job, destination = _notice_job(agent, repo, existing_job, route=route)
    sent = _delivery_receipts(agent, monkeypatch)
    store = agent.conversation_store
    run = _waiting_due_round(agent, repo, job)
    if route.startswith('fallback'):
        assert run['thread_fallback']['fallback_thread_id'] == run['thread_id']
    if route == 'fallback-work':
        assert store.threads.load(job['thread_id']) is not None
    if route != 'normal':
        assert run['thread_id'] != job['thread_id']
    stuck = _request_cancel(agent, repo, job, run)
    job = repo.get_job(job['job_id'])
    clock, current = _commit_settlement(agent, repo, job, stuck, monkeypatch)
    repo.pause_job(job['job_id'], expected_version=repo.get_job(job['job_id'])['version'])
    if wake_kind == 'legacy':
        agent.scheduler_service._tick_progress = prepare_repository(repo, store, now=current)
        _publish_legacy_attention(store, run['thread_id'], run['run_id'])
    else:
        if wake_kind == 'restart':
            agent.scheduler_service._tick_progress = prepare_repository(repo, store, now=current)
        for _ in range(6):
            _prepare(agent, clock, current)
            if _attention_wakes(store):
                break
        if wake_kind == 'immediate':
            assert clock[0] < 1030.0
    worker = BackgroundMainAgentScheduler({'runtime': SimpleNamespace(agent=agent), 'store': store})
    for signal in _attention_wakes(store):
        assert worker.tick_thread(signal.thread_id, now=current) == []

    if owner == 'feishu-user' or route.startswith('fallback'):
        assert len(sent) == 1, sent
        ((target, key),) = sent
        assert target == destination.channel_bindings[0].channel_user_id and key
    else:
        assert len(_notices(agent, job)) == 1 and not sent
        if route == 'isolated':
            assert not _notices(agent, {'thread_id': run['thread_id']})
    assert not _attention_wakes(store) and repo.get_job(job['job_id'])['attention']['notices'] == []
    clock[0] += 35
    _prepare(agent, clock, current + 60)
    assert not _attention_wakes(store)
    history, errors = repo.history(job_id=job['job_id'])
    assert not errors and [(row['run_id'], row['status']) for row in history] == [(run['run_id'], 'unknown')]


@pytest.mark.parametrize('owner', OWNERS)
def test_legacy_attention_wake_defers_when_history_index_read_is_busy(tmp_path, owner, monkeypatch):
    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    _clock, current = _commit_settlement(agent, repo, job, stuck, monkeypatch)
    store = agent.conversation_store
    store.wakes.mark_handled(stuck['wake_signal_id'])
    legacy = _publish_legacy_attention(store, stuck['thread_id'], stuck['run_id'])
    worker = BackgroundMainAgentScheduler({'runtime': SimpleNamespace(agent=agent), 'store': store})

    index = repo._history_index
    with closing(sqlite3.connect(index.path, timeout=0)) as blocker:
        # WAL 的写者不阻塞只读连接，改用 SQLite 原生回滚日志锁复现真实 SQLITE_BUSY。
        assert blocker.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'
        blocker.execute('BEGIN EXCLUSIVE')
        monkeypatch.setattr('agent_py_agent.agent.scheduler.history_index._sqlite_timeout', lambda _deadline: 0.0)
        rows, errors = index.read(run_id=stuck['run_id'])
        assert not rows and errors == ['SCHEDULER_HISTORY_READ_FAILED', 'OperationalError']
        assert worker.tick_thread(legacy.thread_id, now=current) == []
        assert store.wakes.pending_one(legacy.wake_signal_id) is not None
        assert worker._wake_retry_after[legacy.wake_signal_id] > current
        retry, error = store.wakes.attempts.state_report(legacy.wake_signal_id)
        assert error is None and retry.total_count == 0
        assert retry.uncounted_count == 1
        assert retry.uncounted_reason_code == "error:SCHEDULER_HISTORY_INDEX_PENDING"
        assert _notices(agent, job) == []
    assert worker.tick_thread(legacy.thread_id, now=current + 60) == []
    assert store.wakes.pending_one(legacy.wake_signal_id) is None
    assert not store.wakes.attempts.has_ledger(legacy.wake_signal_id)
    assert len(_notices(agent, job)) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_deleted_route_retains_retry_and_releases_owner_until_due(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.owner_wake_discovery import (
        _has_due_scheduler_fact,
        _retirement_scheduler_present,
        _RetirementRead,
    )
    from agent_py_agent.agent.scheduler.monitor_attention import NOTICE_ATTEMPTS_MAX_COUNT

    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    clock, current = _commit_settlement(agent, repo, job, stuck, monkeypatch)
    paused = repo.pause_job(job['job_id'], expected_version=repo.get_job(job['job_id'])['version'])
    assert paused['status'] == 'paused'
    store = agent.conversation_store
    store.wakes.mark_handled(stuck['wake_signal_id'])
    store.storage.thread_path(job['thread_id']).unlink()
    assert store.threads.load(job['thread_id']) is None
    home = agent.home_paths.owner_home_dir
    assert _has_due_scheduler_fact(home)
    assert _retirement_scheduler_present(home, _RetirementRead(clock[0] + 30, home=home), current)

    for _ in range(NOTICE_ATTEMPTS_MAX_COUNT + 3):
        clock[0] += 35
        _prepare(agent, clock, current)

    notice, = repo.get_job(job['job_id'])['attention']['notices']
    assert (notice['status'], notice['attempts'], notice.get('last_status')) == (
        'pending', 1, 'no_route')
    assert notice['retry_at'] > current
    assert not _attention_wakes(store) and not agent.delivery_service.sent
    deadlines = []
    assert not _has_due_scheduler_fact(home, deadline_out=deadlines)
    assert notice['retry_at'] in deadlines
    read = _RetirementRead(clock[0] + 30, home=home)
    assert not _retirement_scheduler_present(home, read, current)
    assert read.future_due == notice['retry_at']
    assert _retirement_scheduler_present(home, _RetirementRead(clock[0] + 30, home=home), notice['retry_at'])


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('resource', ('background', 'pty'))
def test_archived_cleanup_waits_for_live_round_resource(tmp_path, owner, resource, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import (
        stale_scheduler_cancellations,
    )
    from agent_py_agent.agent.tooling import (
        process_resource_stop,
        process_session_cleanup,
        pty_sessions,
    )
    from agent_py_agent.agent.tooling.background_process_launch import _reservation
    from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
    from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
    from agent_py_agent.agent.tooling.process_session_store import (
        ProcessSessionStore,
        process_session_store_root,
    )
    from agent_py_agent.tests._managed_process_harness import managed_request

    agent, repo, job = _case(tmp_path, owner)
    run = _waiting_due_round(agent, repo, job)
    run_id, thread_id = run['run_id'], run['thread_id']
    home = str(agent.home_paths.owner_home_dir)
    authority = agent.subagents.runtime_db.record_run_creation(
        owner_id=agent.home_paths.owner_id, conversation_task_id=run_id, thread_id=thread_id,
        run_id=run_id, role='main')
    scope = ProcessExecutionScope(home, thread_id, run_id, run_id, authority['attempt_id'])
    real_monotonic = time.monotonic

    with ExitStack() as stack:
        runner = stack.enter_context(subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE))
        stack.callback(runner.stdin.close)
        if resource == 'background':
            process = stack.enter_context(subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE))
            stack.callback(process.stdin.close)
            root = process_session_store_root(home, home)
            request = managed_request(tmp_path, execution_scope=scope, store_root=root,
                                      access_scope=ProcessAccessScope(agent.home_paths.owner_id, thread_id, home))
            record = _reservation(request, 'bg-str3-round')
            birth = capture_process_birth_token(process.pid)
            assert birth
            ProcessSessionStore(root).write({**record, 'status': 'unknown', 'pid': process.pid,
                                             'pid_birth_token': birth, 'started_at': time.time()})
            # 停止运输暂时没有回执；真实 Store 仍按 PID 出生身份确认进程尚未退出。
            monkeypatch.setattr(process_session_cleanup, '_terminate_frozen_instances', lambda *_args: ())
            def exit_resource():
                process.stdin.close()
                process.wait(timeout=10)
        else:
            registry = pty_sessions.PtySessionRegistry()
            monkeypatch.setattr(process_resource_stop, 'pty_session_registry', registry)
            monkeypatch.setattr(pty_sessions, '_sandbox_exec', lambda *_args, **_kwargs: ([sys.executable, '-c', 'input()'], False))
            monkeypatch.setattr(pty_sessions, '_start_stop_checkpoint_thread_locked', lambda *_args, **_kwargs: None)
            session = registry.start('合成等待输入', tmp_path, owner_home=home,
                run_scope={'owner_home': home, 'session_id': thread_id, 'root_task_id': run_id,
                           'run_id': run_id, 'attempt_id': authority['attempt_id']})
            process = session.process

            def exit_resource():
                with monkeypatch.context() as os_clock:
                    os_clock.setattr(time, 'monotonic', real_monotonic)
                    registry.close(session.session_id)
                    process.wait(timeout=10)
                assert session.termination.confirmed

            stack.callback(exit_resource)

        stuck = _request_cancel(agent, repo, job, run, runner=runner)
        clock = [1000.0]
        _ticker(agent, monkeypatch, clock=clock)
        before_due = float(repo.get_job(job['job_id'])['next_run_at']) - 120
        for _ in range(12):
            _prepare(agent, clock, before_due)
        terminal = repo.effect_run(run_id)
        assert repo.get_active_run(run_id) is None and terminal['status'] == 'unknown'
        assert repo.get_job(job['job_id'])['cancel_pending_run_ids'] == [run_id]
        runner.stdin.close()
        runner.wait(timeout=10)

        observed = cancel_scheduled_task(agent, repo, terminal)['resources']['main']
        if resource == 'background':
            assert not observed['background_confirmed'] and observed['sessions'][0]['session_id'] == 'bg-str3-round'
        else:
            assert observed['pty']['status'] == 'requested' and observed['pty']['session_ids'] == (session.session_id,)
        for _ in range(6):
            _prepare(agent, clock, before_due)
        assert process.poll() is None
        assert repo.get_job(job['job_id'])['cancel_pending_run_ids'] == [run_id]
        settled, = stale_scheduler_cancellations(agent, older_than_seconds=0, apply=True)
        assert not settled['settled'] and repo.get_job(job['job_id'])['cancel_pending_run_ids'] == [run_id]
        exit_resource()
        for _ in range(6):
            _prepare(agent, clock, before_due)
        assert repo.get_job(job['job_id'])['cancel_pending_run_ids'] == []
        assert repo.effect_run(stuck['run_id']) == terminal


def _runtime_only_feishu_channels(agent, monkeypatch):
    from agent_py_agent.agent.adapter import feishu
    from agent_py_agent.agent.delivery import DeliveryService, build_default_channel_registry

    # Leave agent.delivery_service without a Feishu adapter so only runtime.channels can deliver to Feishu.
    agent.delivery_service = DeliveryService(build_default_channel_registry(agent.config))
    adapter = feishu.FeishuAdapter({'feishu_session_lock_enabled': False})
    monkeypatch.setattr(adapter, '_get_tenant_access_token', lambda: 'synthetic-only')
    sent = []

    def send(_method, _path, body, _token):
        sent.append((body['receive_id'], body['uuid']))
        return {'code': 0, 'data': {'message_id': 'om_mn3m_notice'}}

    monkeypatch.setattr(feishu, '_feishu_msg_api_with_retry', send)
    registry = build_default_channel_registry(agent.config)
    registry.register_adapter('feishu', adapter, capabilities=registry.capabilities_for('feishu'))
    return DeliveryService(registry), sent


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('route', ('isolated', 'fallback', 'fallback-work'))
@pytest.mark.parametrize('wake_kind', ('immediate', 'restart', 'legacy'))
def test_attention_notice_uses_runtime_channels_on_verified_routes(
    tmp_path, owner, route, wake_kind, monkeypatch,
):
    from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentRuntime
    from agent_py_agent.agent.scheduler.recovery import prepare_repository

    agent, repo, existing_job = _case(tmp_path, owner)
    job, destination = _notice_job(agent, repo, existing_job, route=route)
    runtime_channels, sent = _runtime_only_feishu_channels(agent, monkeypatch)
    store = agent.conversation_store
    run = _waiting_due_round(agent, repo, job)
    stuck = _request_cancel(agent, repo, job, run)
    job = repo.get_job(job['job_id'])
    clock, current = _commit_settlement(agent, repo, job, stuck, monkeypatch)
    repo.pause_job(job['job_id'], expected_version=repo.get_job(job['job_id'])['version'])
    if wake_kind == 'legacy':
        agent.scheduler_service._tick_progress = prepare_repository(repo, store, now=current)
        _publish_legacy_attention(store, run['thread_id'], run['run_id'])
    else:
        if wake_kind == 'restart':
            agent.scheduler_service._tick_progress = prepare_repository(repo, store, now=current)
        for _ in range(6):
            _prepare(agent, clock, current)
            if _attention_wakes(store):
                break

    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=runtime_channels)
    worker = BackgroundMainAgentScheduler({
        'runtime': runtime,
        'store': store,
        'scheduler_service': agent.scheduler_service,
    })
    for signal in _attention_wakes(store):
        assert worker.tick_thread(signal.thread_id, now=current) == []

    if owner == 'feishu-user' or route.startswith('fallback'):
        assert len(sent) == 1, sent
        ((target, key),) = sent
        assert target == destination.channel_bindings[0].channel_user_id and key
    else:
        assert len(_notices(agent, job)) == 1 and not sent
        assert not _notices(agent, {'thread_id': run['thread_id']})
    assert not _attention_wakes(store)
    assert repo.get_job(job['job_id'])['attention']['notices'] == []


@pytest.mark.parametrize('owner', OWNERS)
def test_failed_round_closeout_delivers_fallback_attention_via_runtime_channels(
    tmp_path, owner, monkeypatch,
):
    from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentRuntime

    agent, repo, existing_job = _case(tmp_path, owner)
    job, destination = _notice_job(agent, repo, existing_job, route='fallback')
    job = repo.update_job(
        job['job_id'],
        patch={
            'rules': [{
                'id': 'probe',
                'name': '确定性探测',
                'use_llm': False,
                'tool': {'name': 'read_file', 'arguments': {'path': 'missing_mn3m_probe.json'}},
                'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'},
            }],
        },
        expected_version=job['version'],
        now=950,
    )
    runtime_channels, sent = _runtime_only_feishu_channels(agent, monkeypatch)
    store = agent.conversation_store

    agent.scheduler_service.enqueue_ready_runs(now=1000)
    signal = next(row for row in store.wakes.pending() if row.root_task_id.startswith('srun_'))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=runtime_channels)
    worker = BackgroundMainAgentScheduler({
        'runtime': runtime,
        'store': store,
        'scheduler_service': agent.scheduler_service,
    })
    assert worker.tick_thread(signal.thread_id, now=1001) == []

    assert len(sent) == 1, sent
    ((target, key),) = sent
    assert target == destination.channel_bindings[0].channel_user_id and key
    assert repo.get_job(job['job_id'])['attention']['notices'] == []
