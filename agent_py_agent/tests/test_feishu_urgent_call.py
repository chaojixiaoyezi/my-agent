"""飞书加急接口的一次调用：请求形状、明确拒绝、限流再试、没有答复时绝不重复；不外传飞书的文字和收件人编号。"""
import logging
import threading

import pytest

from agent_py_agent.agent.adapter import feishu as feishu_adapter
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.conversation.channels import UrgentOutcome
from agent_py_agent.tests._fake_feishu import fake_feishu


@pytest.fixture
def feishu(monkeypatch):
    monkeypatch.setattr(feishu_adapter.time, 'sleep', lambda _seconds: None)
    with fake_feishu(monkeypatch) as service:
        service.messages = {'om_1': 'cli_agent'}
        yield service


def _adapter():
    return FeishuAdapter({'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'agent-secret'})


@pytest.mark.parametrize('kind', ['app', 'sms', 'phone'])
@pytest.mark.parametrize('people,id_type', [(('ou_a', 'ou_b'), 'open_id'), (('on_a',), 'union_id')])
def test_each_kind_calls_its_own_interface_with_the_right_id_type(feishu, kind, people, id_type):
    if kind == 'sms':
        # 答复说成功但没有名单，或名单不是列表，都是成功。
        feishu.script = {'urgent_sms': [(200, {'code': 0, 'data': 5 if len(people) == 1 else {'invalid_user_id_list': 5}})]}
    assert _adapter().make_urgent('om_1', kind, people) == UrgentOutcome(kind, 'confirmed')
    (call,) = feishu.of(f'urgent_{kind}')
    assert (call.method, call.path) == ('PATCH', f'/im/v1/messages/om_1/urgent_{kind}')
    assert feishu.rings() == [('cli_agent', 'om_1', kind, id_type, people)]


def test_people_the_provider_does_not_know_are_named_and_all_unknown_is_a_refusal(feishu):
    partly = (200, {'code': 0, 'data': {'invalid_user_id_list': ['ou_b']}})
    nobody = (200, {'code': 0, 'data': {'invalid_user_id_list': ['ou_b', 'ou_a']}})
    feishu.script = {'urgent_phone': [partly, nobody]}

    assert _adapter().make_urgent('om_1', 'phone', ('ou_a', 'ou_b')) == UrgentOutcome('phone', 'confirmed', invalid_people=('ou_b',))
    refused = _adapter().make_urgent('om_1', 'phone', ('ou_a', 'ou_b'))
    assert (refused.status, refused.provider_code, refused.reason, set(refused.invalid_people)) == (
        'rejected', 230001, '收件人无效', {'ou_a', 'ou_b'})


@pytest.mark.parametrize('answer,code,reason', [
    ((400, {'code': 230024, 'msg': 'quota of ou_secret_person is used up'}), 230024, '公司的加急额度用完了'),
    ((200, {'code': 230013, 'msg': 'ou_secret_person left'}), 230013, '对方不在机器人的可用范围内，或已离职'),
    ((400, {'code': 99991672, 'msg': 'scope of ou_secret_person'}), 99991672, '飞书应用没有开通这种加急的权限'),
    ((403, {'code': 777, 'msg': 'ou_secret_person'}), 777, '飞书返回错误码 777'),
])
def test_an_explicit_refusal_is_final_and_carries_only_the_number(feishu, answer, code, reason, caplog):
    feishu.script = {'urgent_sms': [answer]}
    with caplog.at_level(logging.DEBUG):
        outcome = _adapter().make_urgent('om_1', 'sms', ('ou_secret_person',))
    assert outcome == UrgentOutcome('sms', 'rejected', code, reason)
    assert len(feishu.rings()) == 1
    assert 'ou_secret_person' not in caplog.text and 'quota of' not in caplog.text


@pytest.mark.parametrize('limited', [(429, b''), (429, {'code': 99991400, 'msg': 'slow down'}),
                                     (400, {'code': 99991400, 'msg': 'slow down'}), (200, {'code': 99991400, 'msg': 'slow down'})])
def test_an_explicit_rate_limit_rang_nobody_and_is_tried_again_a_bounded_number_of_times(feishu, limited):
    feishu.script = {'urgent_phone': [limited, limited]}
    assert _adapter().make_urgent('om_1', 'phone', ('ou_a',)).status == 'confirmed'
    assert len(feishu.rings()) == 3

    feishu.script = {'urgent_phone': [limited] * 9}
    outcome = _adapter().make_urgent('om_1', 'phone', ('ou_a',))
    assert (outcome.status, outcome.provider_code) == ('rejected', 99991400)
    assert outcome.reason == '飞书限流，这次没有打出去，可以稍后再加急'
    assert len(feishu.rings()) == 6


@pytest.mark.parametrize('answer', [
    lambda call: None,
    (500, {'code': 2200, 'msg': 'internal error'}),
    (502, b'<html>bad gateway</html>'),
    (400, b'<html>proxy</html>'),
    (200, b'{"code": 0, "da'),
    (200, {'msg': 'no code'}),
])
def test_without_a_readable_answer_the_outcome_is_unknown_and_the_call_is_not_repeated(feishu, answer):
    feishu.script = {'urgent_phone': [answer]}
    assert _adapter().make_urgent('om_1', 'phone', ('ou_a',)) == UrgentOutcome('phone', 'unknown', reason='飞书没有答复')
    assert len(feishu.rings()) == 1


def test_a_slow_provider_is_given_up_after_the_timeout_of_a_normal_send(feishu, monkeypatch):
    asked, arrived, release = [], threading.Event(), threading.Event()

    def hang(call):
        arrived.set()
        release.wait()
        return 'usual'

    real = feishu_adapter._open_authenticated_request

    def short(request, *, timeout):
        asked.append((request.get_method(), timeout))
        return real(request, timeout=1.0)

    adapter = _adapter()
    assert adapter._get_tenant_access_token()
    monkeypatch.setattr(feishu_adapter, '_open_authenticated_request', short)
    feishu.script = {'urgent_phone': [hang]}
    outcome = adapter.make_urgent('om_1', 'phone', ('ou_a',))
    arrived.wait()
    release.set()

    assert outcome.status == 'unknown'
    # 普通发送最多 3 次各 10 秒再加 1+2 秒等待；三种加急都没答复是 3 次各 10 秒，不会更久。
    assert asked == [('PATCH', 10)] and len(feishu.rings()) == 1


def test_more_people_than_the_provider_takes_and_a_refused_app_are_said_before_any_call(feishu):
    outcome = _adapter().make_urgent('om_1', 'app', tuple(f'ou_{index}' for index in range(201)))
    assert (outcome.status, outcome.reason) == ('rejected', '飞书一次最多加急 200 人，这次没有加急')
    wrong = FeishuAdapter({'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'wrong'})
    assert wrong.make_urgent('om_1', 'app', ('ou_a',)).status == 'rejected'
    assert not feishu.rings()
