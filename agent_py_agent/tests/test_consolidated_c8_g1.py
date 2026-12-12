"""Consolidated tests for shard c8 (test_consolidated_c8_g1.py).

Merged sources: test_v13_w0_store.py, test_v13_w10_access_review.py, test_v13_w11_autonomy.py, test_v13_w11_conversations.py, test_v13_w11_onboarding.py, test_v13_w11_packages.py.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.capability.package_build import build_capability_pack
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_management import PluginManagement, plugin_management_context
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.session.manager import SessionManager
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_access import is_complete_local_admin_owner
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli.chat_client_context import owner_identity_from_config
from agent_py_agent.tests.test_mega_business_api_actions import native_request
from agent_py_agent.tests.test_v13_w0_harness import v13_call, v13_space

pytest_plugins = (
    'agent_py_agent.tests.test_business_v12_f9_e2e',
    'agent_py_agent.tests.test_v13_w0_harness',
)

# ============================================================================
# Source: agent_py_agent/tests/test_v13_w0_store.py
# V13 Store 的耐久主链路、权限边界与故障恢复。
# ============================================================================

# LLM: 只向传入的测试存储提交合成记录，回执脱敏和修订检查均交给公开事务接口。
# 函数用途: 用公开事务接口写入合成记录。
def _write(store, key='request-00000001', *, digest='params', revision=None, value=1, receipt_view=None):
    # LLM: 仅改事务提供的锁内记录，返回的合成秘密用于核对首次响应与回执脱敏。
    # 函数用途: 在锁内改记录并返回一次性合成秘密。
    def mutate(records):
        records['one'] = {'id': 'one', 'value': value}
        return {'id': 'one', 'value': value, 'secret': 'synthetic-once-value'}
    return store.transaction('async_jobs', mutate, idempotency_key=key, params_digest=digest,
                             expected_revision=revision, receipt_view=receipt_view)





# LLM: 多线程共享临时 owner 的真实事务锁，以持久计数、修订和审计核对并发提交。
# 函数用途: 正常事务使用实际锁和文件原语，多个实例并发不丢更新。
def test_multiple_instances_serialize_updates(tmp_path):
    root = tmp_path / 'owner'
    # LLM: 每次新建存储实例参与同一文件锁，不在锁外预读或缓存计数。
    # 函数用途: 每次锁内读取最新计数，禁止锁外旧快照覆盖。
    def increment(index):
        # LLM: 只更新事务传入的当前内存快照，持久化由外层事务完成。
        # 函数用途: 增加当前记录计数。
        def mutate(rows):
            count = rows.get('counter', {}).get('value', 0) + 1
            rows['counter'] = {'value': count}
            return {'value': count}
        return V13Store(root).transaction('async_jobs', mutate, idempotency_key=str(index), params_digest=str(index))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(increment, range(12)))
    store = V13Store(root)
    assert store.get('async_jobs', 'counter') == {'value': 12}
    assert store.revision('async_jobs') == len(results) == len(store.list('audit_log'))



# LLM: 仅在 tmp_path 内创建符号链接和损坏状态，外侧目录不得写入，错误不得降格为空结果。
# 函数用途: 符号链接父链、叶子与损坏状态绝不能跟随或变成空成功。
def test_nofollow_and_corrupt_state_fail_closed(tmp_path):
    root, outside = tmp_path / 'owner', tmp_path / 'outside'
    outside.mkdir()
    root.mkdir()
    (root / 'data').symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        _write(V13Store(root))
    assert list(outside.iterdir()) == []
    clean = tmp_path / 'clean'
    _write(V13Store(clean))
    path = clean / 'data/business_v13/async_jobs.json'
    path.write_text('{broken')
    with pytest.raises(BusinessError, match='STORE_UNAVAILABLE'):
        V13Store(clean).list('async_jobs')
    with pytest.raises(BusinessError, match='INVALID_SCHEMA'):
        V13Store(clean).list('../outside')


# LLM: 在临时双集合上验证失败不留半笔数据，修订和幂等冲突均由真实事务边界拒绝。
# 函数用途: CAS、幂等和 mutator 异常都必须同时约束全部集合。
def test_many_cas_replay_and_mutation_rollback(tmp_path):
    store = V13Store(tmp_path / 'owner')
    names = ('soc_alerts', 'soc_feedback')
    # LLM: 只改事务内存快照后抛出异常，不自行落盘，以核对外层事务回滚。
    # 函数用途: 在内存变更一部分后失败，证明没有半笔提交。
    def fail(records):
        records['soc_alerts']['one'] = {'value': 1}
        raise ValueError('synthetic mutation failure')
    with pytest.raises(ValueError, match='synthetic mutation'):
        store.transaction_many(names, fail, idempotency_key='rollback', params_digest='rollback')
    assert store.list('soc_alerts') == store.list('soc_feedback') == []
    assert store.list('audit_log') == []
    result = store.transaction_many(names, lambda rows: {'ok': True}, idempotency_key='cas',
        params_digest='cas', expected_revision={'soc_alerts': 0, 'soc_feedback': 0})
    assert result == {'ok': True}
    with pytest.raises(BusinessError, match='REVISION_CONFLICT'):
        store.transaction_many(names, lambda rows: {}, idempotency_key='stale', params_digest='stale',
            expected_revision={'soc_alerts': 1, 'soc_feedback': 0})
    assert store.revision('soc_alerts') == store.revision('soc_feedback') == 1
    with pytest.raises(BusinessError, match='IDEMPOTENCY_CONFLICT'):
        store.transaction_many(names, lambda rows: {}, idempotency_key='cas', params_digest='changed',
            expected_revision={'soc_alerts': 0, 'soc_feedback': 0})
    with pytest.raises(BusinessError, match='INVALID_SCHEMA'):
        store.transaction_many(names, lambda rows: {}, idempotency_key='shape', params_digest='shape',
            expected_revision={'soc_alerts': 1})

# LLM: 多线程使用真实多集合事务和同一临时 owner，关联计数、修订与审计必须一致。
# 函数用途: 多实例并发关联更新共享同一把锁，不丢更新或分叉两份计数。
def test_many_concurrent_instances_preserve_pair_invariant(tmp_path):
    root = tmp_path / 'owner'
    # LLM: 每次用新存储实例提交双集合事务，幂等键仅来自当前测试索引。
    # 函数用途: 一笔更新关联的两个集合。
    def increment(index):
        # LLM: 仅在事务快照内核对并递增两边，不允许先更新一边再另开事务。
        # 函数用途: 锁内核对旧不变量并更新两边。
        def mutate(records):
            alerts = records['soc_alerts'].get('counter', {}).get('value', 0)
            feedback = records['soc_feedback'].get('counter', {}).get('value', 0)
            assert alerts == feedback
            records['soc_alerts']['counter'] = {'value': alerts + 1}
            records['soc_feedback']['counter'] = {'value': feedback + 1}
            return {'value': alerts + 1}
        return V13Store(root).transaction_many(('soc_alerts', 'soc_feedback'), mutate,
            idempotency_key=str(index), params_digest=str(index))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(increment, range(12)))
    store = V13Store(root)
    assert sorted(row['value'] for row in results) == list(range(1, 13))
    assert store.get('soc_alerts', 'counter') == store.get('soc_feedback', 'counter') == {'value': 12}
    assert store.revision('soc_alerts') == store.revision('soc_feedback') == 12
    assert len(store.list('audit_log')) == 24



# ============================================================================
# Source: agent_py_agent/tests/test_v13_w10_access_review.py
# #90 原生扫描、真实W0持久化与Gateway HTTP往返测试。
# ============================================================================


# LLM: 构造标准UTC源字段而非依赖机器当前时间。
# 函数用途: 生成测试时间。
def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace('+00:00', 'Z')






























# ============================================================================
# Source: agent_py_agent/tests/test_v13_w11_autonomy.py
# W11自治建议与业务上下文：原生存储、实际HTTP及负向边界回归。
# ============================================================================

# LLM: 测试根均来自tmp_path，不接触运行中的用户空间。
# 函数用途: 建立原生签发context及真实业务服务。
def _host(tmp_path, *, admin=True):
    paths = home_paths_with_owner(home_paths(tmp_path / 'root'), resolve_owner_home(tmp_path / 'root'))
    host = SimpleNamespace(home_paths=paths,
                           config=SimpleNamespace(business_spaces_enabled=True),
                           business_native_admin=lambda: admin,
                           business_v13_clock=lambda: datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp())
    return host



# LLM: 测试种子沿原Store事务，无手写第二持久格式。
# 函数用途: 保存符合记录边界的合成事实。
def _seed(host, collection, records):
    store = V13Store(host.home_paths.owner_home_dir, owner_id=host.home_paths.owner_id)

    # LLM: 合成数据只在隔离测试根创建，不碰真实运行账。
    # 函数用途: 在原Store中提交给定记录。
    def mutate(current):
        current.update(records)
        return {'seeded': len(records)}

    store.transaction(collection, mutate, idempotency_key='seed-' + collection,
                      params_digest=hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest())
    return store

# LLM: 完整W8记录字段不随当前handler读取范围缩水。
# 函数用途: 创建规范样本告警。
def _alert(host, alert_id, *, verdict='true_positive', entity='core-01', created_at=None):
    at = created_at or '2026-11-01T12:00:00+00:00'
    return {'alert_id': alert_id, 'space_id': 'space-one', 'title': '合成告警', 'description': '',
            'severity': 'high', 'status': 'new', 'verdict': verdict, 'ai_confidence': 0.9,
            'disposition': 'triage', 'rule_id': None, 'source': 'ingest', 'external_ref': None,
            'entities': [{'type': 'host', 'value': entity}], 'techniques': [], 'assignee': None,
            'case_id': None, 'tags': ['core'], 'evidence_refs': [], 'acknowledged_at': None,
            'resolved_at': None, 'revision': 0, 'created_at': at, 'updated_at': at,
            'owner_id': host.home_paths.owner_id}

# LLM: 一条反馈必须保留原建议及分析师最终结构化裁决。
# 函数用途: 创建规范人机反馈记录。
def _feedback(host, identifier, alert_id, verdict, at):
    return {'override_id': identifier, 'alert_id': alert_id, 'space_id': 'space-one', 'rule_id': None,
            'original_verdict': 'true_positive', 'override_verdict': verdict, 'reason': '合成审核',
            'analyst': 'reviewer', 'source': 'override', 'created_at': at,
            'owner_id': host.home_paths.owner_id, 'revision': 0, 'updated_at': at}













# ============================================================================
# Source: agent_py_agent/tests/test_v13_w11_conversations.py
# W11 会话与 Copilot：真实 Gateway 往返、线程别名、上下文事实与流式过滤。
# ============================================================================

# LLM: 唯一被测响应来自真实Gateway，不手写替代信封。
# 函数用途: 发起一次业务调用并返回HTTP状态与解码正文。
def call(native, action, params, *, idempotency_key=None, expected_revision=None, user='business-alice'):
    return v13_call(native, action, params, user=user, idempotency_key=idempotency_key,
        expected_revision=expected_revision)

# LLM: 幂等键必须满足冻结模式，测试用合成值不带真实凭据。
# 函数用途: 生成一次调用用的稳定幂等键。
def key(prefix):
    return prefix + '-' + uuid4().hex

# LLM: 空间名在owner内唯一，测试用唯一名创建独立空间。
# 函数用途: 经真实W1入口创建当前用户空间并返回ID。
def new_space(native, name):
    status, body = call(native, 'spaces.create', {'name': name}, idempotency_key=key('space'))
    assert status == 200, body
    return body['data']['space_id']

# LLM: 会话ID与线程ID来自真实创建回执，不从标题或路径推断。
# 函数用途: 经HTTP新建会话并返回会话视图。
def conversation(native, space_id, title):
    status, body = call(native, 'conversations.create', {'space_id': space_id, 'title': title},
        idempotency_key=key('conversation'))
    assert status == 200, body
    assert body['state'] == 'completed' and body['error'] is None
    return body['data']['conversation']

# LLM: 种入走原Store事务，不手写生产文件形状。
# 函数用途: 返回当前用户真实owner存储句柄。
def owner_store(native, user='business-alice'):
    from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store

    server = native[0] if isinstance(native, tuple) else native
    [services] = [item for item in server._business_services.values() if item.owner_id.endswith('/' + user)]
    return V13Store(services.owner_home, owner_id=services.owner_id), services

# LLM: 记录ID由记录内的规范ID字段决定，不按顺序猜。
# 函数用途: 向指定集合种入一条规范记录并返回其ID。
def seed_w11_conversations(native, collection, record):
    store, _ = owner_store(native)
    identifier = next(item for item in record if item.endswith('_id') and item != 'owner_id')

    # LLM: 同名记录不覆盖，重复种入直接报错。
    # 函数用途: 写入一条种子记录。
    def mutate(rows):
        assert record[identifier] not in rows
        rows[record[identifier]] = record
        return {'count': len(rows)}

    store.transaction(collection, mutate, idempotency_key='seed-' + uuid4().hex,
        params_digest='seed-' + uuid4().hex)
    return record[identifier]

# LLM: 上下文事实只来自本owner真实记录，形状与W8集合声明一致。
# 函数用途: 种入一条告警记录并返回ID。
def seed_alert(native, space_id, *, title='可疑登录', description='合成描述'):
    _, services = owner_store(native)
    now = '2026-11-02T00:00:00+00:00'
    return seed_w11_conversations(native, 'soc_alerts', {'alert_id': 'alert-' + uuid4().hex[:12], 'space_id': space_id,
        'title': title, 'description': description, 'severity': 'high', 'status': 'new', 'verdict': None,
        'ai_confidence': 0.82, 'disposition': None, 'rule_id': None, 'source': 'monitor',
        'external_ref': None, 'entities': [{'type': 'account', 'value': 'svc-synthetic'}],
        'techniques': ['T1078'], 'assignee': None, 'case_id': None, 'tags': ['synthetic'],
        'evidence_refs': [], 'acknowledged_at': None, 'resolved_at': None, 'revision': 0,
        'created_at': now, 'updated_at': now, 'owner_id': services.owner_id})

# LLM: 目录请求同样走真实HTTP，不直接调用handler绕过运输层。
# 函数用途: 读取指定上下文类型的快捷动作目录。
def catalog(native, context_kind):
    status, body = call(native, 'copilot.contextual_actions.list', {'context_kind': context_kind})
    assert status == 200, body
    assert body['error'] is None
    return body['data']['items']

# LLM: 成功路径必须真的受理，依赖来源失败不能充当成功断言的替代分支。
# 函数用途: 核验冻结线程别名或Copilot动作的精确202载荷。
def assert_accepted(status, body, *, task_alias=False):
    assert status == 202, body
    assert body['state'] == 'accepted' and body['error'] is None
    expected = ({'task_id', 'request_id', 'operation_id', 'state'} if task_alias else
                {'state', 'operation_id', 'conversation_id', 'task_id', 'thread_id'})
    assert set(body['data']) == expected
    assert body['data']['state'] == 'accepted' and body['data']['task_id']

# LLM: 流入口沿用既有 NDJSON 路由，只按线程过滤，不新增执行器。
# 函数用途: 打开一次真实业务事件流并返回连接与响应。
def open_stream(native, request, *, user='business-alice', timeout=20):
    server = native[0] if isinstance(native, tuple) else native
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=timeout)
    connection.request('POST', '/client/business/stream', json.dumps(request).encode(),
        {'X-Gateway-Token': server._local_client_credential, 'X-User-Id': user,
         'X-Channel': 'feishu', 'Content-Type': 'application/json'})
    return connection, connection.getresponse()

# LLM: 归档态默认排除；显式 archived 与空间筛选都必须读真实记录。
# 函数用途: 验证示例参数下的会话列表筛选。
def test_list_example_params_filters_archived(v13_native, monkeypatch):  # noqa: F811
    monkeypatch.setattr(v13_native[1].config, "max_background_agents_per_user", 3)
    space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    other_space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    archived = conversation(v13_native, space, '待归档会话')
    kept = conversation(v13_native, space, '保留会话')
    foreign = conversation(v13_native, other_space, '另一空间会话')
    status, body = call(v13_native, 'conversations.archive', {'conversation_id': archived['conversation_id']},
        idempotency_key=key('archive'), expected_revision=archived['revision'])
    assert status == 200, body

    status, listed = call(v13_native, 'conversations.list', {'space_id': space, 'limit': 20})
    assert status == 200, listed
    assert listed['state'] == 'completed' and listed['error'] is None
    assert [row['conversation_id'] for row in listed['data']['items']] == [kept['conversation_id']]
    assert listed['data']['coverage'] in {'complete', 'partial', 'unknown'}
    assert listed['data']['next_cursor'] is None

    status, hidden = call(v13_native, 'conversations.list', {'space_id': space, 'archived': True})
    assert status == 200, hidden
    assert [row['conversation_id'] for row in hidden['data']['items']] == [archived['conversation_id']]
    assert hidden['data']['items'][0]['archived'] is True

    status, others = call(v13_native, 'conversations.list', {'space_id': other_space})
    assert status == 200, others
    assert [row['conversation_id'] for row in others['data']['items']] == [foreign['conversation_id']]

    status, filtered = call(v13_native, 'conversations.list', {'space_id': space, 'query': '保留'})
    assert status == 200, filtered
    assert [row['conversation_id'] for row in filtered['data']['items']] == [kept['conversation_id']]

    status, stranger = call(v13_native, 'conversations.list', {'space_id': space}, user='business-bob')
    assert status == 200 and stranger['data']['items'] == [], stranger


# LLM: 详情恢复只读原生消息页，缺失与跨owner一致返回404。
# 函数用途: 验证会话详情与消息分页来自同一线程。
def test_get_restores_messages_page(v13_native):  # noqa: F811
    space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    row = conversation(v13_native, space, '详情会话')
    status, detail = call(v13_native, 'conversations.get',
        {'conversation_id': row['conversation_id'], 'limit': 10})
    assert status == 200, detail
    assert detail['state'] == 'completed' and detail['error'] is None
    assert detail['data']['conversation'] == row
    status, native_page = call(v13_native, 'messages.list', {'thread_id': row['thread_id'], 'limit': 10})
    assert status == 200, native_page
    assert detail['data']['messages'] == native_page['data']['items']
    assert detail['data']['coverage'] == native_page['data']['coverage']
    for message in detail['data']['messages']:
        assert message['thread_id'] == row['thread_id']

    status, missing = call(v13_native, 'conversations.get', {'conversation_id': 'conversation-absent'})
    assert status == 404 and missing['error']['code'] == 'RESOURCE_NOT_FOUND'
    status, foreign = call(v13_native, 'conversations.get',
        {'conversation_id': row['conversation_id']}, user='business-bob')
    assert status == 404 and foreign['error']['code'] == 'RESOURCE_NOT_FOUND'

# LLM: 归档走记录级修订，过期修订与同键异参都必须拒绝。
# 函数用途: 验证归档、恢复、修订CAS和幂等冲突。
def test_archive_hides_from_default_list_and_unarchive(v13_native):  # noqa: F811
    space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    row = conversation(v13_native, space, '归档目标')
    stale = call(v13_native, 'conversations.archive', {'conversation_id': row['conversation_id']},
        idempotency_key=key('stale'), expected_revision=row['revision'] + 5)
    assert stale[0] == 409 and stale[1]['error']['code'] == 'REVISION_CONFLICT'

    archive_key = key('archive')
    status, archived = call(v13_native, 'conversations.archive',
        {'conversation_id': row['conversation_id']}, idempotency_key=archive_key,
        expected_revision=row['revision'])
    assert status == 200, archived
    view = archived['data']['conversation']
    assert view['archived'] is True and view['revision'] == row['revision'] + 1

    status, listed = call(v13_native, 'conversations.list', {'space_id': space})
    assert status == 200 and listed['data']['items'] == []

    status, conflict = call(v13_native, 'conversations.archive',
        {'conversation_id': row['conversation_id'], 'archived': False},
        idempotency_key=archive_key, expected_revision=view['revision'])
    assert status == 409 and conflict['error']['code'] == 'IDEMPOTENCY_CONFLICT'

    status, restored = call(v13_native, 'conversations.archive',
        {'conversation_id': row['conversation_id'], 'archived': False},
        idempotency_key=key('restore'), expected_revision=view['revision'])
    assert status == 200 and restored['data']['conversation']['archived'] is False, restored
    status, visible = call(v13_native, 'conversations.list', {'space_id': space})
    assert [item['conversation_id'] for item in visible['data']['items']] == [row['conversation_id']]

    status, foreign = call(v13_native, 'conversations.archive', {'conversation_id': row['conversation_id']},
        idempotency_key=key('foreign'), expected_revision=restored['data']['conversation']['revision'],
        user='business-bob')
    assert status == 404 and foreign['error']['code'] == 'RESOURCE_NOT_FOUND'

# LLM: 解释只派发一次并只写会话元数据；进度复用既有 NDJSON 线程过滤流。
# 函数用途: 验证告警解释的受理、幂等防重派与事件流过滤。
def test_explain_streams_via_business_stream_thread_filter(v13_native):  # noqa: F811
    space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    alert_id = seed_alert(v13_native, space)
    explain_key = key('explain')
    params = {'context_ref': {'kind': 'alert', 'id': alert_id}, 'space_id': space,
        'question': '为什么判定为高危?'}
    status, body = call(v13_native, 'copilot.explain', params, idempotency_key=explain_key)
    assert_accepted(status, body)

    status, replay = call(v13_native, 'copilot.explain', params, idempotency_key=explain_key)
    assert status == 202 and replay['data'] == body['data'], replay
    status, task = call(v13_native, 'tasks.get', {'task_id': body['data']['task_id']})
    assert status == 200, task

    status, listed = call(v13_native, 'conversations.list', {'space_id': space})
    assert status == 200 and len(listed['data']['items']) == 1, listed
    created = listed['data']['items'][0]
    assert created['context_ref'] == {'kind': 'alert', 'id': alert_id}
    assert created['title'] == '告警会话 ' + alert_id

    connection, response = open_stream(v13_native, {'request_id': 'explain-stream',
        'filter': {'agent_id': created['thread_id']}})
    try:
        assert response.status == 200, response.read()
        assert response.getheader('Content-Type').startswith('application/x-ndjson')
        snapshot = json.loads(response.readline())
        assert snapshot['stream_item'] == 'snapshot'
    finally:
        response.close()
        connection.close()

# LLM: 未知或脚本动作都不能经 copilot.contextual_action 派发；AI动作只受理一次。
# 函数用途: 验证快捷动作拒绝规则与真实流式受理。
def test_contextual_action_unknown_action_rejected_and_stream(v13_native):  # noqa: F811
    space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    alert_id = seed_alert(v13_native, space)
    ref = {'kind': 'alert', 'id': alert_id}
    status, unknown = call(v13_native, 'copilot.contextual_action',
        {'action': 'delete_everything', 'context_ref': ref, 'space_id': space},
        idempotency_key=key('unknown'))
    assert status == 400 and unknown['error']['code'] == 'INVALID_SCHEMA'

    status, missing = call(v13_native, 'copilot.contextual_action',
        {'action': 'summarize', 'context_ref': {'kind': 'alert', 'id': 'alert-absent'}, 'space_id': space},
        idempotency_key=key('missing'))
    assert status == 404 and missing['error']['code'] == 'RESOURCE_NOT_FOUND'

    action_key = key('contextual')
    params = {'action': 'summarize', 'context_ref': ref, 'space_id': space, 'instruction': '只列三条'}
    status, body = call(v13_native, 'copilot.contextual_action', params, idempotency_key=action_key)
    assert_accepted(status, body)
    status, replay = call(v13_native, 'copilot.contextual_action', params, idempotency_key=action_key)
    assert status == 202 and replay['data'] == body['data']

    status, listed = call(v13_native, 'conversations.list', {'space_id': space})
    assert status == 200 and len(listed['data']['items']) == 1, listed
    created = listed['data']['items'][0]
    assert created['title'] == '事实摘要'

    connection, response = open_stream(v13_native, {'request_id': 'contextual-stream',
        'filter': {'agent_id': created['thread_id']}})
    try:
        assert response.status == 200, response.read()
        snapshot = json.loads(response.readline())
        assert snapshot['stream_item'] == 'snapshot'
    finally:
        response.close()
        connection.close()

# LLM: 静态AI目录始终可读；脚本项只来自声明匹配的元数据，不执行代码。
# 函数用途: 验证快捷动作目录的AI与脚本组成。
def test_contextual_actions_catalog_ai_and_scripts(v13_native):  # noqa: F811
    items = catalog(v13_native, 'alert')
    ai_actions = [item for item in items if item['kind'] == 'ai']
    assert [item['action'] for item in ai_actions] == sorted(
        ['explain', 'summarize', 'next_steps', 'related_alerts', 'draft_report'])
    assert all(item['script_id'] is None for item in ai_actions)
    assert items == sorted(items, key=lambda item: item['action'])

    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore

    _, services = owner_store(v13_native)
    ScriptStore(services.owner_home).save_script(AssetDescriptor(id='alert_helper', kind='script',
        name='告警分流助手', summary='按告警上下文给出处置清单',
        metadata={'contexts': ['alert']}), 'print("synthetic")', entrypoint='main.py')

    with_script = catalog(v13_native, 'alert')
    scripts = [item for item in with_script if item['kind'] == 'script']
    assert [item['script_id'] for item in scripts] == ['alert_helper']
    assert scripts[0]['action'].startswith('script_')
    assert catalog(v13_native, 'rule') == sorted(
        [item for item in with_script if item['kind'] == 'ai'], key=lambda item: item['action'])

    status, invalid = call(v13_native, 'copilot.contextual_actions.list', {'context_kind': 'host'})
    assert status == 400 and invalid['error']['code'] == 'INVALID_SCHEMA'

# LLM: 读动作 200、异步动作 202、未知动作 400，错误data为空且error非空。
# 函数用途: 验证本片动作的统一信封。
def test_envelopes_w11_conversations(v13_native):  # noqa: F811
    space = new_space(v13_native, '空间-' + uuid4().hex[:8])
    standard = {'request_id', 'operation_id', 'state', 'data', 'error', 'allowed_actions', 'warnings',
        'effect_outcome'}

    for action, params in (('conversations.list', {}),
            ('copilot.contextual_actions.list', {'context_kind': 'case'})):
        status, body = call(v13_native, action, params)
        assert status == 200, body
        assert set(body) == standard
        assert body['state'] == 'completed' and body['error'] is None

    status, created = call(v13_native, 'conversations.create', {'space_id': space},
        idempotency_key=key('envelope'))
    assert status == 200 and set(created) == standard and created['error'] is None
    assert created['data']['conversation']['title'] == 'Copilot 会话'

    alert_id = seed_alert(v13_native, space)
    status, accepted = call(v13_native, 'copilot.explain', {'context_ref': {'kind': 'alert', 'id': alert_id},
        'space_id': space, 'conversation_id': created['data']['conversation']['conversation_id']},
        idempotency_key=key('envelope-explain'))
    assert set(accepted) == standard
    assert_accepted(status, accepted)

    status, unsupported = call(v13_native, 'conversations.unknown', {})
    assert status == 400 and unsupported['error']['code'] == 'UNSUPPORTED_ACTION'
    assert unsupported['state'] == 'failed' and unsupported['data'] == {}

    status, refused = call(v13_native, 'copilot.explain', {'context_ref': {'kind': 'alert', 'id': alert_id},
        'space_id': space}, idempotency_key='short')
    assert status == 400 and refused['error']['code'] == 'INVALID_SCHEMA'
    assert refused['data'] == {}


# LLM: 只有context_ref也属于合法请求，真实记录的空间必须成为新线程的唯一空间。
# 函数用途: 回归只给上下文的新会话解释与跨空间引用拒绝。
def test_context_only_infers_space_and_cross_space_is_rejected(v13_native):  # noqa: F811
    space = new_space(v13_native, '上下文空间-' + uuid4().hex[:8])
    other = new_space(v13_native, '目标空间-' + uuid4().hex[:8])
    alert = seed_alert(v13_native, space)
    ref = {'kind': 'alert', 'id': alert}
    status, body = call(v13_native, 'copilot.explain', {'context_ref': ref},
        idempotency_key=key('infer-space'))
    assert_accepted(status, body)
    status, rows = call(v13_native, 'conversations.list', {'space_id': space})
    assert status == 200 and len(rows['data']['items']) == 1
    for action, params in (
            ('copilot.explain', {'context_ref': ref, 'space_id': other}),
            ('copilot.contextual_action', {'context_ref': ref, 'space_id': other, 'action': 'summarize'})):
        status, refused = call(v13_native, action, params, idempotency_key=key('cross-space'))
        assert status == 404 and refused['error']['code'] == 'RESOURCE_NOT_FOUND', refused
    status, empty = call(v13_native, 'conversations.list', {'space_id': other})
    assert status == 200 and empty['data']['items'] == []


# LLM: query必须先过滤再分页，旧cursor不能用于另一个查询条件。
# 函数用途: 回归小页搜索不会漏掉后面的命中会话。
def test_query_filters_before_paging_and_binds_cursor(v13_native, monkeypatch):  # noqa: F811
    monkeypatch.setattr(v13_native[1].config, "max_background_agents_per_user", 3)
    space = new_space(v13_native, '查询-' + uuid4().hex[:8])
    for title in ('暂定一', '暂定二', '暂定三'):
        conversation(v13_native, space, title)
    store, _ = owner_store(v13_native)
    identifiers = [row['conversation_id'] for row in store.list('conversations')]

    # LLM: 测试记录键排序固定后才设置标题，消除随机线程ID对回归触发条件的影响。
    # 函数用途: 使第一页原始记录不匹配、后两条匹配。
    def retitle(rows):
        for identifier, title in zip(identifiers, ('不相关', '命中甲', '命中乙'), strict=True):
            rows[identifier]['title'] = title
        return {'changed': len(rows)}

    store.transaction('conversations', retitle, idempotency_key=key('retitle'), params_digest='titles')
    params = {'space_id': space, 'query': '命中', 'limit': 1}
    status, first = call(v13_native, 'conversations.list', params)
    assert status == 200 and [row['title'] for row in first['data']['items']] == ['命中甲'], first
    cursor = first['data']['next_cursor']
    assert cursor
    status, second = call(v13_native, 'conversations.list', {**params, 'cursor': cursor})
    assert status == 200 and [row['title'] for row in second['data']['items']] == ['命中乙'], second
    status, stale = call(v13_native, 'conversations.list', {**params, 'query': '不相关', 'cursor': cursor})
    # plan-w11错误表明确沿冻结_error_code保留503 retryable，而不是另造400。
    assert status == 410 and stale['error']['code'] == 'CURSOR_EXPIRED', stale

# ============================================================================
# Source: agent_py_agent/tests/test_v13_w11_onboarding.py
# W11初始化引导与品牌：真实Gateway HTTP、原生Store与设置来源回归。
# ============================================================================

# 1x1透明PNG头足以让原上传路由识别image/png；不引入外部图片依赖。
_PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16

# LLM: 只用原Gateway的本地凭据和真实环回连接，不往JSON塞身份字段。
# 函数用途: 发送一笔真实HTTP请求并返回状态、头和正文。
def _request(server, method, path, body=None, *, user='business-alice', headers=None):
    server = server[0] if isinstance(server, tuple) else server
    request_headers = {'X-Gateway-Token': server._local_client_credential, 'X-User-Id': user,
                       'X-Channel': 'feishu', **(headers or {})}
    if body is not None and 'Content-Type' not in request_headers:
        request_headers['Content-Type'] = 'application/json'
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=20)
    try:
        connection.request(method, path, body, request_headers)
        response = connection.getresponse()
        content = response.read()
        return response.status, dict(response.getheaders()), content
    finally:
        connection.close()

# LLM: 断言仍走统一dispatcher的标准信封和动作result schema，不只看HTTP200。
# 函数用途: 发送一笔真实HTTP业务调用并解码信封。
def _call_w11_onboarding(server, action, params=None, *, user='business-alice', key=None, revision=None, headers=None):
    request = {'action': action, 'request_id': 'w11-' + action, 'params': params or {}}
    if key is not None:
        request['idempotency_key'] = key
    if revision is not None:
        request['expected_revision'] = revision
    status, _, raw = _request(server, 'POST', '/client/business', json.dumps(request).encode(),
                              user=user, headers=headers)
    return status, json.loads(raw)


# LLM: 失败必须同时核HTTP状态和稳定错误码，不能把任意4xx当通过。
# 函数用途: 断言指定的失败信封。
def _failed_w11_onboarding(server, action, params, code, status, **options):
    actual_status, body = _call_w11_onboarding(server, action, params, **options)
    assert actual_status == status, body
    assert body['state'] == 'failed' and body['error']['code'] == code and body['data'] == {}
    return body

# LLM: 样例写入后从真实owner目录定位Store，路径来自本次HTTP实际落盘而非推断。
# 函数用途: 返回当前测试owner的home与owner_id。
def _owner_home(agent):
    marker = next(Path(agent.home_paths.root).rglob('data/business_v13/onboarding.json'))
    state = json.loads(marker.read_text(encoding='utf-8'))
    owner_id = next(iter(state['records'].values()))['owner_id']
    return marker.parents[2], owner_id


# LLM: 生产宿主带会话库时W14产物观察端口才就绪；测试用原工厂补齐同一接线，不伪造响应。
# 函数用途: 为真实Gateway启用原会话库与投影。
def _enable_projection(server):
    from agent_py_agent.agent.gateway_parts.owner_conversation_store import owner_conversation_store
    agent = server[1]
    if getattr(agent, 'conversation_store', None) is None:
        agent.conversation_store = owner_conversation_store(agent, agent.home_paths, initialize=True)

# LLM: 记录读取使用原Store公开list，不手写第二份持久格式。
# 函数用途: 读取owner集合中的规范记录。
def _rows(owner_home, owner_id, collection):
    store = V13Store(owner_home, owner_id=owner_id, subject_id='reviewer')
    return store.list(collection)

# LLM: 品牌logo必须先经原产物路由上传，这里构造真实multipart请求体。
# 函数用途: 上传一个测试文件并返回ArtifactView。
def _upload(server, space_id, data, *, name='logo.png', key='w11-logo-upload-key'):
    boundary = 'w11boundary'
    parts = [
        ('--' + boundary + '\r\nContent-Disposition: form-data; name="space_id"\r\n\r\n'
         + space_id + '\r\n').encode(),
        ('--' + boundary + '\r\nContent-Disposition: form-data; name="idempotency_key"\r\n\r\n'
         + key + '\r\n').encode(),
        ('--' + boundary + '\r\nContent-Disposition: form-data; name="file"; filename="' + name
         + '"\r\nContent-Type: application/octet-stream\r\n\r\n').encode() + data + b'\r\n',
        ('--' + boundary + '--\r\n').encode(),
    ]
    status, _, raw = _request(server, 'POST', '/client/business/artifacts', b''.join(parts),
                              headers={'Content-Type': 'multipart/form-data; boundary=' + boundary})
    assert status == 201, raw
    return json.loads(raw)





# ============================================================================
# Source: agent_py_agent/tests/test_v13_w11_packages.py
# W11 能力包与合规治理：真实 Gateway HTTP、原安装表与 v13 证据集合的端到端回归。
# ============================================================================

_ENVELOPE_KEYS = {'request_id', 'operation_id', 'state', 'data', 'error', 'allowed_actions',
                  'warnings', 'effect_outcome'}
_PACKAGE_ID = 'soc-core-detections-pack'

# LLM: 合成包只走宿主打包器生成合法字节，不手写 ZIP；语言/内容均为中性测试数据。
# 函数用途: 造一个带规则、流程、脚本、技能与合规声明的能力包。
def _package(package_id, version, *, controls=None):
    contents = {'README.md': b'# synthetic pack\n',
                'rules/ssh-brute.json': b'{"rule": "ssh-brute"}\n',
                'workflows/contain-host.json': b'{"workflow": "contain"}\n',
                'scripts/collect-evidence.sh': b'#!/bin/sh\nexit 0\n',
                'skills/triage/SKILL.md': b'# triage\n'}
    for control_id, assets in (controls or {'CC6.1': [('rule', 'rule-1')]}).items():
        contents['compliance/soc2/' + control_id + '.json'] = json.dumps(
            {'title': 'control ' + control_id, 'family': 'CC6',
             'assets': [{'asset_kind': kind, 'asset_ref': ref} for kind, ref in assets]}).encode()
    declaration = {'plugin_id': package_id, 'version': version, 'summary': 'synthetic package',
        'capability': {'description': 'synthetic detection pack', 'keywords': ['soc'],
                       'entry_document': 'README.md'},
        'files': [{'path': path} for path in contents], 'settings_schema': {}}
    return build_capability_pack(declaration, contents).payload

# LLM: 本地安装直接走 PluginManagement.install_package_bytes，沿用真实 owner 安装表。
# 函数用途: 通过宿主本地包安装端口安装合成能力包。
def _install_local(agent, raw, *, operation_id, expected_revision=0):
    owner = resolve_owner_home(agent.home_paths.root, owner_identity_from_config(agent.config))
    context = plugin_management_context(
        owner,
        agent.home_paths,
        agent.config,
        agent.conversation_store.threads,
        actor_id='w11-test',
        channel='http',
        conversation_id=operation_id,
        is_admin=is_complete_local_admin_owner(agent.home_paths),
    )
    return PluginManagement(context).install_package_bytes(
        raw, operation_id=operation_id, expected_revision=expected_revision
    )

# LLM: 使用隔离真实 Gateway，不绑定远程包源，仅测试本地已安装包查验、卸载与合规。
# 函数用途: 提供启用本地业务网关的测试夹具。
@pytest.fixture
def packages(native_http):
    server, agent = native_http
    return server, agent

# LLM: 调用只经原 HTTP 与宿主凭据，身份不从 JSON 携带；base 通道用于本机管理员宿主。
# 函数用途: 发一笔 /client/business 请求并返回状态与标准信封。
def _call_w11_packages(server, action, params=None, *, key=None, revision=None):
    request = {'action': action, 'request_id': 'w11-' + action, 'params': params or {}}
    if key is not None:
        request['idempotency_key'] = key
    if revision is not None:
        request['expected_revision'] = revision
    status, _headers, raw = native_request((server, None), 'POST', '/client/business', request,
        headers={'X-Channel': 'http'})
    return status, json.loads(raw)


# LLM: 失败响应只在同一标准信封里报告，data 为空对象；不据 HTTP 文本猜原因。
# 函数用途: 断言失败信封的准确状态与错误码。
def _failed_w11_packages(server, action, params, code, status_code, *, key=None, revision=None):
    status, body = _call_w11_packages(server, action, params, key=key, revision=revision)
    assert status == status_code, json.dumps(body, ensure_ascii=False)
    assert body['state'] == 'failed' and body['data'] == {}, json.dumps(body, ensure_ascii=False)
    assert body['error']['code'] == code, json.dumps(body, ensure_ascii=False)
    return body


# LLM: 安装表是产品文件，测试只读原文并检查包是否仍在账上，不手写安装状态。
# 函数用途: 读取当前 owner 的安装表原文。
def _installations_text(agent):
    path = Path(agent.home_paths.owner_home_dir) / 'data' / 'plugins' / 'installations.json'
    assert path.is_file(), path
    return path.read_text(encoding='utf-8')

# LLM: 证据集合写入走宿主 Store，不手写状态文件；记录形状使用冻结集合定义。
# 函数用途: 在 v13 证据集合中种入一条合规证据。
def _seed_evidence(agent, rows):
    store = V13Store(agent.home_paths.owner_home_dir, owner_id=agent.home_paths.owner_id)

    # LLM: 一次事务写入全部合成证据。
    # 函数用途: 合并给定证据记录并返回数量。
    def mutate(current):
        current.update(rows)
        return {'seeded': len(rows)}

    return store.transaction('compliance_evidence', mutate,
        idempotency_key='seed-evidence-' + str(len(rows)), params_digest='seed')

# LLM: 规则事实来自 W7 集合，测试只种入冻结字段形状。
# 函数用途: 种入一条监控规则记录。
def _seed_rule(agent, rule_id, *, enabled):
    store = V13Store(agent.home_paths.owner_home_dir, owner_id=agent.home_paths.owner_id)

    # LLM: 规则只保留测试关心的结构化字段。
    # 函数用途: 写入合成规则。
    def mutate(current):
        current[rule_id] = {'rule_id': rule_id, 'space_id': None, 'name': rule_id,
                            'description': '', 'enabled': enabled, 'severity': 'medium',
                            'query': {'language': 'text', 'text': 'x'}, 'schedule': None,
                            'script_id': None, 'skill_ids': [], 'datasource_ids': [],
                            'mitre_techniques': [], 'tags': [], 'exclusions': [],
                            'origin': 'manual', 'scheduler_job_id': None, 'last_run': None,
                            'revision': 0, 'created_at': '2026-11-02T00:00:00+00:00',
                            'updated_at': '2026-11-02T00:00:00+00:00',
                            'owner_id': agent.home_paths.owner_id}
        return {'seeded': 1}

    return store.transaction('monitor_rules', mutate,
        idempotency_key='seed-rule-' + rule_id, params_digest='seed')







# LLM: 200/202 只用于完成或受理，error 必须为空；信封字段集合固定，不许夹带私有路径。
# 函数用途: 验证能力包与合规动作的标准信封形状。
def test_envelopes_w11_packages(packages):
    server, agent = packages
    _install_local(agent, _package(_PACKAGE_ID, '1.0.0'), operation_id='w11-envelope-install')
    for action, params in (('packages.inspect', {'package_id': _PACKAGE_ID}),
                           ('compliance.status', {'framework': 'soc2'})):
        status, body = _call_w11_packages(server, action, params)
        assert status == 200, json.dumps(body, ensure_ascii=False)
        assert set(body) == _ENVELOPE_KEYS, json.dumps(body, ensure_ascii=False)
        assert body['state'] == 'completed' and body['error'] is None
        assert body['effect_outcome'] == 'none'
        assert isinstance(body['allowed_actions'], list)
