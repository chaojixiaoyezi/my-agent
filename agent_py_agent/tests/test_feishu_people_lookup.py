"""按手机号、邮箱、open_id 找 union_id：分批、漏人必报、缺权限带数字码、错误里没有个人信息。"""
import logging

import pytest

from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.feishu_provider_facts import FeishuProviderFactError
from agent_py_agent.tests._fake_feishu import fake_feishu

ZHANG = {'union_id': 'on_zhang', 'mobile': '13800000001', 'email': 'zhang@example.com', 'open_ids': {'cli_agent': 'ou_zhang'}}
LI = {'union_id': 'on_li', 'mobile': '+8613800000002', 'email': 'li@example.com', 'open_ids': {'cli_agent': 'ou_li'}}


@pytest.fixture
def feishu(monkeypatch):
    with fake_feishu(monkeypatch) as service:
        service.people = [ZHANG, LI]
        yield service


def _adapter():
    return FeishuAdapter({'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'agent-secret'})


def test_mail_and_mobile_become_union_ids_and_unknown_people_are_reported(feishu):
    result = _adapter().lookup_union_ids(['Zhang@example.com', 'nobody@example.com'], ['+8613800000002', '13999999999'])

    assert result.found == {'Zhang@example.com': 'on_zhang', '+8613800000002': 'on_li'}
    assert result.missing == ('nobody@example.com', '13999999999')
    (call,) = feishu.of('batch_get_id')
    assert (call.method, call.query) == ('POST', {'user_id_type': 'union_id'})
    assert call.body == {'emails': ['Zhang@example.com', 'nobody@example.com'], 'mobiles': ['+8613800000002', '13999999999'],
                         'include_resigned': False}
    # 手机号、邮箱和编号不进 repr，被人写进日志也不泄露。
    assert 'zhang' not in repr(result).lower() and '139' not in repr(result)


def test_lookup_is_split_into_calls_of_at_most_fifty_plus_fifty(feishu):
    mails = [f'u{index}@example.com' for index in range(120)]
    mobiles = [f'139{index:08d}' for index in range(60)]
    feishu.people = [{'union_id': f'on_{index}', 'email': mail, 'mobile': '', 'open_ids': {}} for index, mail in enumerate(mails)]

    result = _adapter().lookup_union_ids([*mails, mails[0]], mobiles)

    calls = feishu.of('batch_get_id')
    assert [(len(call.body.get('emails', [])), len(call.body.get('mobiles', []))) for call in calls] == [(50, 50), (50, 10), (20, 0)]
    assert result.found == {mail: f'on_{index}' for index, mail in enumerate(mails)}
    assert result.missing == tuple(mobiles)


def test_open_id_of_this_bot_becomes_a_union_id(feishu):
    assert _adapter().union_id_of('ou_li') == 'on_li'
    (call,) = feishu.of('user')
    assert (call.method, call.path, call.query) == ('GET', '/contact/v3/users/ou_li', {'user_id_type': 'open_id'})

    with pytest.raises(FeishuProviderFactError) as refused:
        _adapter().union_id_of('ou_of_another_app')
    assert (refused.value.reason_code, refused.value.provider_code) == ('FEISHU_PROVIDER_READ_REJECTED', 99992361)


@pytest.mark.parametrize('status', [200, 400])
def test_missing_permission_is_a_typed_failure_with_the_number(feishu, status, caplog):
    denied = status, {'code': 99991672, 'msg': 'Access denied for 13800000001 zhang@example.com'}
    feishu.script = {'batch_get_id': [denied], 'user': [denied]}

    with caplog.at_level(logging.DEBUG), pytest.raises(FeishuProviderFactError) as by_contact:
        _adapter().lookup_union_ids(['zhang@example.com'], ['13800000001'])
    with caplog.at_level(logging.DEBUG), pytest.raises(FeishuProviderFactError) as by_open_id:
        _adapter().union_id_of('ou_zhang')

    for failure in (by_contact.value, by_open_id.value):
        assert failure.safe_diagnostics() == {'reason_code': 'FEISHU_PROVIDER_SCOPE_REQUIRED', 'provider_code': 99991672, 'stage': 'contact'}
        assert 'zhang' not in str(failure) and '138' not in str(failure)
    assert 'zhang' not in caplog.text and '13800000001' not in caplog.text


@pytest.mark.parametrize('answer,reason,code', [
    (lambda call: None, 'FEISHU_PROVIDER_TRANSPORT_UNAVAILABLE', None),
    ((502, b'<html>bad gateway</html>'), 'FEISHU_PROVIDER_HTTP_REJECTED', 502),
    ((500, {'code': 2200, 'msg': 'internal error'}), 'FEISHU_PROVIDER_HTTP_REJECTED', 500),
    ((200, b'not json'), 'FEISHU_PROVIDER_RESPONSE_INVALID', None),
    ((200, {'code': 0, 'data': {'user_list': 'x'}}), 'FEISHU_PROVIDER_RESPONSE_INVALID', None),
])
def test_unusable_answers_are_failures_not_missing_people(feishu, answer, reason, code):
    feishu.script = {'batch_get_id': [answer]}
    with pytest.raises(FeishuProviderFactError) as failure:
        _adapter().lookup_union_ids(['zhang@example.com'], [])
    assert (failure.value.reason_code, failure.value.provider_code) == (reason, code)


def test_wrong_secret_is_reported_before_any_lookup(feishu):
    adapter = FeishuAdapter({'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'wrong'})
    with pytest.raises(FeishuProviderFactError) as failure:
        adapter.lookup_union_ids(['zhang@example.com'], [])
    assert (failure.value.reason_code, failure.value.stage) == ('FEISHU_PROVIDER_AUTH_UNAVAILABLE', 'auth')
    assert not feishu.of('batch_get_id')
