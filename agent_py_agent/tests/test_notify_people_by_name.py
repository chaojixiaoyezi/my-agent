"""按姓名通知别人，走真实的公司通讯录：先读飞书的部门和员工，再找人、再发送；不访问飞书，用本机替身。"""
from __future__ import annotations

import logging

import pytest

from agent_py_agent.tests import _feishu_company
from agent_py_agent.tests._feishu_people_case import (
    APPS,
    answer,
    call,
    logged,
    make_agent,
    rows,
    sent,
    start_turn,
)

TOOL = 'notify_people'


@pytest.fixture
def company(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    staff = [_feishu_company.employee('0001', '叶文', 'od_dev', nickname='大叶子'), _feishu_company.employee('0002', '张三', 'od_dev'),
             _feishu_company.employee('0003', '张三', 'od_sale'), _feishu_company.employee('0004', '李四', 'od_sale')]
    with _feishu_company.fake_company(monkeypatch, {'od_dev': ('研发部', '0'), 'od_sale': ('市场部', '0')}, staff) as service:
        service.apps.update(APPS)
        yield service
        assert not [person[key] for person in service.staff for key in ('union_id', 'open_id', 'mobile', 'email') if person[key] in logged(caplog)]


def test_the_owners_sentence_works_and_a_shared_name_asks_for_the_department(tmp_path, company):
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['大叶子'], 'message': '数据库挂了', 'urgent': ['phone']})
    assert result.ok and rows(result) == [('叶文', 'sent')], result.output
    assert sent(company) == [('cli_notify', 'on_0001')] and [ring[-1] for ring in company.rings()] == [('on_0001',)]

    result = call(agent, TOOL, {'people': ['张三', '李四', '王五'], 'message': '数据库挂了'})
    problems = {row['person']: row['reason'] for row in answer(result)['problems']}
    assert set(problems) == {'张三', '王五'} and len(sent(company)) == 1
    assert '张三（市场部）' in problems['张三'] and '张三（研发部）' in problems['张三'] and '没有这个姓名' in problems['王五']

    result = call(agent, TOOL, {'people': ['张三（市场部）', '李四'], 'message': '数据库挂了'})
    assert result.ok and [who for _app, who in sent(company)[1:]] == ['on_0003', 'on_0004']


def test_without_the_permission_the_admin_is_told_which_ones(tmp_path, company):
    for endpoint in ('scopes', 'children', 'find_by_department', 'users_batch', 'departments_batch'):
        company.script[endpoint] = [_feishu_company.NO_SCOPE] * 3
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['大叶子'], 'message': '数据库挂了'})
    assert result.error_code == 'FEISHU_APP_PERMISSION_REQUIRED' and 'contact:contact.base:readonly' in result.output
    assert not sent(company)
