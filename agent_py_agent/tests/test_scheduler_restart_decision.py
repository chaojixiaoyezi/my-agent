"""所有运行形态的属主重跑决定都通过原 schedule 工具交接身份。"""
import json
import sqlite3
import time

import pytest

from agent_py_agent.agent.scheduler.repository import SchedulerNotFoundError, SchedulerRunFinish
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests.test_scheduler_stall_watchdog import (
    OWNERS,
    _case,
    _child,
    _dead_pid,
    _job_runs,
    _legacy_cancelled,
    _terminal,
)


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('state', ['waiting', 'running', 'watchdog'])
def test_decision_starts_one_new_identity_and_rejects_late_finish(tmp_path, monkeypatch, owner, state):
    agent, repo, job = _case(tmp_path, owner)
    service, actor = agent.scheduler_service, agent._current_run_params
    old = repo.reserve_manual_run(job['job_id'])
    now = old['dispatch_after']+1
    service.enqueue_ready_runs(now=now)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == old['run_id'])
    claim = service.claim_wake(signal, now=now).claim
    assert claim
    repo.mark_run_running(old['run_id'], claim.claim_id)
    run = repo.get_active_run(old['run_id'], include_clock=False)
    if state != 'running':
        run = service.park_waiting(claim)
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    if state == 'watchdog':
        repo.update_round_check(run, {**run['watchdog'], 'state':'stalled', 'effects_possible':False,
            'original_claim_id': run.get('claim_id') or '', 'claim_id': ''}, cancel_at=time.time())
        # 撤权之后独立副作用账暂不可读，系统收尾需留在下一窗口。
        def unavailable(*args):
            raise sqlite3.OperationalError('effect evidence busy')
        monkeypatch.setattr('agent_py_agent.agent.conversation.task_resources.round_runtime_facts', unavailable)
    agent._current_run_params = actor
    tool = ScheduleTool(agent)
    cancel = tool.execute({'action':'cancel', 'job_id':job['job_id'], 'expected_version':repo.get_job(job['job_id'])['version']})
    assert cancel.ok, cancel.output
    if state == 'watchdog':
        pending = repo.get_active_run(run['run_id'])
        assert pending and pending['cancel_initiated_by'] == 'system'
    result = tool.execute({'action':'run_now','job_id':job['job_id']})
    assert result.ok, result.output
    new = json.loads(result.output)['run']
    assert len(_job_runs(repo, job['job_id'])) == 1 and new['run_id'] != run['run_id']
    terminal = _terminal(repo, run)
    assert terminal['status'] == 'unknown' and terminal['reexecutable'] is False
    assert not agent.delivery_service.sent
    assert not tool.execute({'action': 'run_now', 'job_id': job['job_id']}).ok
    with pytest.raises(SchedulerNotFoundError):
        repo.finish_run(run['run_id'], claim.claim_id, SchedulerRunFinish(status='done', response='延迟回执'))
    assert _terminal(repo, run)['status'] == 'unknown'
    ready = time.time()+3
    service.enqueue_ready_runs(now=ready)
    wake = next(s for s in agent.conversation_store.wakes.pending() if s.root_task_id == new['run_id'])
    fresh = service.claim_wake(wake, now=ready).claim
    assert fresh and fresh.run_id == new['run_id']


@pytest.mark.parametrize('owner', OWNERS)
def test_queued_legacy_notice_gives_chat_choices_on_delivery(tmp_path, owner):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
    agent, repo, job = _case(tmp_path, owner)
    now = time.time()
    def old_notice(current):
        current = apply_attention(current, {'status': 'unknown', 'trigger': 'due', 'run_id': 'pending-old-round',
            'error_code': 'SCHEDULER_RUN_OUTCOME_UNKNOWN'}, now=now)
        row, = current['attention']['notices']
        row['text'] = ('原轮 pending-old-round 结果未确认。请决定：/schedule settle job01 done（已发生）'
                       '| not_done（未发生）| redo（重做一次）。')
        return current
    repo.update_job_attention(job['job_id'], old_notice, now=now)
    flush_attention(agent, job['job_id'], now=now)
    delivered, = agent.delivery_service.sent
    assert 'pending-old-round' in delivered and '你不用回复；想再做一次可以说「重做一次」' in delivered
    assert '已发生' not in delivered
    assert '/schedule' not in delivered
