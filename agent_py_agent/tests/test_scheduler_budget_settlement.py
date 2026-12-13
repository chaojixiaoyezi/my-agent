"""只推进模拟工位和私有调度账本；不启动进程、不连接渠道。"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    FakeDeliveryService,
    runtime,
    task_resources,
)
from agent_py_agent.agent.scheduler import dispatch, repository, watchdog
from agent_py_agent.agent.scheduler.alert_delivery import delivery_event_key
from agent_py_agent.tests import test_scheduler_budget_closeout as closeout
from agent_py_agent.tests.test_scheduler_run_budget import OWNERS, _start

clock, work = closeout.clock, closeout.work
pytestmark = pytest.mark.parametrize('owner', OWNERS)


@pytest.mark.parametrize('case', ['unknown', 'processes', 'registered', 'exception'])
def test_archived_cleanup_charges_only_finished_attempts(tmp_path, owner, clock, work, monkeypatch, case):
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock)
    service = agent.scheduler_service
    run = service.park_waiting(claim, now=clock[0])
    agent.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=clock[0])
    clock[0] = run['run_deadline_at']
    monkeypatch.setattr(repository, 'ARCHIVED_CANCEL_RETRY_LIMIT_COUNT', 2)

    def cleanup(batch):
        if case == 'exception':
            raise OSError('synthetic cleanup failed')
        return {'main': {'status': 'unknown' if case == 'unknown' else 'not_selected'},
                'children': {'ok': False, 'failed': [{'error_code': 'RUNNER_EXIT_UNCONFIRMED'}]}}

    monkeypatch.setattr(task_resources, 'cleanup_task_resources', cleanup)
    assert service.round_supervision._check(run, clock[0])
    row, = repo.history(job_id=job['job_id'])[0]
    assert not row.get('cancel_cleanup_confirmed') and row['status'] == 'unknown'
    retries = OrderedDict()

    def tick():
        page = dispatch.SchedulerTickPage(time.monotonic() + 60, 4)
        dispatch._retry_cancellations(service, page=page, retries=retries, now=clock[0])
        return page

    def saved():
        return repo.get_job(job['job_id'])

    for attempt in (1, 2):
        tick()
        assert len(work) == 1
        assert (retries[claim.run_id].attempts if retries else 0) == attempt - 1
        if case == 'exception':
            with pytest.raises(OSError):
                work.pop()()
        else:
            work.pop()()
        with monkeypatch.context() as live:
            if case == 'registered':
                live.setattr(interrupt, 'is_interruptible_registered', lambda name: True)
            result = tick()
        assert not work
        if case == 'processes':
            assert result.after.draft.run['run_id'] == claim.run_id
            dispatch._retry_cancellations(service, page=result, retries=retries, now=clock[0])
            assert claim.run_id not in saved().get('cancel_pending_run_ids', ())
            return
        check = repository.cancel_cleanup_check(saved(), claim.run_id)
        assert check['attempts'] == attempt
        tick()
        assert not work
        retries[claim.run_id] = replace(retries[claim.run_id], attempted_at=time.monotonic() - retries[claim.run_id].delay)
    assert check['outcome'] == 'unknown' and claim.run_id in saved()['cancel_pending_run_ids']
    tick()
    dispatch._retry_cancellations(service)
    assert not work and not repo.pending_cancellation_runs(include_review=False)


def _cache(store, signal, *, sent):
    frozen = {'schema_version': 'wake-owner-delivery.v2', 'task_id': signal.root_task_id,
              'reason': signal.reason, 'content': '合成部分答复', 'external_sent': sent,
              'receipt_id': 'synthetic-ack' if sent else ''}
    return store.wakes.cache_delivery(signal.wake_signal_id, frozen)


@pytest.mark.parametrize('matching', [True, False])
def test_budget_repairs_only_acknowledged_target_of_exact_wake(tmp_path, owner, clock, matching):
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock)
    store, service = agent.conversation_store, agent.scheduler_service
    with repo._mutation_scope() as (state, admission):
        state['runs'][claim.run_id]['delivery'] = {'mode': 'multi', 'targets': [
            {'target_kind': 'channel_binding', 'binding_id': 'synthetic-one'}, {'target_kind': 'local'}]}
        repo._write_store_unlocked(state, admission)
    wake = _cache(store, signal, sent=False)
    event = delivery_event_key(SimpleNamespace(wake_signal=signal.to_dict()), None)
    receipt = {'state': 'sent', 'external_sent': True, 'delivery_status': 'sent',
               'receipt_id': 'synthetic-ack', 'specs': ['synthetic-one'], 'local': False,
               'context': {'task_id': claim.run_id, 'thread_id': signal.thread_id,
                           'channel': 'feishu', 'target': 'oc_synthetic'},
               'frozen': {**wake.metadata['owner_delivery'], 'external_sent': True, 'receipt_id': 'synthetic-ack'}}
    repo.record_delivery_receipt(claim.run_id, 'synthetic-one', receipt, event_key=event if matching else 'b' * 64)
    clock[0] += 601
    service.finish(claim, status='done', response='已封存', delivery_status='pending', now=clock[0])
    row, = repo.history(job_id=job['job_id'])[0]
    assert row['delivery_status'] == ('sent' if matching else 'suppressed')
    assert '已封存' in row['response'] and '合成部分答复' not in row['response']
    scheduler = SimpleNamespace(store=store, scheduler_service=service, claim_ttl_seconds=300)
    assert runtime._claim_scheduler_wake(scheduler, wake, now=clock[0]).delivery_only is matching
    if not matching:
        assert store.wakes.pending_one(signal.wake_signal_id) is None
        return
    channels = FakeDeliveryService()
    worker = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    for _ in range(2):
        report = worker.redeliver_cached_wake(wake, channel='feishu', target='oc_synthetic', now=clock[0])
        assert report.delivery_status == 'sent' and report.wake_handled
    receipts = repo.delivery_receipts(claim.run_id, event_key=event)
    assert set(receipts) == {'synthetic-one'} and receipts['synthetic-one']['state'] == 'committed'
    assert not channels.adapter('feishu').sent_messages and not agent.delivery_service.sent
    assert sum(message.content == '合成部分答复' for message in store.messages.recent(signal.thread_id)) == 1
    assert store.tasks.load(claim.run_id).status == 'cancelled'


@pytest.mark.parametrize('sent', [True, False])
def test_expired_claim_preserves_cached_partial_and_transport_fact(tmp_path, owner, clock, sent):
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock)
    store, service = agent.conversation_store, agent.scheduler_service
    wake = _cache(store, signal, sent=sent)
    assert repo.release_run_claim(claim.run_id, claim.claim_id, now=clock[0])
    clock[0] += 601
    assert service.claim_wake(wake, now=clock[0]).status == 'stale'
    row, = repo.history(job_id=job['job_id'])[0]
    assert row['delivery_status'] == ('sent' if sent else 'suppressed')
    assert row['delivery_reason'] == ('canonical_pending' if sent else watchdog.RUN_BUDGET_CODE)
    assert row['cancel_reason'] == watchdog.RUN_BUDGET_CODE and '合成部分答复' in row['response']
    assert store.tasks.load(claim.run_id).status == 'cancelled'
    assert runtime._scheduled_delivery_pending(SimpleNamespace(store=store, scheduler_service=service), wake) is sent
    assert not agent.delivery_service.sent
