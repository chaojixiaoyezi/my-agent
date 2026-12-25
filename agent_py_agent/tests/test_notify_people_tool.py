"""用通知机器人通知别人：谁能用、怎么找人、找不到时一条都不发、每人一条且只加急一次、重复和崩溃后都不再打扰、日志里没有号码。"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu as feishu_adapter
from agent_py_agent.agent.adapter import feishu_people
from agent_py_agent.agent.adapter.feishu_people import Person
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.capability import notify_people_tool
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.user_space.admin_channel_identity import (
    admin_channel_identities_path,
    bind_admin_channel_identity,
)
from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation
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
    message_with_mentions,
    person,
    private_values,
    rows,
    sent,
    start_turn,
)
from agent_py_agent.tests._tool_runtime_harness import execute_approved_registry_test_call
from agent_py_agent.tests.test_agent.backends import _TestNativeBackend

TOOL = 'notify_people'
ALARM = '王敏让我通知：数据库连不上了，请看一下。'


@pytest.fixture
def feishu(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    with fake_feishu(monkeypatch, apps=dict(APPS)) as service:
        yield company(service)
        leaked = [value for value in private_values(service) if value in logged(caplog)]
        assert not leaked, '日志里出现了别人的号码、邮箱或编号'


# 公司通讯录的替身：按姓名给出查询结果，没登记的名字就是查不到。
@pytest.fixture
def directory(monkeypatch):
    known = {}

    def find_by_name(_agent, name):
        return known.get(name) or _lookup('none', reason=f'公司通讯录里没有叫“{name}”的人，请给手机号或邮箱')

    monkeypatch.setattr(feishu_people, 'find_by_name', find_by_name)
    return known


def _lookup(status, *people, reason=''):
    return SimpleNamespace(status=status, people=tuple(Person(union_id, label, 'directory') for union_id, label in people), reason=reason)


def _availability(agent):
    snapshot = agent.tools.runtime_snapshot(run_id=agent._current_run_params.run_id)
    reasons = {name: (code, reason) for name, code, reason in snapshot.unavailable_tools}
    return TOOL in snapshot.available_tool_names, reasons.get(TOOL)


def test_the_admin_in_the_terminal_notifies_people_by_phone_and_mail(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['+86 138-0000-1234', 'li@company.com'], 'message': ALARM, 'urgent': ['phone', 'app']})

    assert result.ok, result.output
    assert sent(feishu) == [('cli_notify', 'on_zhang'), ('cli_notify', 'on_li')]
    assert feishu.rings() == [('cli_notify', message, kind, 'union_id', (who,))
                              for message, who in (('om_1', 'on_zhang'), ('om_2', 'on_li')) for kind in ('app', 'phone')]
    done = {'app': '应用内加急已发出', 'phone': '电话加急已打出'}
    assert answer(result) == {'ok': True, 'summary': '共 2 人：2 人已发出', 'people': [
        {'person': '尾号 1234', 'status': 'sent', 'urgent': done}, {'person': 'l***@company.com', 'status': 'sent', 'urgent': done}]}
    assert not any(value in result.output for value in private_values(feishu))


def test_a_person_mentioned_in_a_direct_chat_is_found_through_the_agent_bot(tmp_path, feishu):
    agent = make_agent(tmp_path, WANG, allowed=('ou_wang',))
    start_turn(agent, 'ou_wang', chat='oc_direct', said='通知 @_user_1 和 @_user_2，数据库挂了')
    feishu.script['om_in_1'] = [message_with_mentions('om_in_1', [('@_user_1', 'ou_zhang', '张三'), ('@_user_2', 'ou_zhao', '')], chat='oc_direct')]
    result = call(agent, TOOL, {'people': ['@_user_1', '@@_user_2', 'ou_wang'], 'message': ALARM})

    assert result.ok, result.output
    # 收件人只用 union_id；没有名字的人用占位符或顺序称呼，不露出编号。
    assert sent(feishu) == [('cli_notify', 'on_zhang'), ('cli_notify', 'on_zhao'), ('cli_notify', 'on_wang')]
    assert rows(result) == [('张三', 'sent'), ('@_user_2', 'sent'), ('第 3 位（姓名未知）', 'sent')]
    assert 'urgent' not in answer(result)['people'][0] and not feishu.rings()


@pytest.mark.parametrize('who,asker,allowed,ok', [
    (ADMIN, '', ('admin',), True), (ADMIN, '', ('ou_admin',), True), (ADMIN, '', ('ou_zhang',), False), (ADMIN, '', (), False),
    (ADMIN, 'ou_admin', ('admin',), True),
    (WANG, 'ou_wang', ('admin',), False), (WANG, 'ou_wang', ('admin', 'ou_wang'), True), (WANG, 'ou_wang', ('all',), True),
    # 群聊看提出请求的人，不看群。
    (GROUP, 'ou_wang', ('admin',), False), (GROUP, 'ou_wang', ('ou_wang',), True), (GROUP, 'ou_admin', ('admin',), True),
    (GROUP, 'ou_wang', ('oc_duty',), False),
    (OwnerIdentity.provider_user('wecom', 'wx-1'), '', ('admin', 'ou_wang'), False),
    (OwnerIdentity.provider_user('wecom', 'wx-1'), '', ('all',), True), (OwnerIdentity.local_user('alice'), '', ('admin',), False),
])
def test_only_allowed_people_see_the_tool(tmp_path, feishu, who, asker, allowed, ok):
    agent = make_agent(tmp_path, who, allowed)
    bind_admin_channel_identity(agent.home_paths.root, 'feishu', 'ou_admin')
    start_turn(agent, asker)
    available, reason = _availability(agent)
    assert available is ok
    if not ok:
        assert reason[0] == 'FEISHU_NOTIFY_NOT_ALLOWED' and 'feishu_notify_allowed_users' in reason[1]


def test_an_unreadable_binding_file_only_matters_when_it_decides(tmp_path, feishu):
    for allowed, ok in ((('admin',), True), (('ou_admin',), False)):
        agent = make_agent(tmp_path, ADMIN, allowed)
        file = bind_admin_channel_identity(agent.home_paths.root, 'feishu', 'ou_admin') and admin_channel_identities_path(agent.home_paths.root)
        file.write_text('{', encoding='utf-8')
        start_turn(agent)
        available, reason = _availability(agent)
        assert available is ok
        file.unlink()
    assert '核对不了管理员身份' in reason[1]


def test_a_group_run_without_a_requester_is_refused_and_a_disabled_binding_is_no_admin(tmp_path, feishu):
    agent = make_agent(tmp_path, GROUP, ('admin', 'ou_wang'), admin_channel_identity_enabled=False)
    bind_admin_channel_identity(agent.home_paths.root, 'feishu', 'ou_admin')
    start_turn(agent, 'ou_admin')
    assert _availability(agent)[0] is False
    agent._current_run_params = replace(agent._current_run_params, host_channel_actor=None)
    available, reason = _availability(agent)
    assert not available and '没有发起人' in reason[1]


def test_the_admins_identity_in_another_chat_app_counts_in_its_groups_too(tmp_path, feishu):
    agent = make_agent(tmp_path, OwnerIdentity.provider_group('wecom', 'g-1'), ('admin',))
    start_turn(agent)
    run = agent._current_run_params
    for user in ('wx-admin', 'wx-other'):
        actor = HostChannelActor(agent.home_paths.owner_id, run.task_attributes['conversation_thread_id'], run.request_id, 'wecom', 'g-1', user)
        agent._current_run_params = replace(run, host_channel_actor=actor)
        assert _availability(agent)[0] is False
    bind_admin_channel_identity(agent.home_paths.root, 'wecom', 'wx-admin')
    assert _availability(agent)[0] is False
    agent._current_run_params = replace(run, host_channel_actor=replace(actor, actor_id='wx-admin'))
    assert _availability(agent)[0] is True


@pytest.mark.parametrize('missing', [{'feishu_notify_app_id': ''}, {'feishu_notify_app_secret': ''}])
def test_without_a_notify_bot_the_tool_is_not_offered_and_the_reason_names_the_settings(tmp_path, feishu, missing):
    agent = make_agent(tmp_path, allowed=('all',), **missing)
    start_turn(agent)
    available, reason = _availability(agent)
    assert not available and reason[0] == 'FEISHU_NOTIFY_NOT_CONFIGURED'
    assert all(name in reason[1] for name in ('feishu_notify_app_id', 'feishu_notify_app_secret', '重启 Gateway'))
    assert not feishu.calls


def test_unknown_people_are_named_before_anything_is_sent(tmp_path, feishu, directory):
    agent = make_agent(tmp_path)
    start_turn(agent)
    refs = ['13800001234', '张三', '13600009999', 'nobody@company.com', '李四 13900005678', '@_user_1', ' ', '李四 139 0000 5678']
    result = call(agent, TOOL, {'people': refs, 'message': ALARM, 'urgent': ['phone']})

    assert not result.ok and result.error_code == 'FEISHU_NOTIFY_PERSON_NOT_FOUND' and result.effect_outcome == 'not_started'
    assert not sent(feishu) and not feishu.rings()
    report = answer(result)
    assert report['error'] == '有 7 人没能找到，所以一条都没有发'
    assert [row['person'] for row in report['problems']] == [
        '张三', '尾号 9999', 'n***@company.com', '李四 *******5678', '@_user_1', '', '李四 *** **** 5678']
    reasons = [row['reason'] for row in report['problems']]
    assert reasons[0] == '公司通讯录里没有叫“张三”的人，请给手机号或邮箱'
    assert '查不到这个手机号或邮箱' in reasons[1] and '可用范围' in reasons[2] and '只有飞书聊天里' in reasons[4]
    assert reasons[3] == reasons[5] == reasons[6] == '看不出要找谁。每项只写一个人的姓名、手机号或邮箱，不要把几样写在一起'
    assert not any(ref in result.output for ref in ('13600009999', 'nobody@company.com', '13900005678'))


def _group_members(*names):
    return 200, {'code': 0, 'data': {'items': [{'member_id': open_id, 'member_id_type': 'open_id', 'name': name} for open_id, name in names],
                                     'has_more': False, 'member_total': len(names)}}


def test_a_name_means_the_one_member_of_this_group_first_and_then_the_company(tmp_path, feishu, directory):
    directory['大叶子'] = _lookup('found', ('on_li', '大叶子'))
    directory['张三'] = _lookup('found', ('on_li', '张三'))
    directory['赵六（研发部）'] = _lookup('found', ('on_zhao', '赵六（研发部）'))
    agent = make_agent(tmp_path, GROUP, ('all',))
    start_turn(agent, 'ou_wang')
    feishu.script['members'] = [_group_members(('ou_wang', '王敏'), ('ou_zhang', '张三'), ('ou_x', '李四'), ('ou_y', '李四'))]
    result = call(agent, TOOL, {'people': ['@大叶子', '张三', '赵六（研发部）'], 'message': ALARM})
    assert result.ok and rows(result) == [('大叶子', 'sent'), ('张三', 'sent'), ('赵六（研发部）', 'sent')]
    assert sent(feishu) == [('cli_notify', who) for who in ('on_li', 'on_zhang', 'on_zhao')]
    # 群成员读不到、或 agent 机器人没有权限换编号时，照样由公司通讯录找到他。
    directory['李四'] = _lookup('found', ('on_li', '李四'))
    feishu.script['members'] = [(200, {'code': 99991672, 'msg': 'no scope'}), _group_members(('ou_zhang', '张三'))]
    feishu.script['user'] = [(400, {'code': 99991672, 'msg': 'no scope'})]
    assert rows(call(agent, TOOL, {'people': ['李四'], 'message': '第二件事'})) == [('李四', 'sent')]
    assert rows(call(agent, TOOL, {'people': ['张三'], 'message': '第三件事'})) == [('张三', 'sent')]
    assert [who for _app, who in sent(feishu)[3:]] == ['on_li', 'on_li']


def test_a_shared_name_lists_the_choices_and_a_directory_that_is_not_ready_says_when_to_come_back(tmp_path, feishu, directory):
    directory['张三'] = _lookup('ambiguous', ('on_zhang', '张三（研发部）'), ('on_li', '张三（市场部）'),
                               reason='有 2 个人叫这个名字：张三（研发部）、张三（市场部）。请连部门一起写，或给手机号、邮箱')
    directory['王五'] = _lookup('syncing', reason='公司通讯录正在第一次同步，请一分钟后再试')
    directory['赵六'] = _lookup('no_permission', reason='通知机器人没有开通按姓名找人的权限')
    directory['钱七'] = _lookup('unavailable', reason='连不上飞书，请稍后再试')
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['张三', '13800001234'], 'message': ALARM})
    assert result.error_code == 'FEISHU_NOTIFY_PERSON_NOT_FOUND' and not sent(feishu)
    assert answer(result)['problems'] == [{'person': '张三', 'reason': directory['张三'].reason}]
    for name, code, words in (('王五', 'FEISHU_DIRECTORY_SYNCING', '一分钟后再试'), ('赵六', 'FEISHU_APP_PERMISSION_REQUIRED', '没有开通'),
                              ('钱七', 'FEISHU_PROVIDER_UNAVAILABLE', '连不上飞书')):
        result = call(agent, TOOL, {'people': [name], 'message': ALARM})
        assert result.error_code == code and words in answer(result)['problems'][0]['reason'] and not sent(feishu)


def test_a_mention_only_counts_in_the_message_of_this_request(tmp_path, feishu):
    agent = make_agent(tmp_path, GROUP, ('ou_wang',))
    start_turn(agent, 'ou_wang', said='@_user_1 查一下 @_user_2 的班表', message_id='om_old')
    request = start_turn(agent, 'ou_wang', said='@_user_1 通知 @_user_10', message_id='om_new')
    lookup = message_with_mentions('om_new', [('@_user_1', 'ou_bot', '小助手'), ('@_user_10', 'ou_zhang', '张三')])
    feishu.script['om_new'] = [lookup] * 3
    result = call(agent, TOOL, {'people': ['@_user_2'], 'message': ALARM})
    assert answer(result)['problems'] == [{'person': '@_user_2', 'reason': '这次的消息里没有这个 @，请在本条消息里重新 @ 他，或给姓名、手机号、邮箱'}]
    # 机器人自己不是公司里的人，查不到就说明白。
    result = call(agent, TOOL, {'people': ['@_user_1', '@_user_10'], 'message': ALARM})
    assert [row['person'] for row in answer(result)['problems']] == ['@_user_1'] and '99992361' in result.output

    # 说完以后已经积累了几百条进度，这句话里的 @ 仍然找得到。
    thread_id = agent._current_run_params.host_channel_actor.source_thread_id
    for index in range(450):
        agent.conversation_store.messages.append({'thread_id': thread_id, 'role': 'assistant', 'content': f'进度 {index}', 'channel': 'feishu',
                                                  'metadata': {'gateway_request_id': request, 'conversation_request_id': request}})
    assert rows(call(agent, TOOL, {'people': ['@_user_10'], 'message': '第一件事'})) == [('张三', 'sent')]
    # 运行中补充的消息也算这次请求；同一个占位符指到两个人时不猜。
    agent.conversation_store.messages.append({
        'thread_id': thread_id, 'role': 'user', 'content': '还有 @_user_10 和 @_user_3',
        'channel': 'feishu', 'channel_message_id': 'om_added',
        'metadata': {'kind': 'active_turn_user_input', 'gateway_request_id': request}})
    feishu.script['om_added'] = [message_with_mentions('om_added', [('@_user_10', 'ou_zhao', '赵六'), ('@_user_3', 'ou_zhao', '赵六')])] * 2
    result = call(agent, TOOL, {'people': ['@_user_10'], 'message': ALARM})
    assert '指的不是同一个人' in answer(result)['problems'][0]['reason'] and len(sent(feishu)) == 1
    result = call(agent, TOOL, {'people': ['@_user_3'], 'message': ALARM})
    assert result.ok and rows(result) == [('赵六', 'sent')] and sent(feishu)[1:] == [('cli_notify', 'on_zhao')]


@pytest.mark.parametrize('people,endpoint,reply,code,words', [
    (['13800001234'], 'batch_get_id', (400, {'code': 99991672, 'msg': 'no scope'}), 'FEISHU_APP_PERMISSION_REQUIRED',
     ('通知机器人', 'contact:user.id:readonly', '99991672')),
    (['ou_zhang', 'ou_zhao'], 'user', (400, {'code': 99991672, 'msg': 'no scope'}), 'FEISHU_APP_PERMISSION_REQUIRED',
     ('agent 机器人', 'contact:contact.base:readonly')),
    (['@_user_1'], 'om_in_1', (200, {'code': 99991672, 'msg': 'no scope'}), 'FEISHU_APP_PERMISSION_REQUIRED', ('im:message:readonly',)),
    (['13800001234'], 'batch_get_id', lambda _call: None, 'FEISHU_PROVIDER_TRANSPORT_UNAVAILABLE', ('连不上飞书',)),
    (['13800001234'], 'auth', (200, {'code': 10014, 'msg': 'app secret invalid'}), 'FEISHU_PROVIDER_AUTH_UNAVAILABLE', ('App Secret',)),
])
def test_a_failed_lookup_says_who_must_do_what_and_sends_nothing(tmp_path, feishu, people, endpoint, reply, code, words):
    agent = make_agent(tmp_path, GROUP, ('all',))
    start_turn(agent, 'ou_wang', said='@_user_1 看一下')
    feishu.script[endpoint] = [reply]
    result = call(agent, TOOL, {'people': people, 'message': ALARM})
    assert not result.ok and result.error_code == code and not sent(feishu)
    problems = answer(result)['problems']
    assert len(problems) == len(people) and all(word in row['reason'] for word in words for row in problems)
    # 权限或网络的问题对每个人都一样，不逐个去试。
    assert len(feishu.of(endpoint)) == 1


def test_one_person_out_of_range_does_not_stop_the_others(tmp_path, feishu):
    feishu.script['send'] = [(400, {'code': 230013, 'msg': 'out of range'}), 'usual']
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['13800001234', '13700001234'], 'message': ALARM, 'urgent': ['sms']})

    assert result.ok and answer(result) == {'ok': True, 'summary': '共 2 人：1 人已发出，1 人没有发出去', 'people': [
        {'person': '尾号 1234（第 1 位）', 'status': 'not_sent', 'reason': '对方不在机器人的可用范围内，或已离职',
         'urgent': {'sms': '短信加急没发出去：消息没有送达'}},
        {'person': '尾号 1234（第 2 位）', 'status': 'sent', 'urgent': {'sms': '短信加急已发出'}}]}
    assert [ring[-1] for ring in feishu.rings()] == [('on_zhao',)]


def test_used_up_quota_and_missing_permission_are_told_with_what_to_do_and_do_not_undo_the_message(tmp_path, feishu):
    feishu.script['urgent_phone'] = [(400, {'code': 230024, 'msg': 'quota'}), lambda _call: None]
    feishu.script['urgent_sms'] = [(400, {'code': 230027, 'msg': 'no permission'})]
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['13800001234', 'li@company.com'], 'message': ALARM, 'urgent': ['phone', 'sms']})
    report = answer(result)

    assert result.ok and report['summary'] == '共 2 人：2 人已发出'
    assert [row['urgent'] for row in report['people']] == [
        {'sms': '短信加急没发出去：飞书应用没有开通这种加急的权限，或这是外部群', 'phone': '电话加急没打出去：公司的加急额度用完了'},
        {'sms': '短信加急已发出', 'phone': '电话加急没有得到答复，可能已经提醒过对方，不会再重复'}]
    assert [step.rsplit('（', 1)[1] for step in report['next_steps']] == ['FEISHU_APP_PERMISSION_REQUIRED）', 'URGENT_QUOTA_EXHAUSTED）']
    assert len(feishu.of('urgent_phone')) == 2


def test_nobody_is_told_twice_when_the_call_or_the_list_is_repeated(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    first = {'people': ['13800001234'], 'message': ALARM, 'urgent': ['phone', 'phone']}
    results = [call(agent, TOOL, first) for _ in range(2)]
    assert [rows(result) for result in results] == [[('尾号 1234', 'sent')]] * 2
    assert len(sent(feishu)) == len(feishu.rings()) == 1
    # 补了一个人再来：已经通知过的人不会再收到、再响，结果照实列出。
    result = call(agent, TOOL, {**first, 'people': ['13800001234', 'li@company.com'], 'urgent': ['phone']})
    assert rows(result) == [('尾号 1234', 'sent'), ('l***@company.com', 'sent')]
    assert sent(feishu) == [('cli_notify', 'on_zhang'), ('cli_notify', 'on_li')]
    assert [ring[-1] for ring in feishu.rings()] == [('on_zhang',), ('on_li',)]
    # 用户下一次请求同样的事，是新的一次通知。
    start_turn(agent)
    assert call(agent, TOOL, first).ok and len(sent(feishu)) == 3


class _Killed(BaseException):
    """进程在这一刻被杀掉：后面的代码都没有机会运行。"""


def test_after_a_crash_the_same_call_finishes_the_rest_and_repeats_nothing(tmp_path, feishu, monkeypatch):
    agent = make_agent(tmp_path)
    start_turn(agent, request='req-crash')
    arguments = {'people': ['13800001234', 'li@company.com', '13700001234'], 'message': ALARM, 'urgent': ['app', 'phone']}
    real = feishu_adapter._request_urgent

    def killed_after_the_call(request, timeout):
        answered = real(request, timeout)
        if len(feishu.rings()) == 3:
            # 第二个人的应用内加急已经响了，结果还没来得及记下。
            raise _Killed
        return answered

    monkeypatch.setattr(feishu_adapter, '_request_urgent', killed_after_the_call)
    with pytest.raises(_Killed):
        call(agent, TOOL, arguments, call_id='call-crash')
    monkeypatch.setattr(feishu_adapter, '_request_urgent', real)

    restarted = make_agent(tmp_path)
    start_turn(restarted, request='req-crash')
    result = call(restarted, TOOL, arguments, call_id='call-crash')
    assert result.ok, result.output
    assert sent(feishu) == [('cli_notify', 'on_zhang'), ('cli_notify', 'on_li'), ('cli_notify', 'on_zhao')]
    assert [(ring[2], ring[-1][0]) for ring in feishu.rings()] == [
        ('app', 'on_zhang'), ('phone', 'on_zhang'), ('app', 'on_li'), ('phone', 'on_li'), ('app', 'on_zhao'), ('phone', 'on_zhao')]
    assert [row['urgent']['app'] for row in answer(result)['people']] == [
        '应用内加急已发出', '应用内加急没有得到答复，可能已经提醒过对方，不会再重复', '应用内加急已发出']


def test_fifty_people_get_one_message_each_after_one_lookup(tmp_path, feishu):
    feishu.people = [person(f'p{index:02}', f'1350000{index:04}') for index in range(50)]
    agent = make_agent(tmp_path)
    start_turn(agent)
    people = [row['mobile'] for row in feishu.people]
    result = call(agent, TOOL, {'people': people, 'message': ALARM, 'urgent': ['phone']})

    assert answer(result)['summary'] == '共 50 人：50 人已发出'
    assert sent(feishu) == [('cli_notify', row['union_id']) for row in feishu.people] and len(feishu.rings()) == 50
    assert len(feishu.of('batch_get_id')) == len(feishu.of('auth')) == 1
    # 发完一个人（消息、加急）才轮到下一个，不并着发：每人两次飞书往返，自然到不了飞书每秒 50 条的上限。
    told = [call for call in feishu.calls if call.endpoint not in ('auth', 'batch_get_id')]
    assert len(told) == 100 and all(message.endpoint == told[0].endpoint and ring.endpoint == told[1].endpoint
                                    for message, ring in zip(told[::2], told[1::2], strict=True))
    assert told[0].endpoint != told[1].endpoint
    too_many = call(agent, TOOL, {'people': [*people, '13800001234'], 'message': ALARM})
    assert not too_many.ok and too_many.error_code == 'TOOL_INVALID_ARGUMENTS' and len(sent(feishu)) == 50


def test_the_same_person_written_twice_gets_one_message(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['13800001234', 'Zhang@company.com', ' 13800001234 '], 'message': ALARM})
    assert rows(result) == [('尾号 1234 / Z***@company.com / 尾号 1234', 'sent')] and sent(feishu) == [('cli_notify', 'on_zhang')]


def test_ask_mode_shows_who_and_how_before_anything_happens(tmp_path, feishu):
    agent = make_agent(tmp_path)
    execute_approval_mode_operation(agent.home_paths, 'set', 'ask')
    start_turn(agent)
    result = call(agent, TOOL, {'people': ['13800001234', 'li@company.com'], 'message': ALARM, 'urgent': ['phone']})
    assert result.status == 'approval_required' and not feishu.calls

    from agent_py_agent.agent.tooling.result_display import tool_invocation_summary

    shown = tool_invocation_summary(TOOL, {'people': ['13800001234', 'li@company.com', '@_user_2'], 'urgent': ['phone', 'sms']})
    assert shown == '短信加急、电话加急，3 人：尾号 1234、l***@company.com、@_user_2'
    # 参数写错类型时不报错也不露号码；随后的校验会拒绝它。
    for wrong in ('phone', True, 3):
        assert tool_invocation_summary(TOOL, {'people': '13800001234', 'urgent': wrong}) == ''
        assert call(agent, TOOL, {'people': ['13800001234'], 'message': ALARM, 'urgent': wrong}).failure_stage == 'validation'
    approved = execute_approved_registry_test_call(
        agent.tools, TOOL, {'people': ['13800001234'], 'message': ALARM}, register_with=agent, run_id=agent._current_run_params.run_id,
        trusted_run_context={'run_scope': {'request_id': agent._current_run_params.request_id, 'task_id': agent._current_run_params.task_id}})
    assert approved.ok and sent(feishu) == [('cli_notify', 'on_zhang')]


def test_a_stop_in_the_middle_tells_who_was_not_notified(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    token = CancellationToken()

    def stop(_call):
        token.cancel('user')
        return 'usual'

    feishu.script['send'] = [stop]
    from agent_py_agent.agent.common.cancellation import bind_cancellation_token

    tool = agent.tools.tools[TOOL]
    with bind_cancellation_token(token):
        outcome = tool.execute({'people': ['13800001234', 'li@company.com'], 'message': ALARM, '__run_scope': {'request_id': 'req-stop'}})
    assert outcome.ok and json.loads(outcome.output)['people'] == [
        {'person': '尾号 1234', 'status': 'sent'}, {'person': 'l***@company.com', 'status': 'not_sent', 'reason': '用户停止了这次操作，没有发给他'}]


def test_when_nobody_gets_it_the_call_fails_and_says_whether_it_may_have_arrived(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    feishu.script['send'] = [(400, {'code': 230013, 'msg': 'out of range'})]
    refused = call(agent, TOOL, {'people': ['13800001234'], 'message': ALARM})
    assert (refused.ok, refused.error_code, refused.effect_outcome) == (False, 'CHANNEL_RECIPIENT_REJECTED', 'not_started')
    feishu.script['send'] = [lambda _call: None] * 3
    unclear = call(agent, TOOL, {'people': ['li@company.com'], 'message': ALARM, 'urgent': ['app']})
    assert (unclear.ok, unclear.effect_outcome) == (False, 'unknown') and not feishu.rings()
    # 结果不明时执行层会说明"不确定、不自动重做"，原结果附在里面。
    assert json.loads(answer(unclear)['reported_output_preview'])['people'] == [{'person': 'l***@company.com', 'status': 'unknown', 'reason': '可能已经收到，不会自动重发',
                                          'urgent': {'app': '应用内加急没发出去：消息没有送达'}}]


def test_a_wrong_secret_is_told_as_what_it_is(tmp_path, feishu):
    agent = make_agent(tmp_path)
    start_turn(agent)
    # 找到人之后访问凭证过期，而 App Secret 已经在飞书后台换掉：说清楚是凭证被拒，不只是"发送失败"。
    feishu.script['auth'] = [(200, {'code': 0, 'tenant_access_token': 't-cli_notify', 'expire': 0})]
    feishu.script['batch_get_id'] = [lambda _call: feishu.apps.update(cli_notify='changed') or 'usual']
    result = call(agent, TOOL, {'people': ['13800001234'], 'message': ALARM})
    assert not result.ok and result.effect_outcome == 'not_started'
    assert 'App ID 或 App Secret' in answer(result)['people'][0]['reason']


def test_credentials_of_this_turn_never_reach_other_people(tmp_path, feishu, monkeypatch):
    class Masked:
        def public_text(self, text):
            return text.replace('p@ss-word', '[已遮蔽]')

    monkeypatch.setattr(notify_people_tool, 'active_credential_redactions', lambda _agent, _scope: (Masked(),))
    agent = make_agent(tmp_path)
    start_turn(agent)
    assert call(agent, TOOL, {'people': ['13800001234'], 'message': '密码是 p@ss-word'}).ok
    body = feishu.of('send')[0].body['content']
    assert 'p@ss-word' not in body and '已遮蔽' in json.dumps(json.loads(body), ensure_ascii=False)


def test_a_call_that_cannot_be_keyed_is_logged_without_the_people(tmp_path, feishu, caplog):
    agent = make_agent(tmp_path)
    start_turn(agent)
    # 模型偶尔会写出半个表情符号，这次调用编不出去重键，日志会带上参数。
    result = call(agent, TOOL, {'people': ['13800001234'], 'message': '数据库挂了 \ud83d'})
    assert not result.ok and not feishu.calls
    assert 'arguments_head' in caplog.text and '[已隐藏]' in caplog.text


def test_a_subagent_acts_for_its_owner_but_a_delegated_task_cannot_go_around_its_conversation(tmp_path, feishu, monkeypatch):
    from agent_py_agent.agent.conversation.im_delegation import prepare_delegated_execution
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )
    from agent_py_agent.tests import test_im_delegation_runtime as fixtures

    feishu.people.append(person('a', '13800008888'))
    owned = make_agent(tmp_path, allowed=('all',))
    monkeypatch.setitem(fixtures.runtime_fixture.__globals__, 'SimpleAgent', lambda *_args, **_options: owned)
    agent, params, _task, _context, source = fixtures.runtime_fixture(tmp_path, monkeypatch)
    prepare_delegated_execution(agent, params)
    child = agent.subagents.list_runs()[0]
    assert 'send_message' not in child.allowed_tools and TOOL in child.allowed_tools
    active = agent.subagents.lifecycle.prepare_runner_attempt(child.id)

    def notify(people):
        outcome = agent.tools.tools[TOOL].execute({'people': people, 'message': ALARM, '__run_scope': {'request_id': 'req-child'}})
        return outcome.error_code, json.loads(outcome.output)

    previous = set_current_subagent_context(agent, run_id=child.id, attempt_id=active.runner_active_attempt_id)
    try:
        # 提出请求的人是 ou_a：换成他的手机号也一样不能直接发给他，别人可以通知。
        code, report = notify(['13800001234', '13800008888'])
        assert code == 'CHANNEL_TARGET_OUT_OF_SCOPE' and '委派结果须交回原主会话通知' in report['error'] and not sent(feishu)
        assert notify(['13800001234'])[1]['ok'] and sent(feishu) == [('cli_notify', 'on_zhang')]
        feishu.script['user'] = [(400, {'code': 99991672, 'msg': 'no scope'})]
        code, report = notify(['li@company.com'])
        assert code == 'CHANNEL_TARGET_OUT_OF_SCOPE' and 'contact:contact.base:readonly' in report['error'] and len(sent(feishu)) == 1

        root = agent.conversation_store.tasks.bind({'task_id': 'ordinary-root', 'thread_id': source.thread_id, 'status': 'active'})
        ordinary = agent.subagents.create_run(goal='普通工作', root_id=root.task_id, parent_id=root.task_id, owner=agent.home_paths.owner_id,
                                              attributes={'conversation_thread_id': source.thread_id})
        set_current_subagent_context(agent, run_id=ordinary.id)
        assert notify(['13800008888'])[1]['ok'] and sent(feishu)[-1] == ('cli_notify', 'on_a')
    finally:
        restore_current_subagent_context(agent, previous)


class _ChildModel(_TestNativeBackend):
    """子代理的模型：先通知别人，再给本人发一条，最后收尾。"""

    name = 'notify_child_model'

    def __init__(self):
        self.steps = [('notify_people', {'people': ['13800001234'], 'message': ALARM, 'urgent': ['phone']}),
                      ('send_message', {'message': '已经通知了值班的人'})]

    def generate(self, prompt, on_chunk=None, **kwargs):
        if not self.steps:
            return ModelResponse(text='都通知好了。', backend=self.name)
        name, arguments = self.steps.pop(0)
        return ModelResponse(text='', backend=self.name, tool_use_blocks=[{'id': f'call-{name}', 'name': name, 'input': arguments}])


def test_a_real_subagent_run_notifies_others_and_its_owner(tmp_path, feishu, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration import lifecycle

    monkeypatch.setattr(lifecycle, 'auto_start_tasks', lambda *_args: {'status': 'started by the test'})
    agent = make_agent(tmp_path, WANG, ('ou_wang',))
    start_turn(agent, 'ou_wang', chat='oc_direct')
    created = agent.tools.tools['create_subagents'].execute({'items': [{'goal': '查一下数据库，把结果通知值班的人'}]})
    child = agent.subagents.list_runs()[0]
    assert created.ok and {TOOL, 'send_message'} <= set(child.allowed_tools)
    agent.backend = _ChildModel()
    agent.run_subagent(child.id, dry_run=False, probe=False)
    assert sent(feishu) == [('cli_notify', 'on_zhang'), ('cli_agent', 'ou_wang')]
    assert [ring[:1] + ring[2:3] + ring[-1] for ring in feishu.rings()] == [('cli_notify', 'phone', 'on_zhang')]


def test_everyday_words_lead_the_model_to_the_right_tool(tmp_path, feishu):
    agent = make_agent(tmp_path, WANG, ('all',))
    start_turn(agent, 'ou_wang')

    def first(words):
        return agent.tools.tools['tool_search'].execute({'query': words, 'limit': 5}).result_envelope['tool_search']['loaded_tool_names'][0]

    assert [first(words) for words in ('通知大叶子', '给张三打电话', '短信通知值班的人', '通知别人')] == [TOOL] * 4
    assert [first(words) for words in ('打电话叫我', '加急提醒我', '短信提醒我')] == ['send_message'] * 3


def test_background_runs_and_subagents_may_use_it_for_their_owner():
    from agent_py_agent.agent.conversation.background_tool_policy import (
        background_tool_policy_decision,
    )
    from agent_py_agent.agent.subagents.role_templates import ROLE_BASE_TOOLS

    assert TOOL in ROLE_BASE_TOOLS and TOOL in background_tool_policy_decision().allowed_tools
