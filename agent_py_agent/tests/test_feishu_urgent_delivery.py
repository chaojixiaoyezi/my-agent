"""消息送达后的加急：先消息后加急、每种方式最多调用一次；进程在任何一步被杀、重来、并发续收都不重复打扰，也不重发消息。"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_py_agent
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, deliver_host_envelope
from agent_py_agent.agent.conversation.channels import ChannelAttachment, UrgentOutcome
from agent_py_agent.agent.delivery import (
    ChannelAdapterRegistry,
    ChannelCapabilities,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
    build_default_channel_registry,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
)
from agent_py_agent.tests._fake_feishu import fake_feishu
from agent_py_agent.tests.kept_helpers import kept_json, put_kept

TO_ZHANG = DeliveryContext('feishu', 'ou_zhang', idempotency_key='alarm-1')
ALARM = ReplyEnvelope('磁盘快满了', urgent=('phone', 'app'))
OK = tuple(UrgentOutcome(kind, 'confirmed') for kind in ('app', 'phone'))


@pytest.fixture
def feishu(monkeypatch):
    with fake_feishu(monkeypatch) as service:
        yield service


def _service(home):
    return DeliveryService(build_default_channel_registry(
        AgentConfig(my_agent_home=str(home), feishu_app_id='cli_agent', feishu_app_secret='agent-secret')))


def _record(service, key='alarm-1'):
    return service._host_delivery_store.terminal_receipt('host-delivery:' + key)


def _sent_messages(feishu):
    return [call.body['uuid'] for call in feishu.of('send', 'reply')]


def test_a_direct_message_is_sent_first_and_then_rings_its_recipient_from_light_to_heavy(tmp_path, feishu):
    service = _service(tmp_path)
    receipt = service.deliver(TO_ZHANG, ReplyEnvelope('甲' * 8_100 + '\n乙', urgent=('phone', 'sms', 'app')))

    assert receipt.delivery_status == 'sent'
    assert receipt.urgent == tuple(UrgentOutcome(kind, 'confirmed') for kind in ('app', 'sms', 'phone'))
    # 长消息分成多条，只对承载正文开头的第一条加急。
    assert [call.endpoint for call in feishu.calls] == ['auth', 'send', 'send', 'urgent_app', 'urgent_sms', 'urgent_phone']
    assert feishu.rings() == [('cli_agent', 'om_1', kind, 'open_id', ('ou_zhang',)) for kind in ('app', 'sms', 'phone')]


def test_the_same_delivery_again_returns_the_stored_outcomes_and_rings_nobody(tmp_path, feishu):
    feishu.script = {'urgent_phone': [(400, {'code': 230024, 'msg': 'quota'})]}
    first = _service(tmp_path).deliver(TO_ZHANG, ALARM)
    calls = len(feishu.calls)
    again = _service(tmp_path).deliver(TO_ZHANG, ReplyEnvelope(ALARM.content, urgent=('app', 'phone')))

    assert first.urgent == again.urgent == (
        UrgentOutcome('app', 'confirmed'), UrgentOutcome('phone', 'rejected', 230024, '公司的加急额度用完了'))
    assert (first.delivery_status, again.delivery_status) == ('sent', 'sent')
    assert len(feishu.calls) == calls


def test_the_owners_storage_cleanup_never_forgets_that_somebody_was_rung(tmp_path, feishu):
    first = _service(tmp_path).deliver(TO_ZHANG, ALARM)
    owner = ensure_my_agent_home(tmp_path)
    home = SimpleNamespace(owner_home_dir=owner.owner_home_dir, owner_data_dir=owner.owner_data_dir, owner_id=owner.owner_id)
    records = _service(tmp_path)._host_delivery_store.root
    assert records == Path(owner.owner_data_dir) / 'channel-delivery'
    cursor, later = {}, time.time() + 400 * 86_400
    for _pass in range(8):
        cursor = resolve_storage_lane('outbox_delivery')(StorageLaneRequest('outbox_delivery', home, later, cursor,
            StorageLaneBudget(64, 8 * 1024 * 1024, time.monotonic() + 5), False, False, None, None))['cursor']
    assert cursor['count_complete'] is True

    calls = len(feishu.calls)
    assert _service(tmp_path).deliver(TO_ZHANG, ALARM).urgent == first.urgent == OK and len(feishu.calls) == calls


@pytest.mark.parametrize('answer,status', [((400, {'code': 230027}), 'rejected'), (lambda call: None, 'unknown')])
def test_a_refused_or_unanswered_urgent_call_leaves_the_message_record_exactly_as_without_urgent(tmp_path, feishu, answer, status):
    feishu.script = {'urgent_app': [answer]}
    service = _service(tmp_path)
    plain = service.deliver(DeliveryContext('feishu', 'ou_zhang', idempotency_key='plain'), ReplyEnvelope('磁盘快满了'))
    alarm = service.deliver(TO_ZHANG, ReplyEnvelope('磁盘快满了', urgent=('app',)))

    assert plain.urgent == () and [row.status for row in alarm.urgent] == [status]
    for receipt, record in ((plain, _record(service, 'plain')), (alarm, _record(service))):
        assert (receipt.delivery_status, receipt.error_code, record['disposition']) == ('sent', '', 'sent')
        assert [(row['component_id'], row['phase'], row['effect_outcome']) for row in record['component_receipts']] == [
            ('text:0', 'send_confirmed', 'confirmed')]
    assert set(_record(service)) - set(_record(service, 'plain')) == {'urgent'}
    assert not service._host_delivery_store.pending()


def test_a_group_message_rings_only_the_named_people_and_nobody_when_none_is_named(tmp_path, feishu):
    service = _service(tmp_path)
    group = DeliveryContext('feishu', 'oc_duty', idempotency_key='group-1')
    named = service.deliver(group, ReplyEnvelope('告警', urgent=('app',), urgent_people=('ou_b', 'ou_a', 'ou_b')))
    assert named.urgent == (UrgentOutcome('app', 'confirmed'),)
    assert feishu.rings() == [('cli_agent', 'om_1', 'app', 'open_id', ('ou_b', 'ou_a'))]

    unnamed = service.deliver(DeliveryContext('feishu', 'oc_duty', idempotency_key='group-2'), ReplyEnvelope('告警', urgent=('phone',)))
    assert unnamed.delivery_status == 'sent' and len(feishu.rings()) == 1
    assert unnamed.urgent == (UrgentOutcome('phone', 'rejected', reason='群消息要说明加急谁；这次没有指定人，所以没有加急'),)


def test_a_message_with_only_a_file_rings_on_the_file_message(tmp_path, feishu):
    service = _service(tmp_path)
    path = tmp_path / 'report.bin'
    path.write_bytes(b'data')
    file = ChannelAttachment('a1', str(path), path.name, sha256=hashlib.sha256(b'data').hexdigest(), size_bytes=4, owner_root=str(tmp_path))
    receipt = service.deliver(TO_ZHANG, ReplyEnvelope(attachments=(file,), urgent=('app',)))
    assert receipt.delivery_status == 'sent' and receipt.urgent == (UrgentOutcome('app', 'confirmed'),)
    assert [call.endpoint for call in feishu.calls] == ['auth', 'files', 'send', 'urgent_app']


@pytest.mark.parametrize('answer', [(400, {'code': 230013}), (200, {'code': 230099})])
def test_a_message_that_did_not_go_out_is_never_made_urgent(tmp_path, feishu, answer):
    feishu.script = {'send': [answer] * 2}
    receipt = _service(tmp_path).deliver(TO_ZHANG, ALARM)
    assert receipt.delivery_status == 'failed' and not feishu.rings()
    assert receipt.urgent == tuple(UrgentOutcome(kind, 'not_sent', reason='消息没有确认送达，所以没有加急') for kind in ('app', 'phone'))


def test_a_message_refused_before_any_call_says_not_sent_for_every_kind(tmp_path, feishu):
    receipt = _service(tmp_path).deliver(DeliveryContext('feishu', 'on_other_app', idempotency_key='x'), ALARM)
    assert receipt.delivery_status == 'rejected' and [row.status for row in receipt.urgent] == ['not_sent', 'not_sent']
    assert not feishu.calls


def test_a_channel_without_urgent_still_delivers_and_says_unsupported():
    class Mail:
        sent = []

        def send_message(self, target, message):
            self.sent.append((target, message.content))
            return True

    registry = ChannelAdapterRegistry()
    registry.register_adapter('mail', Mail(), capabilities=ChannelCapabilities(reply=False, proactive=True))
    receipt = DeliveryService(registry).deliver(DeliveryContext('mail', 'user'), ALARM)
    assert receipt.delivery_status == 'sent' and Mail.sent == [('user', '磁盘快满了')]
    assert receipt.urgent == tuple(UrgentOutcome(kind, 'unsupported', reason='这个聊天通道不支持加急') for kind in ('app', 'phone'))


def test_a_kind_nobody_knows_is_reported_and_the_known_ones_still_ring(tmp_path, feishu):
    receipt = _service(tmp_path).deliver(TO_ZHANG, ReplyEnvelope('告警', urgent=('pager', 'app')))
    assert [(row.kind, row.status) for row in receipt.urgent] == [('app', 'confirmed'), ('pager', 'unsupported')]


def test_the_payload_identity_of_messages_without_urgent_is_the_one_of_the_running_version(tmp_path, feishu):
    service = _service(tmp_path)
    service.deliver(TO_ZHANG, ReplyEnvelope('磁盘快满了', evidence_refs=('ref-1',)))
    # 运行中版本的算法，逐字节照抄；算法变了旧记录就对不上，会把已发的消息当成别的消息。
    old = json.dumps({'content': '磁盘快满了', 'format': 'markdown', 'attachments': [], 'evidence_refs': ('ref-1',)},
                     sort_keys=True, ensure_ascii=False)
    assert _record(service)['payload_sha256'] == hashlib.sha256(old.encode()).hexdigest()

    # 同一个键换了加急方式就不是同一件事：不重发消息，也不补打。
    for other in (ALARM, ReplyEnvelope('磁盘快满了', evidence_refs=('ref-1',), urgent=('app',))):
        assert service.deliver(TO_ZHANG, other).delivery_status == 'unknown'
    assert len(_sent_messages(feishu)) == 1 and not feishu.rings()


def test_stored_outcomes_are_told_even_when_the_bot_is_no_longer_configured(tmp_path, feishu):
    first = _service(tmp_path).deliver(TO_ZHANG, ReplyEnvelope('告警', urgent=('app',)))
    without = DeliveryService(build_default_channel_registry(AgentConfig(my_agent_home=str(tmp_path))))
    store = without._host_delivery_store
    again = deliver_host_envelope(without, store, TO_ZHANG, ReplyEnvelope('告警', urgent=('app',)))
    assert again.delivery_status == 'sent' and again.urgent == first.urgent == (UrgentOutcome('app', 'confirmed'),)

    # 已发但上次没来得及加急，而现在凭据读不到：照实说没有加急，不影响消息已送达。
    path = store._sent_path('host-delivery:alarm-1')
    stored = kept_json(path)
    del stored['urgent']
    put_kept(path, stored)
    late = deliver_host_envelope(without, store, TO_ZHANG, ReplyEnvelope('告警', urgent=('app',)))
    assert late.delivery_status == 'sent' and len(feishu.rings()) == 1
    assert late.urgent == (UrgentOutcome('app', 'rejected', reason='机器人的凭据现在读不到，所以没有加急'),)


def test_when_the_record_cannot_be_written_first_nobody_is_rung(tmp_path, feishu, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(28, 'No space left on device')

    service = _service(tmp_path)
    monkeypatch.setattr(GatewayReplyDeliveryStore, 'begin_urgent', full)
    receipt = service.deliver(TO_ZHANG, ALARM)
    assert receipt.delivery_status == 'sent' and not feishu.rings()
    assert {(row.status, row.reason) for row in receipt.urgent} == {('rejected', '本机没能先记下这次加急；为了不重复打扰，没有打出去')}


def test_an_answer_that_cannot_be_recorded_is_reported_once_and_never_leads_to_a_second_call(tmp_path, feishu, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(28, 'No space left on device')

    with monkeypatch.context() as broken:
        broken.setattr(GatewayReplyDeliveryStore, 'finish_urgent', full)
        assert _service(tmp_path).deliver(TO_ZHANG, ALARM).urgent == OK
    again = _service(tmp_path).deliver(TO_ZHANG, ALARM)
    assert [(row.kind, row.status, row.reason) for row in again.urgent] == [
        ('app', 'unknown', '飞书没有答复'), ('phone', 'unknown', '飞书没有答复')]
    assert len(feishu.rings()) == 2 and len(_sent_messages(feishu)) == 1


def test_a_second_worker_during_the_call_does_not_ring_the_same_kind(tmp_path, feishu):
    seen = {}

    def other_worker_comes_now(call):
        # 第一方正在打 app；第二方只看到"已调用、没有答复"，去打还没人打过的 phone，第一方随后拿到它的结果。
        seen['second'] = _service(tmp_path).deliver(TO_ZHANG, ALARM)
        return 'usual'

    feishu.script = {'urgent_app': [other_worker_comes_now]}
    first = _service(tmp_path).deliver(TO_ZHANG, ALARM)
    assert first.urgent == OK
    assert [(row.kind, row.status) for row in seen['second'].urgent] == [('app', 'unknown'), ('phone', 'confirmed')]
    assert [ring[2] for ring in feishu.rings()] == ['app', 'phone'] and len(_sent_messages(feishu)) == 1
    assert not list(tmp_path.glob('**/channel-delivery/pending/*'))


def test_a_hanging_call_does_not_hold_the_message_record_or_other_deliveries(tmp_path, feishu):
    release, hanging = threading.Event(), threading.Event()

    def hang(call):
        hanging.set()
        release.wait()
        return 'usual'

    feishu.script = {'urgent_app': [hang]}
    service, results = _service(tmp_path), []
    worker = threading.Thread(target=lambda: results.append(service.deliver(TO_ZHANG, ALARM)))
    worker.start()
    hanging.wait()
    try:
        # 消息在加急之前就已经落成"已发"，别的投递（包括同一用户的）在它挂着的时候照样做完。
        assert _record(service)['disposition'] == 'sent'
        other = service.deliver(DeliveryContext('feishu', 'ou_zhang', idempotency_key='other'), ReplyEnvelope('另一条', urgent=('phone',)))
        assert (other.delivery_status, other.urgent) == ('sent', (UrgentOutcome('phone', 'confirmed'),))
        assert worker.is_alive()
    finally:
        release.set()
        worker.join()
    assert results[0].urgent == OK


CHILD = '''
import json, os, signal, sys
from agent_py_agent.agent.adapter import delivery, feishu
from agent_py_agent.agent.delivery import DeliveryContext, DeliveryService, ReplyEnvelope, build_default_channel_registry
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()  # 和真的网关、飞书进程一样：能写这个人的库
base, home, die_in = sys.argv[1:]
feishu._FEIHSU_API_BASE = base
if die_in:
    setattr(delivery.GatewayReplyDeliveryStore, die_in, lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL))
service = DeliveryService(build_default_channel_registry(
    AgentConfig(my_agent_home=home, feishu_app_id='cli_agent', feishu_app_secret='agent-secret')))
print('ready', flush=True)
sys.stdin.readline()
receipt = service.deliver(DeliveryContext('feishu', 'ou_zhang', idempotency_key='alarm-1'),
                          ReplyEnvelope('磁盘快满了', urgent=('phone', 'app')))
print(json.dumps([receipt.delivery_status, [[row.kind, row.status] for row in receipt.urgent]]))
'''


def _child(feishu, home, die_in=''):
    source = str(Path(agent_py_agent.__file__).parents[1])
    child = subprocess.Popen([sys.executable, '-c', CHILD, feishu.base, str(home), die_in], cwd=source,
                             env={**os.environ, 'PYTHONPATH': source}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline() == 'ready\n'
    return child


def _run(child):
    output = child.communicate('go\n')[0]
    return json.loads(output) if child.returncode == 0 else child.returncode


# 每一格是：进程死在哪里、死前打过什么、另一个进程重来后的结果。
@pytest.mark.parametrize('die_in,rung_before,resumed', [
    ('mark_terminal_claimed', [], [('app', 'confirmed'), ('phone', 'confirmed')]),   # 消息已发，还没落成已发
    ('begin_urgent', [], [('app', 'confirmed'), ('phone', 'confirmed')]),            # 已落成已发，还没开始加急
    ('', ['app'], [('app', 'unknown'), ('phone', 'confirmed')]),                     # 打出去了，等答复时死
    ('finish_urgent', ['app'], [('app', 'unknown'), ('phone', 'confirmed')]),        # 有答复，还没记下就死
])
def test_a_process_killed_at_any_step_neither_sends_nor_rings_twice(tmp_path, feishu, monkeypatch, die_in, rung_before, resumed):
    first = _child(feishu, tmp_path, die_in)
    if not die_in:
        feishu.script = {'urgent_app': [lambda call: first.kill()]}
    assert _run(first) == -signal.SIGKILL
    assert [ring[2] for ring in feishu.rings()] == rung_before and len(_sent_messages(feishu)) == 1

    # 三分钟后（旧进程的领取已过期）由这个进程重来；再隔一天多又来一次，只返回记下的结果。
    now = time.time()
    for later in (180, 100_000):
        monkeypatch.setattr(time, 'time', lambda: now + later)
        receipt = _service(tmp_path).deliver(TO_ZHANG, ALARM)
        assert receipt.delivery_status == 'sent' and [(row.kind, row.status) for row in receipt.urgent] == resumed
        assert [ring[2] for ring in feishu.rings()] == ['app', 'phone'] and len(_sent_messages(feishu)) == 1


def test_two_processes_resuming_the_same_record_together_ring_each_kind_once(tmp_path, feishu, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(*_args):
        raise Killed

    with monkeypatch.context() as crash:
        crash.setattr(GatewayReplyDeliveryStore, 'begin_urgent', killed)
        with pytest.raises(Killed):
            _service(tmp_path).deliver(TO_ZHANG, ALARM)
    assert len(_sent_messages(feishu)) == 1 and not feishu.rings()
    pair = [_child(feishu, tmp_path) for _ in range(2)]
    results = []
    threads = [threading.Thread(target=lambda child=child: results.append(_run(child))) for child in pair]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(ring[2] for ring in feishu.rings()) == ['app', 'phone'] and len(_sent_messages(feishu)) == 1
    assert [status for status, _ in results] == ['sent', 'sent']
    assert not list(tmp_path.glob('**/channel-delivery/pending/*'))
    # 每种方式至少有一方拿到真实答复，另一方最多说"没有答复"，不会说错。
    for index, kind in enumerate(('app', 'phone')):
        told = {rows[index][1] for _, rows in results}
        assert 'confirmed' in told and told <= {'confirmed', 'unknown'}, (kind, results)


def test_the_tool_entry_uses_the_same_record(tmp_path, feishu):
    service = _service(tmp_path)
    store = GatewayReplyDeliveryStore(tmp_path / 'spool')
    first = deliver_host_envelope(service, store, TO_ZHANG, ALARM)
    again = deliver_host_envelope(service, GatewayReplyDeliveryStore(tmp_path / 'spool'), TO_ZHANG, ALARM)
    assert first.urgent == again.urgent == OK and len(feishu.rings()) == 2 and len(_sent_messages(feishu)) == 1
    assert not list((tmp_path / 'spool' / 'pending').glob('*.lock'))
