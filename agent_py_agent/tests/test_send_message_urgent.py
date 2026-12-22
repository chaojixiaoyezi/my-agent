"""给自己发消息时加急：私聊提醒本人、群里只提醒提出请求的人；做不到就先说清楚、什么都不发；重复和崩溃后不会再打第二次。"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu as feishu_adapter
from agent_py_agent.agent.capability.channel_message_tool import SendMessageTool
from agent_py_agent.agent.conversation.channels import UrgentOutcome, urgent_outcome_text
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests._fake_feishu import fake_feishu
from agent_py_agent.tests._feishu_people_case import (
    ADMIN,
    APPS,
    GROUP,
    WANG,
    answer,
    call,
    company,
    logged,
    make_agent,
    private_values,
    sent,
    start_turn,
)

TOOL = 'send_message'
ALARM = {'message': '数据库连不上了，请看一下。', 'urgent': ['phone', 'app']}


@pytest.fixture
def feishu(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    with fake_feishu(monkeypatch, apps=dict(APPS)) as service:
        yield company(service)
        assert not [value for value in private_values(service) if value in logged(caplog)]


@pytest.mark.parametrize('outcome,text', [
    (UrgentOutcome('phone', 'confirmed'), '电话加急已打出'),
    (UrgentOutcome('app', 'confirmed'), '应用内加急已发出'),
    (UrgentOutcome('phone', 'rejected', 230024), '电话加急没打出去：公司的加急额度用完了'),
    (UrgentOutcome('sms', 'rejected', 230027, '短信权限没有开通'), '短信加急没发出去：短信权限没有开通'),
    (UrgentOutcome('sms', 'unknown'), '短信加急没有得到答复，可能已经提醒过对方，不会再重复'),
    (UrgentOutcome('app', 'unsupported'), '应用内加急没发出去：这个通道不支持'),
    (UrgentOutcome('phone', 'not_sent'), '电话加急没打出去：消息没有送达'),
    (UrgentOutcome('app', 'confirmed', invalid_people=('ou_private',)), '应用内加急已发出，其中 1 人没提醒到'),
])
def test_every_outcome_is_one_plain_sentence(outcome, text):
    assert urgent_outcome_text(outcome) == text


@pytest.mark.parametrize('who,asker,chat,receiver', [
    (WANG, 'ou_wang', 'oc_direct', 'ou_wang'),      # 飞书私聊
    (GROUP, 'ou_wang', 'oc_duty', 'oc_duty'),       # 群里：消息发到群，只提醒提出请求的人
    (ADMIN, 'ou_wang', 'oc_direct', 'ou_wang'),     # 管理员从自己的飞书私聊进来
    (ADMIN, '', '', 'ou_wang'),                     # 管理员在终端里，发到他绑定的飞书
])
def test_only_the_person_who_asks_is_rung(tmp_path, feishu, who, asker, chat, receiver):
    agent = make_agent(tmp_path, who)
    bind_admin_channel_identity(agent.home_paths.root, 'feishu', 'ou_wang')
    start_turn(agent, asker, chat=chat)
    result = call(agent, TOOL, ALARM)

    assert result.ok, result.output
    assert sent(feishu) == [('cli_agent', receiver)]
    assert feishu.rings() == [('cli_agent', 'om_1', kind, 'open_id', ('ou_wang',)) for kind in ('app', 'phone')]
    assert answer(result)['urgent'] == {'app': '应用内加急已发出', 'phone': '电话加急已打出'} and 'next_steps' not in answer(result)


def test_the_result_says_per_kind_what_happened_and_what_to_do(tmp_path, feishu):
    feishu.script = {'urgent_app': [lambda _call: None], 'urgent_sms': [(400, {'code': 99991672, 'msg': 'no scope'})],
                     'urgent_phone': [(400, {'code': 230024, 'msg': 'quota'})]}
    agent = make_agent(tmp_path, WANG)
    start_turn(agent, 'ou_wang')
    result = call(agent, TOOL, {**ALARM, 'urgent': ['app', 'sms', 'phone']})

    assert result.ok and answer(result)['urgent'] == {
        'app': '应用内加急没有得到答复，可能已经提醒过对方，不会再重复',
        'sms': '短信加急没发出去：飞书应用没有开通这种加急的权限', 'phone': '电话加急没打出去：公司的加急额度用完了'}
    steps = answer(result)['next_steps']
    assert 'im:message.urgent:sms' in steps[0] and '不要重发消息' in steps[1]


def test_repeating_the_call_rings_nobody_again(tmp_path, feishu):
    agent = make_agent(tmp_path, WANG)
    start_turn(agent, 'ou_wang')
    first, again = call(agent, TOOL, ALARM), call(agent, TOOL, {**ALARM, 'urgent': ['app', 'phone', 'app']})
    assert first.ok and again.ok and answer(again)['urgent'] == answer(first)['urgent']
    assert len(sent(feishu)) == 1 and len(feishu.rings()) == 2
    # 同一段话不加急，是另一条消息。
    assert call(agent, TOOL, {'message': ALARM['message']}).ok and len(sent(feishu)) == 2 and len(feishu.rings()) == 2


class _Killed(BaseException):
    pass


@pytest.mark.parametrize('killed_after', [1, 2])
def test_after_a_crash_the_phone_does_not_ring_again(tmp_path, feishu, monkeypatch, killed_after):
    agent = make_agent(tmp_path, WANG)
    start_turn(agent, 'ou_wang', request='req-crash')
    real = feishu_adapter._request_urgent

    def killed(request, timeout):
        answered = real(request, timeout)
        if len(feishu.rings()) == killed_after:
            raise _Killed
        return answered

    monkeypatch.setattr(feishu_adapter, '_request_urgent', killed)
    with pytest.raises(_Killed):
        call(agent, TOOL, ALARM, call_id='call-crash')
    monkeypatch.setattr(feishu_adapter, '_request_urgent', real)

    restarted = make_agent(tmp_path, WANG)
    start_turn(restarted, 'ou_wang', request='req-crash')
    result = call(restarted, TOOL, ALARM, call_id='call-crash')
    assert result.ok, result.output
    assert len(sent(feishu)) == 1 and [ring[2] for ring in feishu.rings()] == ['app', 'phone']
    lost = ('app', 'phone')[killed_after - 1]
    assert '不会再重复' in answer(result)['urgent'][lost]


def test_a_message_that_did_not_arrive_rings_nobody(tmp_path, feishu):
    feishu.script['send'] = [(400, {'code': 230013, 'msg': 'out of range'})]
    agent = make_agent(tmp_path, WANG)
    start_turn(agent, 'ou_wang')
    result = call(agent, TOOL, ALARM)
    assert not result.ok and '也没有加急' in result.output and not feishu.rings()


def _run(agent, arguments):
    """绕过可用性检查直接执行：快照之后绑定才被解除、或通道刚换掉时就是这样。"""
    scope = {'request_id': agent._current_run_params.request_id, 'run_id': agent._current_run_params.run_id}
    return agent.tools.tools[TOOL].execute({**arguments, '__run_scope': scope})


def test_the_terminal_without_a_bound_feishu_identity_is_told_how_to_bind(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    snapshot = agent.tools.runtime_snapshot(run_id='r')
    assert TOOL not in snapshot.available_tool_names
    outcome = _run(agent, ALARM)
    assert (outcome.ok, outcome.error_code, outcome.effect_outcome) == (False, 'URGENT_NOT_SUPPORTED', 'not_started')
    assert '/admin <管理员密码>' in outcome.output and '去掉 urgent' in outcome.output
    # 不加急时还是原来的说法。
    assert _run(agent, {'message': '在吗'}).error_code == 'DELIVERY_TARGET_MISSING' and not feishu.calls


def test_another_im_refuses_before_sending_anything(tmp_path, feishu):
    agent = make_agent(tmp_path, OwnerIdentity.provider_user('wecom', 'wx-1'))
    delivered = []
    agent.channel_registry.register_adapter('wecom', SimpleNamespace(
        send_message=lambda user, message: delivered.append((user, message.content)) or True), capabilities=ChannelCapabilities(text=True, proactive=True))
    start_turn(agent)
    outcome = _run(agent, ALARM)
    assert outcome.error_code == 'URGENT_NOT_SUPPORTED' and 'wecom' in outcome.output and not delivered
    assert _run(agent, {'message': '在吗'}).ok and delivered == [('wx-1', '在吗')]


def test_a_group_run_without_a_requester_rings_nobody_and_sends_nothing(tmp_path, feishu):
    agent = make_agent(tmp_path, GROUP)
    start_turn(agent, 'ou_wang')
    agent._current_run_params = replace(agent._current_run_params, host_channel_actor=None)
    outcome = _run(agent, ALARM)
    assert outcome.error_code == 'URGENT_NOT_SUPPORTED' and '没有发起人' in outcome.output and not feishu.calls


def test_the_key_of_a_message_without_urgent_is_what_it_was(tmp_path, feishu):
    agent = make_agent(tmp_path, WANG)
    start_turn(agent, 'ou_wang')
    tool, scope = SendMessageTool(agent), {'request_id': 'gw-1'}
    plain = {'message': '你好', 'attachments': ['a.txt'], 'evidence_refs': [], '__run_scope': scope}
    before = json.dumps({'provider': 'feishu', 'target': 'ou_wang', 'request_scope': 'gw-1', 'message': '你好',
                         'attachments': ['a.txt'], 'evidence_refs': []}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    key = 'send_message:' + hashlib.sha256(before.encode()).hexdigest()
    assert tool.business_idempotency_key(plain) == tool.business_idempotency_key({**plain, 'urgent': []}) == key
    keys = {tool.business_idempotency_key({**plain, 'urgent': kinds}) for kinds in (['app'], ['phone'], ['app', 'phone'], ['phone', 'app'])}
    assert len(keys) == 3 and key not in keys


def test_now_also_call_me_in_the_same_turn_is_not_a_repeat_and_another_person_has_another_key(tmp_path, feishu):
    agent = make_agent(tmp_path, GROUP)
    start_turn(agent, 'ou_wang', request='req-1')
    tool, words = SendMessageTool(agent), {'message': '在吗', 'urgent': ['app'], '__run_scope': {'request_id': 'req-1'}}
    wang = tool.business_idempotency_key(words)
    run = agent._current_run_params
    agent._current_run_params = replace(run, host_channel_actor=replace(run.host_channel_actor, actor_id='ou_zhang'))
    assert tool.business_idempotency_key(words) != wang
    agent._current_run_params = run
    assert call(agent, TOOL, {'message': '在吗', 'urgent': ['app']}).ok
    assert call(agent, TOOL, {'message': '在吗', 'urgent': ['app', 'phone']}).ok
    assert len(sent(feishu)) == 2 and [ring[2] for ring in feishu.rings()] == ['app', 'app', 'phone']


def test_only_the_three_kinds_are_accepted(tmp_path, feishu):
    agent = make_agent(tmp_path, WANG)
    start_turn(agent, 'ou_wang')
    for wrong in (['fax'], 'phone', ['app', 'sms', 'phone', 'app']):
        result = call(agent, TOOL, {**ALARM, 'urgent': wrong})
        assert not result.ok and result.failure_stage == 'validation' and '$.urgent' in result.output, result.output
    assert not feishu.calls
