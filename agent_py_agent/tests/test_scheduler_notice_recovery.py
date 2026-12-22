"""断线、重连与重新发言只恢复提醒，不重新执行轮次。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.conversation.runtime import ChannelMessageRuntime
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.monitor_attention import (
    queue_monitor_change,
    queue_wake_read_decision,
    record_notice_results,
)
from agent_py_agent.tests.test_schedule_attention_targets import _destinations, _enqueue, _flush
from agent_py_agent.tests.test_scheduler_str3_review import _attention_wakes
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('event', ['failure', 'decision'])
def test_retry_outlives_five_failures_and_preserves_sent_receipt(tmp_path, owner, event):
    agent, repo, job = _case(tmp_path, owner)
    _, target, spec = _destinations(agent, job)
    job = repo.update_job(job['job_id'], patch={'delivery': {'mode': 'multi', 'targets': [spec],
                                                             'include_origin': True}}, expected_version=job['version'])
    _enqueue(repo, job, event, 100)
    attempts = []
    def deliver(context, envelope):
        attempts.append((context.thread_id, context.idempotency_key))
        failed = context.thread_id == target.thread_id and len(attempts) <= 14
        return SimpleNamespace(delivery_status='failed' if failed else 'sent')

    agent.delivery_service.deliver = deliver
    now = 100
    delays = []
    for _ in range(13):
        _flush(agent, job, event, now)
        notice, = repo.get_job(job['job_id'])['attention']['notices']
        assert notice['status'] == 'pending'
        delays.append(notice['retry_at'] - now)
        now = notice['retry_at']
        count = len(attempts)
        _flush(agent, job, event, now - 1)
        assert len(attempts) == count
    assert delays == sorted(delays) and 0 < delays[0] < delays[-1] == delays[-2] <= 7200
    _flush(agent, job, event, now)
    assert not repo.get_job(job['job_id'])['attention']['notices']
    assert len(attempts) == 15 and len(set(attempts)) == 2


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('edge', ['turn', 'reconnect'])
def test_activity_wakes_backoff_before_due_once(tmp_path, owner, edge, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    store = agent.conversation_store
    _, _, spec = _destinations(agent, job)
    job = repo.update_job(job['job_id'], patch={'delivery': {'mode': 'bound', 'targets': [spec]}},
                          expected_version=job['version'])
    now = time.time()
    _enqueue(repo, job, 'failure', now)
    success = 'sent'
    agent.delivery_service.status = 'failed'
    assert flush_attention(agent, job['job_id'], now=now)
    first, = agent.delivery_service.sent
    agent.delivery_service.sent.clear()
    agent.delivery_service.status = success
    service = agent.scheduler_service
    worker = BackgroundMainAgentScheduler({'runtime': SimpleNamespace(agent=agent), 'store': store})
    health = SimpleNamespace(state='unhealthy')
    monkeypatch.setattr(agent.channel_registry, 'runtime_snapshot',
                        lambda: [SimpleNamespace(name='feishu', health=health, support='runtime_adapter')])
    clock = [time.monotonic()]
    monkeypatch.setattr(dispatch, 'time', SimpleNamespace(time=lambda: now + 1, monotonic=lambda: clock[0]))

    def scan():
        service._tick_progress._publish_pending_attention(service, dispatch.SchedulerTickPage(clock[0]+30, 16))
        for signal in _attention_wakes(store):
            worker.tick_thread(signal.thread_id, now=now+1)

    scan()
    assert not agent.delivery_service.sent
    if edge == 'turn':
        source = store.threads.require(job['source_thread_id'])
        binding = source.channel_bindings[0]
        ChannelMessageRuntime(runtime=worker.runtime, store=store).receive({
            'canonical_user_id': source.canonical_user_id, 'channel': binding.channel,
            'channel_user_id': binding.channel_user_id, 'channel_conversation_id': binding.channel_conversation_id,
            'content': '继续', 'run_background': False})
    else:
        health.state = 'healthy'
        clock[0] += 31
    scan()
    scan()
    assert agent.delivery_service.sent == [first]
    assert not repo.get_job(job['job_id'])['attention']['notices']


@pytest.mark.parametrize('owner', OWNERS)
def test_legacy_no_route_is_retryable(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    _enqueue(repo, job, 'uncertain', 100)
    def upgrade(current):
        notice, = current['attention']['notices']
        failed = record_notice_results(current, {notice['notice_id']: 'no_route'}, now=100)
        row, = failed['attention']['notices']
        assert (row['status'], row['attempts']) == ('pending', 1)
        row.update(status='undelivered', attempts=5)
        return failed
    repo.update_job_attention(job['job_id'], upgrade, now=100)
    assert flush_attention(agent, job['job_id'], now=1000)
    assert len(agent.delivery_service.sent) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_upgrade_merges_stale_notices_before_replay(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    key = job['job_id']
    now = time.time()
    cutoff = now - 7 * 86400
    _enqueue(repo, job, 'failure', cutoff - 1)

    def upgrade(current):
        current = queue_monitor_change(current, 1, '旧修改', '检查', cutoff - 10)
        current = queue_monitor_change(current, 2, '新修改', '检查', cutoff)
        current = queue_monitor_change(current, 3, '仍在重试', '检查', cutoff - 20)
        old, other, recent, pending = current['attention']['notices']
        for item in (old, other, recent):
            item.update(status='undelivered', attempts=5)
        other.update(retry_at=now)
        recent.update(retry_at=now, route_receipts={'past': {'status': 'sent'}})
        pending.update(retry_at=now, attempts=6)
        return current

    repo.update_job_attention(key, upgrade, now=now)
    # 在升级扫描前也可能有旧唤醒或轮次收口直接触发投递。
    assert flush_attention(agent, key, now=now - 0.5)
    service = agent.scheduler_service
    service._tick_progress._publish_pending_attention(service, dispatch.SchedulerTickPage(time.monotonic()+30, 16), now=now)
    notices = repo.get_job(key)['attention']['notices']
    assert not agent.delivery_service.sent, (agent.delivery_service.sent, [n['notice_id'] for n in notices])
    assert [item['event'] for item in notices] == ['monitor_changed', 'monitor_changed', 'notice_overflow']
    recent, pending, summary = notices
    assert recent['notice_id'] == 'change-2' and recent['status'] == 'pending'
    assert recent['route_receipts']['past'] == {'status': 'sent'}
    assert pending['notice_id'] == 'change-3' and pending['attempts'] == 6
    assert summary['merged_count'] == 2
    assert flush_attention(agent, key, now=now)
    assert flush_attention(agent, key, now=now+1)
    assert len(agent.delivery_service.sent) == 3 and not repo.get_job(key)['attention']['notices']


@pytest.mark.parametrize('owner', OWNERS)
def test_outage_backlog_bounded(tmp_path, owner):
    _, _, job = _case(tmp_path, owner)
    for index in range(1, 101):
        job = queue_monitor_change(job, index, '修改', '检查', index)
        job = queue_wake_read_decision(job, {'run_id': f'srun_{index}'}, index)
    notices = job['attention']['notices']
    summary, = [row for row in notices if row['event'] == 'notice_overflow']
    assert len(notices) <= 32 and '合并' in summary['text']
    assert summary['merged_count'] + len(notices) - 1 == 200
    assert any('srun_100' in row['text'] for row in notices)


@pytest.mark.parametrize('owner', OWNERS)
def test_rotating_decision_routes_retires_stale_frozen_batches(tmp_path, owner):
    _, repo, job = _case(tmp_path, owner)
    _enqueue(repo, job, 'decision', 100)
    key = job['job_id']
    notice, = repo.get_job(key)['attention']['notices']
    members = {key: [notice['notice_id']]}
    for index in range(4):
        route = f'route-{index}'
        now = 100 + index * 120
        frozen = repo.freeze_owner_notice(route, members, now)
        assert frozen and frozen['members'] == members
        repo.record_owner_notice_results(frozen, 'failed', now, member_routes={key: (route,)})
    snapshot = repo._store_snapshot()
    assert set(snapshot['health_dispatch']['routes']) == {route}
    current, = snapshot['jobs'][key]['attention']['notices']
    assert set(current['route_receipts']) == {route}
    assert current['status'] == 'pending'


@pytest.mark.parametrize('owner', OWNERS)
def test_decision_retires_lost_target_when_primary_already_received(tmp_path, owner):
    from agent_py_agent.agent.scheduler.delivery_policy import available_delivery_targets

    agent, repo, job = _case(tmp_path, owner)
    primary, target, spec = _destinations(agent, job)
    store, home = agent.conversation_store, agent.home_paths
    if owner == 'tui-local-main':
        primary = store.threads.get_or_create({'channel': 'chat', 'channel_conversation_id': 'default',
            'channel_user_id': 'local-agent', 'canonical_user_id': 'local-agent', 'owner_id': home.owner_id,
            'owner_home': str(home.owner_home_dir)})
    key = job['job_id']
    main_id = next(r['binding_id'] for r in available_delivery_targets(agent) if r['thread_id'] == primary.thread_id)
    targets = [spec, {'target_kind': 'channel_binding', 'binding_id': main_id}]
    job = repo.update_job(key, patch={'delivery': {'mode': 'multi', 'targets': targets}}, expected_version=job['version'])
    _enqueue(repo, job, 'decision', 100)
    sent = []

    def deliver(context, envelope):
        sent.append(context.thread_id)
        return SimpleNamespace(delivery_status='sent' if context.thread_id == primary.thread_id else 'failed')

    agent.delivery_service.deliver = deliver
    _flush(agent, job, 'decision', 100)
    assert sorted(sent) == sorted([primary.thread_id, target.thread_id])
    assert repo.get_job(key)['attention']['notices']
    store.storage.thread_path(target.thread_id).unlink()
    _flush(agent, job, 'decision', 161)
    assert len(sent) == 2
    snapshot = repo._store_snapshot()
    assert not snapshot['jobs'][key]['attention']['notices']
    assert key not in snapshot.get('health_due', {})
    assert not snapshot.get('health_dispatch')
