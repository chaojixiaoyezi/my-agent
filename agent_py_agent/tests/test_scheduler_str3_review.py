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
        assert _notices(agent, job) == []
    assert worker.tick_thread(legacy.thread_id, now=current + 60) == []
    assert store.wakes.pending_one(legacy.wake_signal_id) is None
    assert len(_notices(agent, job)) == 1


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
