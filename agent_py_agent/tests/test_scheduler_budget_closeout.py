"""合成轮次：截止与交付、下一拍、合并窗口的边界。清理工位由测试显式推进。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.conversation import runtime, task_resources
from agent_py_agent.agent.conversation.background_delivery import (
    BackgroundDeliveryDependencies,
    flush_attention,
    record_background_response,
)
from agent_py_agent.agent.conversation.channels import DeliveryContext, ReplyEnvelope
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.scheduler import watchdog
from agent_py_agent.agent.scheduler.effect_scope import (
    SchedulerEffectRejected,
    run_scheduler_delivery,
)
from agent_py_agent.agent.scheduler.repository import (
    _pending_rounds_after,
    parse_scheduler_job,
)
from agent_py_agent.tests.test_scheduler_run_budget import (
    OWNERS,
    _case,
    _job_runs,
    _notices,
    _start,
)


@pytest.fixture
def clock(monkeypatch):
    wall = [float(int(time.time()))]
    monkeypatch.setattr(time, 'time', lambda: wall[0])
    return wall


@pytest.fixture(autouse=True)
def work(monkeypatch):
    queued = []

    def submit(fn, *args, **kwargs):
        queued.append(lambda: fn(*args, **kwargs))
        return SimpleNamespace(add_done_callback=lambda callback: None,
                               result=lambda **kw: pytest.fail('dispatch waited for cleanup'))

    def timeout(**kwargs):
        raise TimeoutError

    monkeypatch.setattr(interrupt, '_interrupt_cleanups',
                        lambda: SimpleNamespace(submit=lambda *args: SimpleNamespace(result=timeout)))
    monkeypatch.setattr(control_service, '_STOP_CLEANUPS', SimpleNamespace(submit=submit))
    return queued


@pytest.mark.parametrize('owner', OWNERS)
def test_budget_stop_and_archive_share_one_nonblocking_handoff(tmp_path, owner, clock, work, monkeypatch):
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock)
    service = agent.scheduler_service
    run = service.park_waiting(claim, now=clock[0])
    agent.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=clock[0])
    clock[0] = run['run_deadline_at']
    cleaned = []
    original = task_resources.cleanup_task_resources

    def cleanup(batch, **options):
        cleaned.append(batch)
        return original(batch, **options)

    monkeypatch.setattr(task_resources, 'cleanup_task_resources', cleanup)
    monkeypatch.setattr(interrupt, '_interrupt_cleanups', lambda: pytest.fail('transport callback pool used'))
    assert service.round_supervision._check(run, clock[0])
    terminal, = repo.history(job_id=job['job_id'])[0]
    assert terminal['status'] == 'unknown' and not terminal['cancel_cleanup_confirmed']
    assert service.cancellation_handler(terminal)['cleanup_confirmation_pending']
    service.enqueue_ready_runs(now=clock[0])
    later, = _job_runs(repo, job['job_id'])
    assert later['run_id'] != claim.run_id and not cleaned and len(work) == 1
    assert claim.run_id in repo.get_job(job['job_id'])['cancel_pending_run_ids']
    work.pop()()
    assert len(cleaned) == 1
    with monkeypatch.context() as active:
        active.setattr(interrupt, 'is_interruptible_registered', lambda name: True)
        assert service.cancellation_handler(terminal)['cleanup_confirmation_pending']
    assert service.cancellation_handler(terminal)['status'] == 'stopped'
    assert claim.run_id not in repo.get_job(job['job_id']).get('cancel_pending_run_ids', ())
    assert not work and len(cleaned) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_deadline_blocks_new_delivery_including_local_transcript(tmp_path, owner, clock):
    agent, repo, _, claim, signal = _start(tmp_path, owner, clock)
    store = agent.conversation_store
    thread = signal.thread_id
    context = DeliveryContext('internal' if owner == OWNERS[0] else 'feishu', thread, task_id=claim.run_id,
                              thread_id=thread, idempotency_key='synthetic')
    request = runtime.BackgroundRunRequest(thread_id=thread, task_id=claim.run_id, reason=signal.reason,
                                           wake_signal=signal.to_dict())
    dependencies = BackgroundDeliveryDependencies(agent, store, agent.delivery_service, lambda request: 'completed')
    before = store.messages.recent(thread)
    clock[0] = repo.get_active_run(claim.run_id)['run_deadline_at']
    commit = record_background_response(dependencies, request, context, '合成迟到答复', deliver=True,
        delivery_reason='completed', local_transcript_only=owner == OWNERS[0], route_supports_transcript=owner == OWNERS[0])
    assert commit.delivery_status == 'suppressed' and not commit.persisted
    assert store.messages.recent(thread) == before and not agent.delivery_service.sent
    with pytest.raises(SchedulerEffectRejected) as blocked:
        run_scheduler_delivery(agent, context, ReplyEnvelope(content='合成迟到答复'), lambda: pytest.fail('late send'))
    assert blocked.value.error_code == watchdog.RUN_BUDGET_CODE


@pytest.mark.parametrize('owner', OWNERS)
def test_late_completed_link_and_unsent_frozen_reply_cancel_together(tmp_path, owner, clock):
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock)
    store, service = agent.conversation_store, agent.scheduler_service
    scheduler = SimpleNamespace(store=store, scheduler_service=service, claim_ttl_seconds=300)
    store.tasks.update_status({'task_id': claim.run_id, 'status': 'completed', 'expected_status': 'active'})
    frozen = {'schema_version': 'wake-owner-delivery.v2', 'task_id': claim.run_id, 'reason': signal.reason,
              'content': '合成冻结答复', 'external_sent': False}
    store.wakes.cache_delivery(signal.wake_signal_id, frozen)
    clock[0] += 601
    service.finish(claim, status='done', response=frozen['content'], delivery_status='pending', now=clock[0])
    row, = repo.history(job_id=job['job_id'])[0]
    assert row['cancel_reason'] == watchdog.RUN_BUDGET_CODE and frozen['content'] in row['response']
    assert store.tasks.load(claim.run_id).status == 'cancelled'
    assert row['delivery_status'] == 'suppressed' and row['delivery_reason'] == watchdog.RUN_BUDGET_CODE
    assert not runtime._scheduled_delivery_pending(scheduler, signal)
    assert runtime._claim_scheduler_wake(scheduler, signal, now=clock[0]).stop
    assert store.wakes.pending_one(signal.wake_signal_id) is None
    context = DeliveryContext('internal', signal.thread_id, task_id=claim.run_id, idempotency_key='frozen')
    with pytest.raises(SchedulerEffectRejected) as blocked:
        run_scheduler_delivery(agent, context, ReplyEnvelope(content=frozen['content']),
                               lambda: pytest.fail('cancelled retry'), allow_terminal=True)
    assert blocked.value.error_code == watchdog.RUN_BUDGET_CODE
    flush_attention(agent, job['job_id'], now=clock[0])
    flush_attention(agent, job['job_id'], now=clock[0])
    notice, = _notices(agent, job)
    assert '时限' in notice and frozen['content'] not in notice


def test_successfully_settled_before_deadline_keeps_ordinary_delivery_retry(tmp_path, clock):
    agent, repo, job, claim, signal = _start(tmp_path, OWNERS[1], clock)
    service = agent.scheduler_service
    service.finish(claim, status='done', response='按时', delivery_status='pending', now=clock[0])
    clock[0] += 601
    ctx = DeliveryContext('feishu', 'synthetic', task_id=claim.run_id, idempotency_key='retry')
    assert run_scheduler_delivery(agent, ctx, ReplyEnvelope(content='按时'), lambda: 'ok', allow_terminal=True) == 'ok'


@pytest.mark.parametrize('owner', OWNERS)
def test_skip_job_delayed_after_reservation_never_reports_a_coalesced_window(tmp_path, owner, clock):
    agent, repo, job = _case(tmp_path, owner)
    service = agent.scheduler_service
    repo.update_job(job['job_id'], expected_version=job['version'],
                    patch={'policy': {'misfire': 'skip', 'run_timeout_seconds': 60}})
    clock[0] = repo.get_job(job['job_id'])['next_run_at'] + 1
    service.enqueue_ready_runs(now=clock[0])
    run, = _job_runs(repo, job['job_id'])
    clock[0] += 1200
    signal = next(w for w in agent.conversation_store.wakes.pending() if w.root_task_id == run['run_id'])
    claim = service.claim_wake(signal, now=clock[0]).claim
    repo.mark_run_running(claim.run_id, claim.claim_id, now=clock[0])
    clock[0] += 60
    service.finish(claim, status='done', response='合成迟到答复', now=clock[0])
    row, = repo.history(job_id=job['job_id'])[0]
    assert row['cancel_reason'] == watchdog.RUN_BUDGET_CODE
    saved = repo.get_job(job['job_id'])
    assert 'pending_rounds' not in saved
    assert 'pending_rounds' not in _pending_rounds_after(saved, {**row, 'misfire_policy': 'coalesce'})
    flush_attention(agent, job['job_id'], now=clock[0])
    notice, = _notices(agent, job)
    assert '时限' in notice and '合并漏检' not in notice


@pytest.mark.parametrize('kind', ['job', 'run'])
def test_pending_round_parsers_isolate_bad_records(tmp_path, clock, kind):
    _, repo, job, claim, _ = _start(tmp_path, OWNERS[1], clock, policy={'misfire': 'coalesce'})
    run = repo.get_active_run(claim.run_id)
    item = {'from_at': 1000., 'through_at': 1600., 'run_id': 'srun_' + 'a' * 32,
            'definition_generation': run['definition_generation']}

    def parse(pending):
        if kind == 'job':
            return parse_scheduler_job({**job, 'pending_rounds': pending}, repo.owner)
        return repo._parse_run({**run, 'pending_rounds': pending})

    def wrap(value):
        return {'': value} if kind == 'job' else value

    assert parse(wrap(item))[1] == ''
    malformed = [None, [], 8, 'wrong', wrap(None), wrap({}), wrap([]),
                 *(wrap({**item, key: bad}) for key, bad in (
                     ('from_at', False), ('from_at', -1), ('from_at', 1700), ('through_at', '1600'),
                     ('through_at', float('nan')), ('through_at', float('inf')), ('through_at', 10**400),
                     ('run_id', 'other'), ('run_id', 'srun_'), ('run_id', 8),
                     ('definition_generation', True), ('definition_generation', 0)))]
    if kind == 'job':
        malformed.extend([{1: item}, {'not a rule': item}])
    for pending in malformed:
        assert parse(pending) == (None, f'SCHEDULER_{kind.upper()}_INVALID'), pending
    assert parse(wrap(item))[1] == ''


def test_delivery_admission_rechecks_clock_inside_begin(tmp_path, clock, monkeypatch):
    agent, repo, _, claim, _ = _start(tmp_path, OWNERS[1], clock)
    ctx = DeliveryContext('feishu', 'synthetic', task_id=claim.run_id, idempotency_key='crossing')
    begin = repo.begin_event_effect

    def cross_deadline(*args, **kwargs):
        clock[0] += 600
        return begin(*args, **kwargs)

    monkeypatch.setattr(repo, 'begin_event_effect', cross_deadline)
    with pytest.raises(SchedulerEffectRejected) as blocked:
        run_scheduler_delivery(agent, ctx, ReplyEnvelope(content='合成临界答复'), lambda: pytest.fail('late admission'))
    assert blocked.value.error_code == watchdog.RUN_BUDGET_CODE


def test_prior_external_receipt_only_repairs_canonical_never_sends_again(tmp_path, clock):
    from agent_py_agent.agent.conversation import BackgroundMainAgentRuntime, FakeDeliveryService

    agent, repo, job, claim, signal = _start(tmp_path, OWNERS[1], clock)
    store, service = agent.conversation_store, agent.scheduler_service
    store.tasks.update_status({'task_id': claim.run_id, 'status': 'completed', 'expected_status': 'active'})
    wake = store.wakes.cache_delivery(signal.wake_signal_id, {
        'schema_version': 'wake-owner-delivery.v2', 'task_id': claim.run_id, 'reason': signal.reason,
        'content': '截止前已发送', 'external_sent': True, 'receipt_id': 'synthetic-sent'})
    clock[0] += 601
    service.finish(claim, status='done', response='截止前已发送', delivery_status='pending', now=clock[0])
    row, = repo.history(job_id=job['job_id'])[0]
    assert row['delivery_status'] == 'sent' and row['cancel_reason'] == watchdog.RUN_BUDGET_CODE
    assert runtime._scheduled_delivery_pending(SimpleNamespace(store=store, scheduler_service=service), wake)
    channels = FakeDeliveryService()
    worker = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    report = worker.redeliver_cached_wake(wake, channel='feishu', target='oc_synthetic', now=clock[0])
    assert report.delivery_status == 'sent' and not channels.adapter('feishu').sent_messages
    assert store.tasks.load(claim.run_id).status == 'cancelled'
