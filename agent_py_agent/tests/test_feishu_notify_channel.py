"""通知机器人：另一个飞书应用，只发不收；凭据、访问凭证、收件人编号都不与 agent 机器人混用，配错了当场说清楚。"""
from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu as feishu_adapter
from agent_py_agent.agent.adapter.protocol import OutgoingMessage
from agent_py_agent.agent.auth.configuration import validate_gateway_auth_configuration
from agent_py_agent.agent.capability.channel_message_target import resolve_message_target
from agent_py_agent.agent.conversation.channels import (
    URGENT_KINDS,
    ChannelAttachment,
    UrgentOutcome,
)
from agent_py_agent.agent.delivery import (
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
    build_default_channel_registry,
)
from agent_py_agent.agent.delivery.registry import NOTIFY_CHANNEL, notify_bot_facts
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.scheduler.delivery_policy import available_delivery_targets
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.cli import adapter as cli_adapter
from agent_py_agent.cli.adapter_daemon import checked_notify_bot
from agent_py_agent.tests._fake_feishu import fake_feishu
from agent_py_agent.tests._gateway_status_sampling import sample_status_once

BOTH = {'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'agent-secret',
        'feishu_notify_app_id': 'cli_notify', 'feishu_notify_app_secret': 'notify-secret'}
TO_LI = DeliveryContext(NOTIFY_CHANNEL, 'on_li', idempotency_key='notice-1')


@pytest.fixture
def feishu(monkeypatch):
    with fake_feishu(monkeypatch, apps={'cli_agent': 'agent-secret', 'cli_notify': 'notify-secret'}) as service:
        yield service


def _config(home, **changes):
    return AgentConfig(my_agent_home=str(home), **{**BOTH, **changes})


def _registry(home, **changes):
    return build_default_channel_registry(_config(home, **changes))


def test_the_channel_exists_only_with_both_credentials_and_sends_text_only(tmp_path):
    registry = _registry(tmp_path)
    notify, agent = registry.capabilities_for(NOTIFY_CHANNEL), registry.capabilities_for('feishu')
    assert notify.urgent == agent.urgent == URGENT_KINDS
    assert notify.text and notify.proactive and notify.provider_idempotency and notify.component_receipts
    assert not any((notify.reply, notify.files, notify.images, notify.edit_progress, notify.control_cards, notify.reply_policy))
    assert notify.provider_idempotency_window_seconds == agent.provider_idempotency_window_seconds
    for changes in ({'feishu_notify_app_id': ''}, {'feishu_notify_app_secret': ''}, {'feishu_notify_app_secret': 'env:NO_SUCH_VARIABLE'}):
        partly = _registry(tmp_path, **changes)
        assert not partly.declares_channel(NOTIFY_CHANNEL) and partly.adapter_for(NOTIFY_CHANNEL) is None
        assert partly.declares_channel('feishu')


def test_each_bot_uses_its_own_credentials_and_its_own_ids(tmp_path, feishu):
    service = DeliveryService(_registry(tmp_path))
    notice = ReplyEnvelope('告警', urgent=('app', 'sms', 'phone'))
    for context in (DeliveryContext('feishu', 'ou_zhang', idempotency_key='agent-1'), TO_LI,
                    DeliveryContext('feishu', 'ou_zhang', idempotency_key='agent-2'), replace(TO_LI, idempotency_key='notice-2')):
        receipt = service.deliver(context, notice)
        assert receipt.delivery_status == 'sent', receipt.error_code
        assert receipt.urgent == tuple(UrgentOutcome(kind, 'confirmed') for kind in URGENT_KINDS)
    assert [(call.app, call.query['receive_id_type'], call.body['receive_id']) for call in feishu.of('send')] == [
        ('cli_agent', 'open_id', 'ou_zhang'), ('cli_notify', 'union_id', 'on_li')] * 2
    assert {ring[0]: ring[3:] for ring in feishu.rings()} == {
        'cli_agent': ('open_id', ('ou_zhang',)), 'cli_notify': ('union_id', ('on_li',))}
    # 两个应用各取一次访问凭证，之后各用各的。
    assert [call.body['app_id'] for call in feishu.of('auth')] == ['cli_agent', 'cli_notify']


@pytest.mark.parametrize('channel,target', [(NOTIFY_CHANNEL, 'ou_zhang'), (NOTIFY_CHANNEL, 'oc_group'), (NOTIFY_CHANNEL, 'on_'),
                                            (NOTIFY_CHANNEL, ''), ('feishu', 'on_li')])
def test_ids_of_the_other_bot_are_refused_before_any_call(tmp_path, feishu, channel, target):
    registry = _registry(tmp_path)
    receipt = DeliveryService(registry).deliver(DeliveryContext(channel, target, idempotency_key='x'), ReplyEnvelope('告警'))
    assert receipt.delivery_status == 'rejected' and receipt.error_code in {'CHANNEL_TARGET_INVALID', 'CHANNEL_TARGET_MISSING', 'DELIVERY_TARGET_MISSING'}
    # 即使有人绕过登记的检查直接用 adapter，也不会把编号交错应用。
    assert registry.adapter_for(channel).send_message(target, OutgoingMessage(channel, target, '告警')) is False
    assert not feishu.of('send')


def test_replies_files_and_cards_are_not_possible(tmp_path, feishu):
    service = DeliveryService(_registry(tmp_path))
    file = ChannelAttachment('a1', str(tmp_path / 'x.bin'), 'x.bin', sha256='0' * 64, size_bytes=1, owner_root=str(tmp_path))
    assert service.deliver(TO_LI, ReplyEnvelope('告警', attachments=(file,))).error_code == 'CHANNEL_ATTACHMENT_CONTENT_UNSUPPORTED'
    assert service.deliver(replace(TO_LI, mode='reply', reply_to='om_1'), ReplyEnvelope('告警')).delivery_status == 'failed'
    assert service.deliver_progress(TO_LI, ReplyEnvelope('进度')).error_code == 'CHANNEL_PROGRESS_UNSUPPORTED'
    assert service.deliver_control_card(TO_LI, {}, summary='卡片').error_code == 'CHANNEL_CONTROL_UNSUPPORTED'
    assert not feishu.of('send', 'reply')


def test_a_wrong_secret_says_so_at_the_first_use_and_never_shows_the_secret(tmp_path, feishu, caplog):
    config = _config(tmp_path, feishu_notify_app_secret='wrong-secret-value')
    registry = build_default_channel_registry(config)
    with caplog.at_level(logging.DEBUG):
        receipt = DeliveryService(registry).deliver(TO_LI, ReplyEnvelope('告警', urgent=('phone',)))
    assert (receipt.delivery_status, receipt.error_code, receipt.effect_outcome, receipt.provider_code) == (
        'failed', 'CHANNEL_CREDENTIALS_REJECTED', 'not_started', 10014)
    assert [row.status for row in receipt.urgent] == ['not_sent'] and not feishu.of('send')

    row = next(row for row in registry.runtime_snapshot() if row.name == NOTIFY_CHANNEL)
    assert (row.health.state, row.health.error_code) == ('unhealthy', 'CHANNEL_CREDENTIALS_REJECTED')
    facts = notify_bot_facts(config, registry.adapter_for(NOTIFY_CHANNEL))
    assert (facts['state'], facts['provider_code']) == ('refused', 10014)
    assert facts['message'] == ('飞书不认通知机器人的 App ID 或 App Secret（错误码 10014）。请核对 feishu_notify_app_id 和 '
                                'feishu_notify_app_secret，改好后重启 Gateway。')
    # agent 机器人不受影响。
    assert DeliveryService(registry).deliver(DeliveryContext('feishu', 'ou_a', idempotency_key='y'), ReplyEnvelope('好')).delivery_status == 'sent'
    for text in (caplog.text, str(facts), str(row.to_dict())):
        assert 'wrong-secret-value' not in text and 'cli_notify' not in text and 'on_li' not in text


@pytest.mark.parametrize('answer,state', [((400, {'code': 10003}), 'refused'), ((200, {'code': 10014}), 'refused'),
                                          ((429, {'code': 99991400}), 'unreachable'), ((200, {'code': 99991400}), 'unreachable'),
                                          ((500, {'code': 2200}), 'unreachable'), (lambda call: None, 'unreachable')])
def test_only_an_explicit_refusal_counts_as_wrong_credentials(tmp_path, feishu, answer, state):
    feishu.script = {'auth': [answer]}
    registry = _registry(tmp_path)
    receipt = DeliveryService(registry).deliver(TO_LI, ReplyEnvelope('告警'))
    assert receipt.delivery_status == 'failed' and not feishu.of('send')
    assert receipt.error_code == ('CHANNEL_CREDENTIALS_REJECTED' if state == 'refused' else 'CHANNEL_SEND_FAILED')
    assert notify_bot_facts(_config(tmp_path), registry.adapter_for(NOTIFY_CHANNEL))['state'] == state


def test_the_state_of_the_bot_is_told_in_plain_words(tmp_path, feishu, monkeypatch):
    def state(**changes):
        config = _config(tmp_path, **changes)
        facts = notify_bot_facts(config, build_default_channel_registry(config).adapter_for(NOTIFY_CHANNEL))
        return facts['state'], facts['message']

    assert state(feishu_notify_app_id='', feishu_notify_app_secret='')[0] == 'not_configured'
    assert state(feishu_notify_app_secret='') == (
        'incomplete', '通知机器人没有启用：feishu_notify_app_secret 没有填，或者 env:/file: 引用读不到。两项都填好后重启 Gateway。')
    assert state(feishu_notify_app_id='env:NO_SUCH_VARIABLE')[1].startswith('通知机器人没有启用：feishu_notify_app_id 没有填')
    assert state()[0] == 'not_used' and not feishu.calls
    # 体检和适配器状态当场核实；没有配置时不联网。
    empty = _config(tmp_path, feishu_notify_app_id='', feishu_notify_app_secret='')
    assert checked_notify_bot(empty, build_default_channel_registry(empty))['state'] == 'not_configured' and not feishu.calls
    assert checked_notify_bot(_config(tmp_path), _registry(tmp_path))['message'] == '通知机器人可以用。'
    assert state()[0] == 'accepted'
    monkeypatch.setattr(feishu_adapter, '_FEIHSU_API_BASE', 'http://127.0.0.1:9/open-apis')
    feishu_adapter._TOKEN_REFRESHES.clear()
    assert checked_notify_bot(_config(tmp_path), _registry(tmp_path))['state'] == 'unreachable'


def test_gateway_status_and_adapter_status_show_the_same_sentence(tmp_path, feishu, monkeypatch, capsys):
    config = _config(tmp_path, feishu_notify_app_secret='wrong-secret-value')
    registry = build_default_channel_registry(config)
    agent = SimpleNamespace(config=config, channel_registry=registry)
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    for folder in (paths.root, paths.inbox, paths.processing):
        folder.mkdir(parents=True, exist_ok=True)

    def status():
        shown = []
        sample_status_once(SimpleNamespace(_send_json=lambda _code, body: shown.append(body)), SimpleNamespace(paths=paths, agent=agent))
        assert 'adapter_facts_error' not in shown[0]
        return shown[0]['notify_bot']

    assert status()['state'] == 'not_used' and not feishu.calls
    DeliveryService(registry).deliver(TO_LI, ReplyEnvelope('告警'))
    calls, refused = len(feishu.calls), status()
    assert (refused['state'], refused['provider_code']) == ('refused', 10014) and len(feishu.calls) == calls

    monkeypatch.setattr(cli_adapter, 'make_lightweight_cli_agent_context', lambda _args, factory: agent)
    monkeypatch.setattr(cli_adapter, 'gateway_paths', lambda _agent: paths)
    cli_adapter.cmd_adapter_status(SimpleNamespace())
    printed = capsys.readouterr().err
    assert refused['message'] in printed and 'wrong-secret-value' not in printed + str(refused)


def test_it_is_not_an_inbound_channel_and_does_not_count_as_im(tmp_path):
    only_notify = _config(tmp_path, feishu_app_id='', feishu_app_secret='', gateway_per_user_owner_scoping=False, auth_enabled=False)
    assert validate_gateway_auth_configuration(only_notify) is False

    started = []
    manager = SimpleNamespace(register_adapter=started.append, route_message=None)
    agent = SimpleNamespace(config=_config(tmp_path), root=tmp_path, home_paths=SimpleNamespace(root=tmp_path))
    for requested in ('all', NOTIFY_CHANNEL):
        cli_adapter._register_requested_adapters(manager, requested, agent)
    assert [(adapter.adapter_name, adapter.app_id) for adapter in started] == [('feishu', 'cli_agent')]


def test_its_health_does_not_depend_on_the_adapter_process(tmp_path, feishu):
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickProgress

    health = {'*': {'state': 'unhealthy', 'error_code': 'CHANNEL_ADAPTER_NOT_RUNNING'}}
    registry = build_default_channel_registry(_config(tmp_path), runtime_health_provider=lambda: health)
    rows = {row.name: row for row in registry.runtime_snapshot()}
    assert rows['feishu'].health.state == 'unhealthy' and rows[NOTIFY_CHANNEL].health.state == 'not_probed'
    assert rows[NOTIFY_CHANNEL].to_dict()['setup'] == ''

    # 第一次用通知机器人不是"飞书恢复连接"，不能触发积压通知重扫。
    service = SimpleNamespace(round_supervision=SimpleNamespace(agent=SimpleNamespace(channel_registry=registry)))
    dispatch = SimpleNamespace(_healthy_channels=None)
    assert SchedulerTickProgress._adapter_recovered(dispatch, service) is False
    assert DeliveryService(registry).deliver(TO_LI, ReplyEnvelope('告警')).delivery_status == 'sent'
    assert {row.name: row.health.state for row in registry.runtime_snapshot()}[NOTIFY_CHANNEL] == 'healthy'
    assert SchedulerTickProgress._adapter_recovered(dispatch, service) is False


def test_send_message_and_schedule_targets_cannot_name_it(tmp_path):
    (tmp_path / 'owner').mkdir()
    binding = SimpleNamespace(channel=NOTIFY_CHANNEL, channel_user_id='on_li', channel_conversation_id='on_li')
    thread = SimpleNamespace(thread_id='t1', owner_id='x', owner_home=str(tmp_path / 'owner'), channel_bindings=(binding,))
    for provider, kind in (('local', 'main'), ('feishu', 'user')):
        owner_id = 'local/main' if provider == 'local' else 'feishu/ou_a'
        home = SimpleNamespace(root=tmp_path, owner_home_dir=tmp_path / 'owner', owner_provider=provider, owner_kind=kind, owner_id=owner_id)
        agent = SimpleNamespace(home_paths=home, config=replace(_config(tmp_path), admin_channel_identity_enabled=True, my_agent_owner_id='ou_a'),
                                conversation_store=SimpleNamespace(threads=SimpleNamespace(
                                    bound_threads_report=lambda owner=owner_id: ([SimpleNamespace(**{**vars(thread), 'owner_id': owner})], []))))
        assert resolve_message_target(agent, NOTIFY_CHANNEL)[3] == 'CHANNEL_TARGET_OUT_OF_SCOPE'
        # 会话绑定只来自收到的消息；就算有人手写一条，没有对应的已验证身份也选不到。
        assert available_delivery_targets(agent) == []


def test_a_person_the_bot_cannot_reach_is_settled_like_for_the_agent_bot(tmp_path, feishu):
    feishu.script = {'send': [(400, {'code': 230013, 'msg': 'on_li is outside'})]}
    service = DeliveryService(_registry(tmp_path))
    first = service.deliver(TO_LI, ReplyEnvelope('告警', urgent=('phone',)))
    assert (first.delivery_status, first.error_code, first.provider_code) == ('failed', 'CHANNEL_RECIPIENT_REJECTED', 230013)
    again = service.deliver(TO_LI, ReplyEnvelope('告警', urgent=('phone',)))
    assert again.delivery_status == 'unknown' and [row.status for row in again.urgent] == ['not_sent']
    store = service._host_delivery_store
    record = store.terminal_receipt('host-delivery:notice-1')
    assert (record['disposition'], record['reason']) == ('discarded', 'DELIVERY_RECIPIENT_REJECTED')
    # 发不出去的通知按原规则结清，不会一直留在待发目录里。
    assert not store.pending() and len(feishu.of('send')) == 1 and not feishu.rings()
