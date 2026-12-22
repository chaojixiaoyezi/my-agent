"""飞书模拟 HTTP 回执穿过持久宿主和实际调度入口；本机投递只认会话。"""
import json
import time
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.delivery import deliver_host_envelope
from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.conversation.runtime import ChannelMessageRuntime
from agent_py_agent.agent.delivery import (
    ChannelAdapterRegistry,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
)
from agent_py_agent.agent.delivery.registry import ChannelCapabilities
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.monitor_attention import (
    RecipientRejection,
    pending_attention_notices,
    rearm_notices,
    record_notice_results,
    retryable_notices,
)
from agent_py_agent.tests.test_schedule_attention_targets import _destinations, _enqueue, _flush
from agent_py_agent.tests.test_schedule_control import _agent, _job
from agent_py_agent.tests.test_scheduler_str3_review import _attention_wakes
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import _case


@pytest.fixture
def http(tmp_path, monkeypatch):
    transport = SimpleNamespace(status=400, code=230034, posts=[], delays=[], raw=None)

    def send(request, *, timeout):
        assert request.method == 'POST' and '/im/v1/messages?' in request.full_url
        body = json.loads(request.data)
        transport.posts.append((body['receive_id'], body['uuid']))
        if transport.status is None:
            raise TimeoutError
        payload = transport.raw or json.dumps({
            'code': transport.code, 'msg': 'synthetic invalid receive_id',
            'data': {} if transport.code else {'message_id': 'om_confirmed'},
        }).encode()
        if transport.status >= 400:
            raise HTTPError(request.full_url, transport.status, 'synthetic', {}, BytesIO(payload))
        response = BytesIO(payload)
        response.status = transport.status
        return response

    monkeypatch.setattr(feishu, 'open_authenticated_request', send)
    monkeypatch.setattr(feishu, 'time', SimpleNamespace(time=time.time, monotonic=time.monotonic,
                                                      sleep=transport.delays.append))
    adapter = feishu.FeishuAdapter({'feishu_session_lock_enabled': False})
    adapter._get_tenant_access_token = lambda: 'synthetic'
    registry = ChannelAdapterRegistry(delivery_state_root=tmp_path / 'host')
    registry.register_adapter('feishu', adapter, capabilities=ChannelCapabilities(
        proactive=True, provider_idempotency=True, component_receipts=True))
    transport.service = DeliveryService(registry)
    return transport


def _scan(agent, now, *, reset=True):
    service = agent.scheduler_service
    if reset:
        service._tick_progress._attention_scan_after = 0
    service._tick_progress._publish_pending_attention(
        service, dispatch.SchedulerTickPage(time.monotonic() + 30, 16), now=now)
    worker = BackgroundMainAgentScheduler({'runtime': SimpleNamespace(agent=agent), 'store': agent.conversation_store})
    for signal in _attention_wakes(agent.conversation_store):
        worker.tick_thread(signal.thread_id, now=now)


def _turn(agent, job, *, foreign=False):
    store = agent.conversation_store
    source = store.threads.require(job['source_thread_id'])
    binding = source.channel_bindings[0]
    ChannelMessageRuntime(runtime=SimpleNamespace(agent=agent), store=store).receive({
        'canonical_user_id': source.canonical_user_id, 'channel': binding.channel,
        'channel_user_id': 'ou_different' if foreign else binding.channel_user_id,
        'channel_conversation_id': binding.channel_conversation_id,
        'content': '合成消息', 'run_background': False})


def _queue(repo, job, event, now):
    if event == 'pickup':
        # 仅测试投递；延迟归因由独立的开工观察负责。
        row = {'notice_id': 'synthetic-pickup', 'event': 'pickup_delay', 'cause_key': 'interval_overrun',
               'generation': job.get('definition_generation', 1), 'text': '合成延迟提醒',
               'created_at': now, 'attempts': 0, 'status': 'pending'}
        repo.update_job_attention(job['job_id'], lambda current: {**current, 'attention': {'notices': [row]}}, now=now)
    else:
        _enqueue(repo, job, event, now)


@pytest.mark.parametrize(('status', 'code', 'event'), [
    (400, 230034, 'pickup'), (400, 230002, 'decision'), (400, 230013, 'uncertain'),
    (400, 230029, 'failure'), (200, 230034, 'recovered'),
    (400, 99992351, 'pickup'), (200, 99992361, 'failure'),
])
def test_one_post_then_hold_until_next_owner_turn(tmp_path, monkeypatch, http, status, code, event):
    agent, repo, job = _case(tmp_path, 'feishu-user')
    agent.delivery_service = http.service
    http.status, http.code = status, code
    now = time.time()
    key = job['job_id']
    health = SimpleNamespace(state='unhealthy')
    monkeypatch.setattr(agent.channel_registry, 'runtime_snapshot',
                        lambda: [SimpleNamespace(name='feishu', health=health, support='runtime_adapter')])
    _turn(agent, job)  # 已经发生、还没消费的旧请求不能解除随后出现的拒收。
    _queue(repo, job, event, now)
    _flush(agent, job, event, now)
    current = repo.get_job(key)
    notice, = current['attention']['notices']
    assert len(http.posts) == 1 and http.posts[0][0] == 'ou_st_user'
    assert notice['status'] == 'held' and notice['last_status'] == 'recipient_rejected'
    assert not notice.get('retry_at') and 'synthetic invalid' not in json.dumps(notice)
    assert not retryable_notices(current)
    assert not pending_attention_notices(rearm_notices(current, force=True), now=now+10**6)
    assert key not in repo._store_snapshot().get('health_due', {})
    assert not http.service._host_delivery_store.pending()
    _scan(agent, now + 1)
    health.state = 'healthy'
    _scan(agent, now + 61)
    _flush(agent, job, event, now + 10**6)
    _turn(agent, job, foreign=True)
    _scan(agent, now + 10**6 + 1)
    assert len(http.posts) == 1 and repo.get_job(key)['attention']['notices'] == [notice]
    http.status, http.code = 200, 0
    _turn(agent, job)
    _scan(agent, now + 10**6 + 2, reset=False)
    _flush(agent, job, event, now + 10**6 + 3)
    assert len(http.posts) == 2
    assert not repo.get_job(key)['attention']['notices']


# 独立于实现的官方数字对照；每个码从调度入口穿过真实宿主存储和模拟 HTTP。
_PERSONAL = (
    10004, 11101, 11105, 11225, 11236, 20008, 20010, 20021, 20023, 40007, 40051, 41012, 42006,
    99991675, 99992351, 99992352, 99992353, 99992359, 99992360, 99992361, 99992363, 99992364, 99992381,
)
_CHAT = (
    10002, 10029, 10030, 10034, 11213, 11231, 11237, 11242, 12011, 40010, 230018, 232009, 99992355, 99992356,
)
_DIRECT_DENIAL = (10010, 230038, 230053)


@pytest.mark.parametrize(('target', 'code'), [
    *(('ou_st_user', code) for code in _PERSONAL + _DIRECT_DENIAL),
    *(('oc_group', code) for code in _CHAT + _DIRECT_DENIAL),
])
def test_exact_recipient_code_holds_pickup_after_one_post(tmp_path, http, target, code):
    if target == 'oc_group':
        agent = _agent(tmp_path, group=target)
        repo, job = agent.scheduler_repository, _job(agent, 'ou_one', '合成群监控')
    else:
        agent, repo, job = _case(tmp_path, 'feishu-user')
    agent.delivery_service = http.service
    http.code = code
    now = time.time()
    _queue(repo, job, 'pickup', now)
    _flush(agent, job, 'pickup', now)
    current = repo.get_job(job['job_id'])
    notice, = current['attention']['notices']
    assert notice['status'] == 'held' and notice['last_status'] == 'recipient_rejected'
    assert not retryable_notices(current) and not http.service._host_delivery_store.pending()
    _flush(agent, job, 'pickup', now + 10**6)
    assert [recipient for recipient, _uuid in http.posts] == [target]


@pytest.mark.parametrize(('status', 'code', 'raw'), [
    (429, 230034, None), (503, 230034, None), (None, 230034, None),
    (401, 230034, None), (403, 99991672, None), (400, 230035, None),
    (400, 230006, None), (400, 230001, None), (400, '230034', None),
    (400, 230034, b'not-json'), (400, 230034, b'{"code":230034}' + b' ' * 65536),
    (429, 99992351, None), (503, 99992361, None), (400, 99992356, None),
    (400, 230027, None), (400, 99992500, None), (400, 230020, None), (400, 99992354, None),
])
def test_unproven_rejections_keep_bounded_backoff_and_original_uuid(tmp_path, http, status, code, raw):
    agent, repo, job = _case(tmp_path, 'feishu-user')
    agent.delivery_service = http.service
    http.status, http.code, http.raw = status, code, raw
    now = time.time()
    key = job['job_id']
    _enqueue(repo, job, 'failure', now)
    for delay in (60, 60, 120):
        before = len(http.posts)
        assert flush_attention(agent, key, now=now)
        row, = repo.get_job(key)['attention']['notices']
        assert row['status'] == 'pending' and row['retry_at'] == now + delay
        assert len(http.posts) - before == (3 if status in (429, 503, None) else 1)
        before = len(http.posts)
        assert flush_attention(agent, key, now=now+delay-1)
        assert len(http.posts) == before
        now += delay
    http.status, http.code, http.raw = 200, 0, None
    assert flush_attention(agent, key, now=now)
    assert not repo.get_job(key)['attention']['notices'] and len(set(http.posts)) == 1


@pytest.mark.parametrize(('status', 'code', 'raw', 'logged'), [
    (400, 99992351, None, 99992351), (200, 230053, None, 230053),
    (200, 230001, None, 230001), (429, 99992361, None, 99992361),
    (503, 230034, None, 230034), (None, None, None, None),
    (400, '99992351', None, None), (400, 99992351.0, None, None), (400, True, None, None),
    (400, None, b'{"code":0,"code":99992351}', None),
    (200, None, b'{"msg":"\xff","code":99992351}', None),
    (400, None, b'{"error":{"code":99992351}}', None),
    (400, None, b'{"code":99992351}' + b' ' * 16384, None),
    (400, None, b'not-json', None), (200, None, b'not-json', None),
    (400, 98765432, None, 98765432),
])
def test_each_failed_attempt_logs_only_numeric_facts(http, caplog, status, code, raw, logged):
    http.status, http.code, http.raw = status, code, raw
    context = DeliveryContext('feishu', 'ou_private', mode='proactive', idempotency_key='private-key',
                              hold_recipient_rejection=True)
    receipt = http.service.deliver(context, ReplyEnvelope('合成私信'))
    assert (receipt.error_code == 'CHANNEL_RECIPIENT_REJECTED') == (
        status in (200, 400) and logged in (99992351, 230053))
    expected = f'飞书 send_message 失败 http_status={status} provider_code={logged}'
    logs = [r.getMessage() for r in caplog.records if r.name == feishu.__name__]
    assert http.posts and logs == [expected] * len(http.posts)
    assert not any(value in caplog.text for value in (
        'synthetic', 'ou_private', 'private-key', '合成私信', 'open.feishu.cn', http.posts[0][1]))


@pytest.mark.parametrize(('target', 'code'), [
    ('oc_group', 99992351), ('oc_group', 99992364), ('ou_private', 232009), ('ou_private', 10034),
    ('ou_private', 40008), ('ou_private', 11102), ('ou_private', 99991672), ('ou_private', 11232),
    ('ou_private', 20022), ('ou_private', 230049), ('ou_private', 99992357), ('ou_private', 99992402),
])
def test_unrelated_or_ambiguous_code_never_discards_notice(http, target, code):
    http.code = code
    context = DeliveryContext('feishu', target, mode='proactive', idempotency_key='pending',
                              hold_recipient_rejection=True)
    receipt = http.service.deliver(context, ReplyEnvelope('合成提醒'))
    assert receipt.error_code != 'CHANNEL_RECIPIENT_REJECTED'
    assert len(http.posts) == 1 and http.service._host_delivery_store.pending()


@pytest.mark.parametrize('event', ['failure', 'decision'])
def test_rearm_after_verified_route_change_not_job_edit(tmp_path, http, event):
    agent, repo, job = _case(tmp_path, 'feishu-user')
    agent.delivery_service = http.service
    _, target, spec = _destinations(agent, job)
    now = time.time()
    key = job['job_id']
    _enqueue(repo, job, event, now)
    _flush(agent, job, event, now)
    first = repo.get_job(key)
    assert len(http.posts) == 1 and first['attention']['notices'][0]['status'] == 'held'
    repo.update_job(key, patch={'name': '合成改名'}, expected_version=first['version'])
    _scan(agent, now+120)
    _flush(agent, job, event, now+121)
    assert len(http.posts) == 1
    repo.update_job(key, patch={'delivery': {'mode': 'bound', 'targets': [spec]}},
                    expected_version=repo.get_job(key)['version'])
    _scan(agent, now+122)
    _flush(agent, job, event, now+123)
    assert len(http.posts) == 1 and not repo.get_job(key)['attention']['notices']
    assert agent.conversation_store.messages.recent(target.thread_id)


@pytest.mark.parametrize('event', ['failure', 'decision'])
def test_sibling_local_receipt_survives_rejection_and_recovery(tmp_path, http, event):
    agent, repo, job = _case(tmp_path, 'feishu-user')
    agent.delivery_service = http.service
    _, target, spec = _destinations(agent, job)
    key = job['job_id']
    now = time.time()
    job = repo.update_job(key, patch={'delivery': {'mode': 'multi', 'targets': [spec], 'include_origin': True}},
                          expected_version=job['version'])
    _enqueue(repo, job, event, now)
    _flush(agent, job, event, now)
    _flush(agent, job, event, now+120)
    row, = repo.get_job(key)['attention']['notices']
    assert sorted(v['status'] for v in row['route_receipts'].values()) == ['held', 'sent']
    assert row['status'] == 'held' and len(http.posts) == 1
    http.status, http.code = 200, 0
    _turn(agent, job)
    _scan(agent, now+121)
    _flush(agent, job, event, now+122)
    assert len(http.posts) == 2 and not repo.get_job(key)['attention']['notices']
    assert len(agent.conversation_store.messages.recent(target.thread_id)) == 1


def test_local_main_stays_on_transcript(tmp_path, http):
    agent, repo, job = _case(tmp_path, 'tui-local-main')
    agent.delivery_service = http.service
    now = time.time()
    _enqueue(repo, job, 'failure', now)
    _scan(agent, now)
    assert flush_attention(agent, job['job_id'], now=now+60)
    assert not http.posts and not repo.get_job(job['job_id'])['attention']['notices']
    assert agent.conversation_store.messages.recent(job['source_thread_id'])


def test_durable_rejection_replays_only_exact_reason_and_target(http):
    context = DeliveryContext('feishu', 'ou_receiver', mode='proactive', idempotency_key='synthetic-notice',
                              hold_recipient_rejection=True)
    envelope = ReplyEnvelope('**合成消息**' * 1800)
    receipt = http.service.deliver(context, envelope)
    assert receipt.delivery_status == 'failed' and receipt.error_code == 'CHANNEL_RECIPIENT_REJECTED'
    assert (receipt.effect_outcome, receipt.provider_code) == ('not_started', 230034)
    stored = http.service._host_delivery_store.terminal_receipt('host-delivery:synthetic-notice')
    assert stored['disposition'] == 'discarded' and stored['reason'] == receipt.error_code
    assert 'synthetic invalid' not in json.dumps(stored)
    assert http.service.deliver(context, envelope).error_code == receipt.error_code
    other = DeliveryContext('feishu', 'ou_other', mode='proactive', idempotency_key='synthetic-notice',
                              hold_recipient_rejection=True)
    assert http.service.deliver(other, envelope).delivery_status == 'unknown'
    unrelated = SimpleNamespace(terminal_receipt=lambda _: {**stored, 'reason': 'different_discard'})
    assert deliver_host_envelope(http.service, unrelated, context, envelope).delivery_status == 'unknown'
    assert len(http.posts) == 1


def test_mixed_hold_does_not_cancel_retry_or_replay_sent_route():
    row = {'notice_id': 'one', 'event': 'first_failure', 'cause_key': 'synthetic',
           'status': 'pending', 'attempts': 0, 'created_at': 100}
    job = {'attention': {'notices': [row]}}
    outcome = {'blocked': RecipientRejection('destination', 'binding', 12), 'ok': 'sent', 'retry': 'failed'}
    failed = record_notice_results(job, {'one': outcome}, now=100)
    item, = failed['attention']['notices']
    assert item['status'] == 'pending' and item['retry_at'] == 160
    reconnected = rearm_notices(failed, force=True)
    routes = reconnected['attention']['notices'][0]['route_receipts']
    assert routes['blocked']['status'] == 'held' and routes['ok'] == {'status': 'sent'}
    assert routes['retry']['status'] == 'pending' and routes['retry']['retry_at'] == 0
    done = record_notice_results(reconnected, {'one': {'blocked': None, 'ok': None, 'retry': 'sent'}}, now=102)
    assert done['attention']['notices'][0]['status'] == 'held' and not retryable_notices(done)
    assert record_notice_results(done, {'one': 'unknown'}, now=103) == done


# 3dafdb353：普通私聊若已确证拒收且未开始，同键重入保留原事实，不因通道恢复而再发。
def test_unrelated_proactive_delivery_does_not_resend_a_confirmed_rejection(http):
    context = DeliveryContext('feishu', 'ou_receiver', mode='proactive', idempotency_key='unrelated')
    envelope = ReplyEnvelope('合成普通消息')
    assert http.service.deliver(context, envelope).delivery_status == 'failed'
    assert http.service._host_delivery_store.terminal_receipt('host-delivery:unrelated') is None
    assert len(http.posts) == 1
    http.status, http.code = 200, 0
    replay = http.service.deliver(context, envelope)
    assert replay.delivery_status == 'unknown'
    assert any(item.get('phase') == 'recipient_rejected' and item.get('effect_outcome') == 'not_started'
               for item in replay.component_receipts)
    assert len(http.posts) == 1
