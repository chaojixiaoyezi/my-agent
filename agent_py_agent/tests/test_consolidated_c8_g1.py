"""Consolidated tests for shard c8 (test_consolidated_c8_g1.py).

Merged sources: test_v13_w0_store.py, test_v13_w10_access_review.py, test_v13_w11_autonomy.py, test_v13_w11_onboarding.py
(the business-API conversation and package suites were removed with business spaces).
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

import pytest

from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.session.manager import SessionManager
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_v13_w0_harness import v13_space

pytest_plugins = ('agent_py_agent.tests.test_v13_w0_harness',)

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
