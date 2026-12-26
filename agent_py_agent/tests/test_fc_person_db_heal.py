"""个人运行库受损后，监控照常回原聊天，拿不准时只告诉本人原因。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.contracts.local_channel import LOCAL_AGENT_USER_ID
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.channels import DeliveryContext
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_threads import (
    _clear_cached_threads,
    _evict_binding_cache_for_path,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
from agent_py_agent.agent.io.sqlite_pool import open_budgeted_sqlite
from agent_py_agent.agent.io.sqlite_probe import _require_no_local_database_handles
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import (
    retire_idle_runtime_connections,
    sqlite_wakeup,
)
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs
from agent_py_agent.agent.scheduler.execution import prepare_execution, validate_delivery_origin
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.identity_store import ProviderIdentityRecord
from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id
from agent_py_agent.tests.support.home_records import seed_provider_identity
from agent_py_agent.tests.test_group_authorization import grant_synthetic_group_monitor_capability
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery

KEPT_VIEW = False  # 要破坏的就是库，不能让文件视图替测试打开它。


# 函数用途: 同一台隔离网关上的不同用户，只有模型和外发用替身。
def _start(tmp_path, kind):
    subject = {'user': 'ou_home', 'group': 'oc_group', 'witness': 'ou_witness', 'main': 'main'}[kind]
    config = AgentConfig(my_agent_home=str(tmp_path / 'home'), enable_tools=False, enable_plugins=False,
        orphan_supervision_interval_seconds=0, my_agent_owner_provider='local' if kind == 'main' else 'feishu',
        my_agent_owner_kind='user' if kind == 'witness' else kind, my_agent_owner_id=subject)
    agent = SimpleAgent(config, tmp_path)
    agent._capability_config_runtime_snapshot = SimpleNamespace(config=CapabilityConfig(im_scheduled_tasks_background=True))
    agent.backend = _Backend()
    channels = agent.delivery_service = _RetryDelivery()
    channels.status = 'not_applicable' if kind == 'main' else 'sent'
    store, home = agent.conversation_store, agent.home_paths
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': agent.scheduler_service})
    return SimpleNamespace(agent=agent, repo=agent.scheduler_repository, store=store, home=home,
        db=home.owner_home_dir / 'runtime.db', scheduler=scheduler, sent=channels.attempts)


# 函数用途: 让截断切到真实格式的会话页，旧会话不能被拿来顶替监控来源。
def _old_threads(case, count=2048):
    thread = ConversationThread(thread_id='old', canonical_user_id=case.home.owner_id, owner_id=case.home.owner_id,
        owner_home=str(case.home.owner_home_dir), created_at=100, updated_at=101)
    path = case.store.storage.thread_path
    kept_files.active_ref(path(thread.thread_id))
    payload = thread.to_dict()
    with kept_files.transaction(case.home.owner_home_dir, scope='user'):
        for i in range(count):
            tid = f'thread-old-{i}'
            kept_files.write(path(tid), json.dumps({**payload, 'thread_id': tid}).encode())


# 函数用途: 登记合成身份，走普通第一句话的建档入口。
def _chat(case, kind):
    subject = case.home.owner_id.split('/')[-1]
    if kind != 'main':
        seed_provider_identity(case.home, ProviderIdentityRecord(provider='feishu', provider_subject_id=subject,
            owner_kind=case.home.owner_kind, owner_id=subject))
    actor = 'ou_creator' if kind == 'group' else LOCAL_AGENT_USER_ID if kind == 'main' else subject
    identity = {'channel': 'tui' if kind == 'main' else 'feishu', 'channel_user_id': actor,
        'channel_conversation_id': {'main': 'default', 'group': subject, 'user': 'oc_private', 'witness': 'oc_other'}[kind]}
    thread = case.store.threads.get_or_create({**identity, 'canonical_user_id': actor,
        'owner_id': case.home.owner_id, 'owner_home': str(case.home.owner_home_dir)})
    return thread, identity


# 函数用途: 通过正式工具创建向来源会话报告的监控。
def _monitor(case, thread, identity, *, mode='followup'):
    agent = case.agent
    actor = actor_from_scope(agent, SimpleNamespace(**identity), thread.thread_id, 'create')
    agent._current_run_params = SimpleNamespace(request_id='create', task_id='', host_channel_actor=actor,
        task_attributes={'conversation_thread_id': thread.thread_id})
    if case.home.owner_kind == 'group':
        grant_synthetic_group_monitor_capability(agent, actor, members={actor.actor_id})
    created = ScheduleTool(agent).execute({'action': 'create', 'name': '水位提醒', 'prompt': '检查水位',
        'description': '每十分钟向本聊天报告水位', 'schedule_kind': 'every', 'every_seconds': 600,
        'delivery': {'mode': 'origin'}, 'execution': {'mode': mode}})
    assert created.ok, created.output
    return case.repo.get_job(json.loads(created.output)['job']['job_id'])


# 函数用途: 所有数据库连接都关好以后，离线破坏这一户的一行、半个文件或会话所在表的根页。
def _damage(case, damage, source):
    path = case.store.storage.bindings_path
    assert kept_files.resolve_kept_path(path).family.name == 'user_ws_conv_channel_bindings'
    if damage == 'bad':
        kept_files.write(path, b'{')
    if damage in ('missing', 'both'):
        kept_files.remove(path)
    if damage == 'both':
        kept_files.remove(case.store.storage.thread_path(source.thread_id))
    kept_files.close_connections(case.home.owner_home_dir, scope='user')
    _clear_cached_threads()
    _evict_binding_cache_for_path(str(path))
    assert retire_idle_runtime_connections(case.db)
    with closing(open_budgeted_sqlite(case.db)) as db:
        assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
        size = db.execute('PRAGMA page_size').fetchone()[0]
        root = db.execute("SELECT rootpage FROM sqlite_master WHERE type='table' AND name='kept_files'").fetchone()[0]
    _require_no_local_database_handles(case.db)
    if damage == 'half':
        os.truncate(case.db, case.db.stat().st_size // 2)
    if damage == 'root':
        with case.db.open('r+b') as stream:
            stream.seek(size * (root - 1))
            stream.write(bytes(size))


# 函数用途: 同一到期点再扫一遍，检查外发、历史和旁观者三处都没有重投。
@pytest.mark.parametrize('kind', ['user', 'group'])
@pytest.mark.parametrize('damage', ['bad', 'missing', 'half', 'root', 'both'])
def test_next_round_reaches_only_the_original_chat_once(tmp_path, kind, damage):
    witness = _start(tmp_path, 'witness')
    other, _ = _chat(witness, 'witness')
    original = _start(tmp_path, kind)
    _old_threads(original)
    thread, identity = _chat(original, kind)
    job = _monitor(original, thread, identity)
    original.scheduler.tick(now=job['next_run_at'])
    [(first, _, _)] = original.sent
    assert first.target == ('oc_group' if kind == 'group' else 'ou_home')
    due = original.repo.get_job(job['job_id'])['next_run_at']
    _damage(original, damage, thread)
    case = _start(tmp_path, kind)
    case.scheduler.tick(now=due)
    case.scheduler.tick(now=due)
    witness.scheduler.tick(now=due)
    assert not witness.sent and not witness.store.messages.recent(other.thread_id)
    history, errors = case.repo.history(job_id=job['job_id'])
    assert not errors
    assert len(case.sent) == 1, [(r['status'], r['error_code'], r['delivery_status']) for r in history]
    [(sent, envelope, _)] = case.sent
    assert (sent.channel, sent.target) == (first.channel, first.target)
    assert '已按计划完成' in envelope.content and len(case.agent.backend.prompts) == 1
    assert len(history) == 2 and all(row['delivery_status'] == 'sent' for row in history)
    assert case.store.threads.resolve(**identity).thread_id == sent.thread_id
    if damage in ('half', 'root'):
        assert list(case.db.parent.glob('runtime.db.damaged-*'))
    if damage in ('both', 'root'):
        assert sent.thread_id != first.thread_id
    if damage in ('bad', 'missing'):
        assert sent.thread_id == first.thread_id


# 函数用途: 只数当前线程实际调用的文件和数据库操作。
@contextmanager
def _looks():
    counts = Counter()
    prior = sys.getprofile()

    # 函数用途: 记录文件访问、SQLite 语句和有没有走进找回会话的代码，不替换读写函数。
    def count(frame, event, func):
        if event == 'call' and frame.f_code.co_name in ('_rebuild_bindings', '_scan_bindings', 'reopened_draft', 'creator_notice_route'):
            counts['recovery'] += 1
        if event != 'c_call':
            return
        if func is sqlite3.connect:
            counts['opens'] += 1
        elif func in (os.stat, os.lstat, os.fstat, os.open, open, os.listdir, os.scandir, os.readlink):
            counts['files'] += 1
        elif func.__name__ in ('execute', 'executemany', 'executescript') and isinstance(
                func.__self__, (sqlite3.Connection, sqlite3.Cursor)):
            counts['sql'] += 1

    sys.setprofile(count)
    try:
        yield counts
    finally:
        sys.setprofile(prior)


# 函数用途: 用基线上的固定读写次数卡住正常提问和发送前核验。
@pytest.mark.parametrize('kind', ['user', 'group', 'main'])
def test_healthy_access(tmp_path, kind):
    case = _start(tmp_path, kind)
    _old_threads(case)
    thread, identity = _chat(case, kind)
    with sqlite_connection_scope(True), sqlite_wakeup():
        assert case.store.threads.resolve(**identity) == thread
        with _looks() as reads:
            assert case.store.threads.resolve(**identity) == thread
        assert reads == Counter(files=0, sql=3)
    if kind == 'main':
        return
    job = _monitor(case, thread, identity)
    case.agent.scheduler_service.enqueue_ready_runs(now=job['next_run_at'])
    signal, = case.store.wakes.pending()
    request = BackgroundRunRequest(thread_id=signal.thread_id, task_id=signal.root_task_id, reason=signal.reason)
    context = DeliveryContext(thread_id=thread.thread_id, channel='feishu', target='oc_group' if kind == 'group' else 'ou_home')
    with sqlite_connection_scope(True), sqlite_wakeup():
        assert validate_delivery_origin(case.agent, request, context)
        with _looks() as sends:
            assert validate_delivery_origin(case.agent, request, context)
        # 摸文件的次数各系统不同（目录逐级打开的方式不一样），这里只认：库里 3 次，而且一步也没走进找回会话的代码。
        assert (sends['sql'], sends['recovery']) == (3, 0)
    assert not validate_delivery_origin(case.agent, request, replace(context, target='ou_witness'))


# 函数用途: 只用本人的已发表会话，按每条绑定的活跃时间胜出，坏行和别的工作区都不参与。
@pytest.mark.parametrize('kind', ['main', 'user', 'group'])
@pytest.mark.parametrize('damage', ['bad', 'missing'])
def test_rebuild_whole_workspace_once(tmp_path, kind, damage):
    case = _start(tmp_path, kind)
    origin, identity = _chat(case, kind)
    _old_threads(case)
    other_id = {**identity, 'channel_conversation_id': 'different'}
    other = case.store.threads.get_or_create({**other_id, 'canonical_user_id': origin.canonical_user_id,
        'owner_id': origin.owner_id, 'owner_home': origin.owner_home})
    store = case.store
    fresh = ConversationStore(store.storage.root.parents[1] / 'separate' / 'conversations')
    separate = fresh.threads.get_or_create({**identity, 'canonical_user_id': origin.canonical_user_id,
        'owner_id': origin.owner_id, 'owner_home': origin.owner_home, 'now': origin.updated_at + 10})
    for name, changes in (
        ('older', {}), ('wrong-home', {'owner_home': 'elsewhere'}),
        ('wrong-id', {'owner_id': 'providers/feishu/users/ou_witness'}),
        ('unpublished', {'metadata': {'predecessor_thread_id': origin.thread_id}}),
    ):
        stamp = origin.updated_at + (-5 if name == 'older' else 5)
        binding = replace(origin.channel_bindings[0], thread_id=name, last_active_at=stamp)
        store.threads.write(replace(origin, thread_id=name, channel_bindings=(binding,),
            updated_at=origin.updated_at + 20, **changes))
    kept_files.write(store.storage.thread_path('broken'), b'{')
    _damage(case, damage, origin)
    reopened = _start(tmp_path, kind)
    threads = reopened.store.threads
    current, error = threads.resolve_report(**identity)
    assert not error and current == origin
    path = store.storage.bindings_path
    assert set(json.loads(kept_files.read(path)).values()) == {origin.thread_id, other.thread_id}
    revision = kept_files.stat(path).revision
    assert threads.resolve(**other_id) == other
    assert fresh.threads.resolve(**identity) == separate
    assert threads.resolve(**{**identity, 'channel_user_id': 'stranger'}) is None
    assert kept_files.stat(path).revision == revision


# 函数用途: 第一轮前连来源也丢了，只向本人另一个已核实的私聊提醒一次，不能把结果改投过去。
def test_unproven_origin_tells_owner_once_and_shows_reason(tmp_path):
    original = _start(tmp_path, 'user')
    _old_threads(original)
    thread, identity = _chat(original, 'user')
    job = _monitor(original, thread, identity)
    kept_files.remove(original.store.storage.thread_path(job['thread_id']))
    _damage(original, 'both', thread)
    case = _start(tmp_path, 'user')
    owner_chat = {**identity, 'channel_conversation_id': 'oc_verified'}
    owner = case.store.threads.get_or_create({**owner_chat, 'canonical_user_id': thread.canonical_user_id,
        'owner_id': thread.owner_id, 'owner_home': thread.owner_home})
    for _ in range(2):
        due = case.repo.get_job(job['job_id'])['next_run_at']
        case.scheduler.tick(now=due)
        case.scheduler.tick(now=due + 1)
    assert not case.agent.backend.prompts
    [(context, envelope, _)] = case.sent
    assert (context.target, context.thread_id) == ('ou_home', owner.thread_id)
    assert envelope.content.count('。') == 1 and '水位提醒' in envelope.content
    assert '原聊天' in envelope.content and '请' in envelope.content and '已按计划完成' not in envelope.content
    scope = GatewayControlScope('ou_home', 'feishu', 'oc_verified', metadata={'channel_chat_type': 'p2p'},
        resolved_owner=owner_identity_from_owner_id(owner.owner_id))
    for text in ('/schedule', '/schedule ' + job['alias']):
        result = execute_schedule_control(case.agent, parse_conversation_control(text), scope)
        assert result.ok and '原聊天' in result.message
    actor = actor_from_scope(case.agent, SimpleNamespace(**owner_chat), owner.thread_id, 'read')
    case.agent._current_run_params = SimpleNamespace(request_id='read', task_id='', host_channel_actor=actor,
        task_attributes={'conversation_thread_id': owner.thread_id})
    for request in ({'action': 'list'}, {'action': 'get', 'job_id': job['job_id']}):
        result = ScheduleTool(case.agent).execute(request)
        assert result.ok, result.output
        payload = json.loads(result.output)
        row = payload['job'] if request['action'] == 'get' else payload['jobs'][0]
        assert '原聊天' in row['last_error_message']
    history, errors = case.repo.history(job_id=job['job_id'])
    assert not errors and len(history) == 2 and all('原聊天' in row['error_message'] for row in history)


# 函数用途: 第一轮前整个会话表损坏，没有别的对话也只通知登记过的本人或原群创建人。
@pytest.mark.parametrize('kind', ['user', 'group'])
def test_no_chat_remains_only_the_creator_gets_the_notice(tmp_path, kind):
    case = _start(tmp_path, kind)
    _old_threads(case)
    thread, identity = _chat(case, kind)
    job = _monitor(case, thread, identity)
    _damage(case, 'root', thread)
    for n in range(2):
        case = _start(tmp_path, kind)
        due = case.repo.get_job(job['job_id'])['next_run_at']
        case.scheduler.tick(now=due)
        case.scheduler.tick(now=due + 1)
        assert not case.agent.backend.prompts
        assert not case.store.threads.resolve(**identity)
        if n == 0:
            [(sent, message, _)] = case.sent
            assert sent.target == identity['channel_user_id']
            assert '水位提醒' in message.content and '原聊天' in message.content and message.content.count('。') == 1
        else:
            assert not case.sent


# 函数用途: 在唤醒前损坏时，直接使用本轮已经冻结的来源；下次重启再到期仍然发送一次。
@pytest.mark.parametrize('kind,mode', [('user', 'followup'), ('group', 'isolated')])
def test_current_queued_proof_survives_repeat_damage(tmp_path, kind, mode):
    case = _start(tmp_path, kind)
    _old_threads(case)
    source, identity = _chat(case, kind)
    job = _monitor(case, source, identity, mode=mode)
    due = job['next_run_at']
    [queued] = case.repo.reserve_due_runs(now=due)
    frozen = prepare_execution(case.agent.scheduler_service, queued, now=due)
    assert frozen['execution_context']['origin_thread_id'] == source.thread_id
    for damage in ('root', 'both'):
        _damage(case, damage, source)
        case = _start(tmp_path, kind)
        case.scheduler.tick(now=due)
        case.scheduler.tick(now=due)
        [(sent, message, _)] = case.sent
        assert sent.target == ('oc_group' if kind == 'group' else 'ou_home')
        assert '已按计划完成' in message.content
        assert sent.thread_id != source.thread_id
        source = case.store.threads.resolve(**identity)
        assert sent.thread_id == source.thread_id
        due = case.repo.get_job(job['job_id'])['next_run_at']


# 函数用途: 冻结记录与创建人、原会话或原群冲突时，不能向旁观者或别的聊天发送结果。
@pytest.mark.parametrize('kind,changed', [
    ('user', {'channel_user_id': 'ou_witness'}),
    ('user', {'thread_id': 'other'}),
    ('group', {'channel_conversation_id': 'oc_different'}),
    ('group', {'channel_user_id': 'ou_witness'}),
])
def test_conflicting_frozen_address_never_authorizes_a_result(tmp_path, kind, changed):
    witness = _start(tmp_path, 'witness')
    other, _ = _chat(witness, 'witness')
    case = _start(tmp_path, kind)
    _old_threads(case)
    thread, identity = _chat(case, kind)
    job = _monitor(case, thread, identity)
    due = job['next_run_at']
    [queued] = case.repo.reserve_due_runs(now=due)
    binding = {**thread.channel_bindings[0].to_dict(), **changed}
    case.repo.prepare_run_context(queued['run_id'], {'origin_thread_id': thread.thread_id,
        'origin_bindings': [binding], 'defined_model_policy': 'inherit',
        'source_selection_revision': thread.model_selection_revision})
    _damage(case, 'root', thread)
    case = _start(tmp_path, kind)
    case.scheduler.tick(now=due)
    witness.scheduler.tick(now=due)
    assert not witness.sent and not witness.store.messages.recent(other.thread_id)
    assert not case.agent.backend.prompts
    assert all(context.target == identity['channel_user_id'] and '已按计划完成' not in envelope.content
               for context, envelope, _ in case.sent)
    history, errors = case.repo.history(job_id=job['job_id'])
    assert not errors and len(history) == 1 and '原聊天' in history[0]['error_message']


# 函数用途: 先写原聊天，再写大量历史，截断后保留下来的老行必须继续沿用，不能一律另开。
def test_cut_with_readable_origin_keeps_its_identity(tmp_path):
    case = _start(tmp_path, 'user')
    source, identity = _chat(case, 'user')
    job = _monitor(case, source, identity)
    case.scheduler.tick(now=job['next_run_at'])
    due = case.repo.get_job(job['job_id'])['next_run_at']
    _old_threads(case)
    kept_files.remove(case.store.storage.bindings_path)
    _damage(case, 'half', source)
    case = _start(tmp_path, 'user')
    case.scheduler.tick(now=due)
    [(sent, message, _)] = case.sent
    assert '已按计划完成' in message.content
    assert sent.thread_id == source.thread_id == case.store.threads.resolve(**identity).thread_id
    assert list(case.db.parent.glob('runtime.db.damaged-*'))


# 函数用途: 只读探测不能写库，也不能把缺表的空结果留给下一次正常提问。
def test_readonly_miss_does_not_hide_a_later_rebuild(tmp_path):
    case = _start(tmp_path, 'user')
    _old_threads(case)
    source, identity = _chat(case, 'user')
    _damage(case, 'missing', source)
    with kept_files.readonly_probe_scope(case.home.owner_home_dir):
        assert case.store.threads.resolve(**identity) is None
        assert not kept_files.exists(case.store.storage.bindings_path)
    assert case.store.threads.resolve(**identity) == source


# 函数用途: 表仍完好时，已解绑的键不能按残留会话恢复；其他键也不触发重建。
def test_an_explicit_unbind_is_not_a_missing_table(tmp_path):
    case = _start(tmp_path, 'main')
    source, identity = _chat(case, 'main')
    _old_threads(case)
    path = case.store.storage.bindings_path
    kept_files.write(path, b'{}')
    revision = kept_files.stat(path).revision
    assert case.store.threads.resolve(**identity) is None
    assert not case.store.threads.bound_threads_report()[0]
    assert kept_files.stat(path).revision == revision
    assert case.store.threads.require(source.thread_id) == source


# 函数用途: 记录正常提问和本轮首次冻结的真实访问数。
@pytest.mark.parametrize('kind', ['user', 'group', 'main'])
def test_healthy_question_and_preparation(tmp_path, kind):
    case = _start(tmp_path, kind)
    _old_threads(case)
    thread, identity = _chat(case, kind)
    request = {**identity, 'canonical_user_id': thread.canonical_user_id,
               'owner_id': thread.owner_id, 'owner_home': thread.owner_home}
    with sqlite_connection_scope(True), sqlite_wakeup():
        case.store.threads.get_or_create(request)
        with _looks() as question:
            current = case.store.threads.get_or_create(request)
        assert current.thread_id == thread.thread_id
    # 工作名单随会话同事务更新，另查成员、两次来源版本及两个标记，续签一次。
    # 库版本和内容放进同一个读快照，多出来的是开始和结束两句，上锁从每查一次两轮减为一轮。
    assert question == Counter(sql=43, files=0)
    if kind == 'main':
        return
    job = _monitor(case, current, identity)
    due = job['next_run_at']
    [queued] = case.repo.reserve_due_runs(now=due)
    with sqlite_connection_scope(True), sqlite_wakeup():
        with _looks() as preparation:
            prepared = prepare_execution(case.agent.scheduler_service, queued, now=due)
        assert prepared['origin_thread_id'] == current.thread_id
    assert (preparation['sql'], preparation['recovery']) == (18, 0)
    assert preparation['opens'] == 2


@pytest.mark.parametrize('count', (2048, 20480))
def test_runtime_open_preserves_timeout_and_wal_policy(tmp_path, count):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        close_runtime_connection,
        model_read_budget,
    )
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    case = _start(tmp_path, 'main')
    _old_threads(case, count)
    repo = RuntimeRepository(case.db)
    with _looks() as opened:
        conn = repo._runtime_connect()
    try:
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 30000
        assert conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 0
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert (opened['sql'], opened['opens']) == (7, 1)
    finally:
        close_runtime_connection(conn)

    # 短读在租期内受截止时间约束，归还后同一物理连接仍有原来的普通写预算。
    with sqlite_connection_scope(True), _looks() as rentals:
        with model_read_budget(0), repo._runtime_connection() as short:
            assert short.execute('PRAGMA busy_timeout').fetchone()[0] == 0
        with repo._runtime_connection() as normal:
            assert normal.execute('PRAGMA busy_timeout').fetchone()[0] == 30000
    assert rentals['opens'] == 1
    with RuntimeRepository(case.db, existing_only=True)._runtime_connection() as maintenance:
        assert maintenance.execute('PRAGMA busy_timeout').fetchone()[0] == 0


# 函数用途: 在最后一行读完之后插入另一个窗口的绑定提交，旧扫描不能盖掉新表。
def test_a_simultaneous_binding_write_wins(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import store_threads

    case = _start(tmp_path, 'user')
    source, identity = _chat(case, 'user')
    _old_threads(case)
    path = case.store.storage.bindings_path
    mapping = json.loads(kept_files.read(path))
    _damage(case, 'missing', source)
    scan = store_threads._scan_bindings

    # 函数用途: 读写交错只发生一次，写入仍走正常的个人库事务。
    def interleave(threads, ref, owner_id):
        scanned = scan(threads, ref, owner_id)
        assert scanned[0] == mapping
        kept_files.write(path, b'{}')
        return scanned

    monkeypatch.setattr(store_threads, '_scan_bindings', interleave)
    assert case.store.threads.resolve(**identity) is None
    assert kept_files.read(path) == b'{}'


# 函数用途: 本机使用 TUI 的原通道和本地消息账；同一轮不能多记或改发给飞书。
@pytest.mark.parametrize('damage', ['bad', 'both', 'root'])
def test_local_tui_keeps_delivering_to_its_transcript(tmp_path, damage):
    case = _start(tmp_path, 'main')
    _old_threads(case)
    source, identity = _chat(case, 'main')
    job = _monitor(case, source, identity)
    case.scheduler.tick(now=job['next_run_at'])
    due = case.repo.get_job(job['job_id'])['next_run_at']
    _damage(case, damage, source)
    case = _start(tmp_path, 'main')
    case.scheduler.tick(now=due)
    case.scheduler.tick(now=due)
    history, errors = case.repo.history(job_id=job['job_id'])
    assert not errors and len(history) == 2
    assert all(row['status'] == 'done' and row['transcript_delivered'] for row in history)
    current = case.store.threads.resolve(**identity)
    assert (current.thread_id == source.thread_id) == (damage == 'bad')
    texts = [row.content for row in case.store.messages.recent(current.thread_id)]
    assert texts.count('已按计划完成。') == (2 if damage == 'bad' else 1)
    assert not any(ctx.channel == 'feishu' for ctx, _, _ in case.sent)


# 函数用途: 网关分片派发必须从排队快照交接到唯一唤醒，监控可沿原会话或独立会话执行。
@pytest.mark.parametrize('damage', ['plan', 'both', 'damaged_source'])
def test_gateway_preparation_freezes_one_wake(tmp_path, damage):
    case = _start(tmp_path, 'user')
    _old_threads(case)
    source, identity = _chat(case, 'user')
    job = _monitor(case, source, identity)
    case.scheduler.tick(now=job['next_run_at'])
    due = case.repo.get_job(job['job_id'])['next_run_at']
    if damage == 'plan':
        kept_files.remove(case.store.storage.thread_path(job['thread_id']))
    if damage == 'damaged_source':
        kept_files.write(case.store.storage.thread_path(source.thread_id), b'{')
    _damage(case, damage, source)
    case = _start(tmp_path, 'user')
    [queued] = case.repo.reserve_due_runs(now=due)
    page = SchedulerTickPage(float('inf'), 1)
    ready = _dispatch_queued_runs(case.agent.scheduler_service, now=due, limit=1, page=page)
    [wake] = case.store.wakes.pending()
    assert ready == [wake.wake_signal_id] and wake.root_task_id == queued['run_id']
    run = case.repo.get_active_run(wake.root_task_id)
    current = case.store.threads.resolve(**identity)
    assert run and current and run['execution_context']['origin_thread_id'] == current.thread_id
    assert (current.thread_id == source.thread_id) == (damage == 'plan')
    case.scheduler.tick(now=due)
    case.scheduler.tick(now=due)
    [(sent, message, _)] = case.sent
    assert sent.target == 'ou_home' and sent.thread_id == current.thread_id
    assert '已按计划完成' in message.content


# 函数用途: 别人已接管登记的地址，旧监控即便有历史快照也不能发送正文或提醒。
def test_provider_identity_changed_after_the_last_round(tmp_path):
    case = _start(tmp_path, 'user')
    _old_threads(case)
    thread, identity = _chat(case, 'user')
    job = _monitor(case, thread, identity)
    case.scheduler.tick(now=job['next_run_at'])
    due = case.repo.get_job(job['job_id'])['next_run_at']
    _damage(case, 'root', thread)
    seed_provider_identity(case.home, ProviderIdentityRecord(provider='feishu', provider_subject_id='ou_home',
        owner_kind='user', owner_id='ou_witness'))
    case = _start(tmp_path, 'user')
    case.scheduler.tick(now=due)
    assert not case.sent and not case.agent.backend.prompts
    assert case.store.threads.resolve(**identity) is None
    job = case.repo.get_job(job['job_id'])
    assert job['last_error_code'] == 'SCHEDULER_THREAD_UNAVAILABLE'
    [notice] = job['attention']['notices']
    assert notice['last_status'] == 'no_route' and '原聊天' in notice['text']


# 函数用途: 原聊天与执行线程相同的监控也应重开同一绑定，不能在修复时改成后台执行。
def test_same_thread_monitor_keeps_its_execution_mode(tmp_path):
    case = _start(tmp_path, 'user')
    case.agent._capability_config_runtime_snapshot = SimpleNamespace(
        config=CapabilityConfig(im_scheduled_tasks_background=False))
    _old_threads(case)
    thread, identity = _chat(case, 'user')
    job = _monitor(case, thread, identity)
    assert job['thread_id'] == thread.thread_id
    case.scheduler.tick(now=job['next_run_at'])
    due = case.repo.get_job(job['job_id'])['next_run_at']
    _damage(case, 'both', thread)
    case = _start(tmp_path, 'user')
    case.scheduler.tick(now=due)
    [(sent, message, _)] = case.sent
    job = case.repo.get_job(job['job_id'])
    assert '已按计划完成' in message.content and sent.target == identity['channel_user_id']
    assert sent.thread_id != thread.thread_id
    assert sent.thread_id == job['thread_id'] == job['source_thread_id']


# 函数用途: 恢复草稿生成后，另一窗口暂停监控；迟到的提交不能覆盖版本或发出唤醒。
def test_job_changed_while_reopening_does_not_publish_a_stale_wake(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.thread_fallback import ReopenedOrigin

    case = _start(tmp_path, 'user')
    _old_threads(case)
    source, identity = _chat(case, 'user')
    job = _monitor(case, source, identity)
    case.scheduler.tick(now=job['next_run_at'])
    due = case.repo.get_job(job['job_id'])['next_run_at']
    _damage(case, 'both', source)
    case = _start(tmp_path, 'user')
    publish = ReopenedOrigin.publish

    # 函数用途: 让真实的暂停事务先于旧的排队快照提交。
    def pause_first(draft, repo, run, context):
        repo.pause_job(run['job_id'], expected_version=draft.job['version'], now=due)
        return publish(draft, repo, run, context)

    monkeypatch.setattr(ReopenedOrigin, 'publish', pause_first)
    case.agent.scheduler_service.enqueue_ready_runs(now=due)
    paused = case.repo.get_job(job['job_id'])
    assert paused['status'] == 'paused' and paused['source_thread_id'] == source.thread_id
    assert not case.store.wakes.pending() and not case.sent


# 函数用途: 老版本已连续失败许多天，最后一次成功投递的证据早已不在最近一页。
def test_success_behind_many_unstarted_rounds_is_still_proof(tmp_path):
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRunFinish,
        _reserved_run,
        _terminal_run_payload,
    )

    case = _start(tmp_path, 'user')
    _old_threads(case)
    source, identity = _chat(case, 'user')
    job = _monitor(case, source, identity)
    case.scheduler.tick(now=job['next_run_at'])
    job = case.repo.get_job(job['job_id'])
    due = job['next_run_at']
    earlier = []
    for _ in range(1024):
        queued = _reserved_run(job, trigger='due', scheduled_for=due, dispatch_after=due, now=due)
        failed = SchedulerRunFinish(status='failed', error_code='SCHEDULER_THREAD_UNAVAILABLE', now=due)
        earlier.append(_terminal_run_payload(queued, failed, now=due))
        due += job['schedule']['every_seconds']
    with case.repo._mutation_scope() as (store, admission):
        store['jobs'][job['job_id']] = {**job, 'next_run_at': due, 'last_run_at': earlier[-1]['ended_at'],
            'last_run_status': 'failed', 'last_error_code': earlier[-1]['error_code'],
            'run_count': job['run_count'] + len(earlier), 'version': job['version'] + len(earlier)}
        case.repo._write_store_unlocked(store, admission, history_records=earlier)
    recent, errors = case.repo.history(job_id=job['job_id'])
    assert not errors and recent and all(not row.get('execution_context') for row in recent)
    _damage(case, 'root', source)
    case = _start(tmp_path, 'user')
    case.scheduler.tick(now=due)
    case.scheduler.tick(now=due)
    [(sent, message, _)] = case.sent
    assert sent.target == identity['channel_user_id'] and '已按计划完成' in message.content
    assert sent.thread_id == case.store.threads.resolve(**identity).thread_id
