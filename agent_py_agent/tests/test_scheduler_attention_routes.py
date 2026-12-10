"""决定只在同一个来源目的地聚合，单路线退避不会阻塞其他目的地。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.schedule import compute_next_run
from agent_py_agent.agent.scheduler.watchdog import due_entries
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _case, _tick


def _second(agent, job, *, same_thread=False):
    store = agent.conversation_store
    thread = job['thread_id'] if same_thread else store.threads.get_or_create({'canonical_user_id':'delivery-route',
        'channel':'feishu', 'channel_user_id':'ou_route', 'channel_conversation_id':'oc_route'}).thread_id
    return agent.scheduler_repository.create_job(SchedulerJobCreateRequest(name='第二路线监控', prompt='检查',
        thread_id=thread, creator=job['creator'], schedule=job['schedule']))[0]


def _pending(repo, job, now):
    row = {'status':'unknown', 'trigger':'due', 'error_code':'SCHEDULER_RUN_OUTCOME_UNKNOWN',
        'run_id':'round-'+job['job_id'], 'cancel_initiated_by':'system', 'cancel_reason':'SCHEDULER_OUTPUT_STALLED'}
    repo.update_job_attention(job['job_id'], lambda current: apply_attention(current, row, now=now), now=now)


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('lost_thread', [False, True])
def test_owner_decisions_respect_destination_and_survive_missing_member(tmp_path, owner, lost_thread):
    agent, repo, first = _case(tmp_path, owner)
    second = _second(agent, first)
    now = time.time()
    for job in (first, second):
        _pending(repo, job, now)
    # 接收端只记录路由与合成的测试标识，不连接外部适配器。
    deliveries = []
    def receive(context, envelope):
        deliveries.append((context.channel, context.target, context.thread_id, envelope.content))
        return SimpleNamespace(delivery_status='sent')
    agent.delivery_service.deliver = receive
    jobs = {j['job_id']: j for j in (first, second)}
    keys = list(repo._store_snapshot(readonly=True, include_clock=False)['health_due'])
    if lost_thread:
        missing, healthy = (jobs[k] for k in keys)
        agent.conversation_store.storage.thread_path(missing['thread_id']).unlink()
    agent.scheduler_service.round_supervision._flush(now)
    if lost_thread:
        assert any(healthy['name'] in body for *_, body in deliveries)
        assert all(missing['name'] not in body for *_, body in deliveries)
    elif owner == 'feishu-user':
        assert len(deliveries) == 1 and deliveries[0][:2] == ('feishu','ou_st_user')
        assert all(j['name'] in deliveries[0][3] for j in (first, second))
    else:
        assert len(deliveries) == 2
        for _, _, thread, body in deliveries:
            assert {j['name'] for j in (first, second) if j['name'] in body} == {
                j['name'] for j in (first, second) if j['thread_id'] == thread}


@pytest.mark.parametrize('owner', OWNERS)
def test_route_backoff_defers_new_member_without_duplicate_freezes(tmp_path, owner):
    agent, repo, first = _case(tmp_path, owner)
    second = _second(agent, first, same_thread=True)
    now = time.time()
    attempts = []
    def unreachable(context, envelope):
        attempts.append(context.idempotency_key)
        return SimpleNamespace(delivery_status='failed')
    agent.delivery_service.deliver = unreachable
    _pending(repo, first, now)
    supervisor = agent.scheduler_service.round_supervision
    supervisor._flush(now)
    first_notice, = repo.get_job(first['job_id'])['attention']['notices']
    when = first_notice['retry_at']
    assert when > now+1 and len(attempts) == 1
    _pending(repo, second, now+1)
    supervisor._flush(now+1)
    entries = due_entries(repo._store_snapshot(readonly=True, include_clock=False), compute_next_run)
    assert all(t >= when for t, kind, _ in entries if kind == 'attention')
    _tick(agent, now+2, steps=3)
    assert len(attempts) == 1
    received = []
    def delivered(context, envelope):
        received.append((context.idempotency_key, envelope.content))
        return SimpleNamespace(delivery_status='sent')
    agent.delivery_service.deliver = delivered
    _tick(agent, when+1, steps=7)
    assert any(key == attempts[0] for key, _ in received)
    assert sum(second['name'] in text for _, text in received) == 1


def test_deleted_notification_takeover_thread_only_defers_its_own_monitor(tmp_path):
    from agent_py_agent.agent.scheduler.control import takeover_notifications
    from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case

    agent, _, private, first, actor, _ = local_case(tmp_path)
    repo = agent.scheduler_repository
    takeover_notifications(agent, repo, first['job_id'], first['version'], actor)
    healthy = _second(agent, first, same_thread=True)
    now = time.time()
    _pending(repo, first, now)
    _pending(repo, healthy, now)
    agent.conversation_store.storage.thread_path(private.thread_id).unlink()
    sent = []
    def deliver(context, envelope):
        sent.append((context.thread_id, envelope.content))
        return SimpleNamespace(delivery_status='sent')
    agent.delivery_service = SimpleNamespace(deliver=deliver)
    agent.scheduler_service.round_supervision._flush(now)
    (thread, text), = sent
    assert thread == healthy['thread_id'] and healthy['name'] in text and first['name'] not in text
    notice, = repo.get_job(first['job_id'])['attention']['notices']
    assert notice['retry_at'] > now
