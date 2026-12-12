"""W12 指标的真实 Store、统一 execute_business 及冻结用量链路回归。"""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.tests.test_v13_w0_harness import v13_call
from agent_py_agent.tests.test_v13_w0_harness import v13_host as v13_host
from agent_py_agent.tests.test_v13_w0_harness import v13_native as v13_native


# LLM: 时间固定在 UTC 整点，不受实际测试时间与机器时区影响。
# 函数用途: 为种入账本生成时间戳。
def _at(case, seconds):
    return datetime.fromtimestamp(case.now + seconds, timezone.utc).isoformat()










# LLM: 完整遵循 W8 告警记录形状；changes 只用于明确的测试变量。
# 函数用途: 构造可审计的合成告警账本输入。
def _alert(case, identifier, changes=None):
    row = {'alert_id': identifier, 'space_id': case.space, 'owner_id': case.owner,
        'title': '账本告警', 'description': '', 'severity': 'high', 'status': 'new',
        'verdict': None, 'ai_confidence': None, 'disposition': None, 'rule_id': 'rule-a',
        'source': 'monitor', 'external_ref': None, 'entities': [], 'techniques': [],
        'assignee': 'analyst-a', 'case_id': None, 'tags': [], 'evidence_refs': [],
        'acknowledged_at': None, 'resolved_at': None, 'revision': 1,
        'created_at': _at(case, -3600), 'updated_at': _at(case, -3600)}
    row.update(changes or {})
    return row


# LLM: 完整 W8 case 没有 source 字段；样本通过规范 tag 或关联告警排除。
# 函数用途: 构造真实 Store 可持久化的 case 输入。
def _case(case, identifier, changes=None):
    row = {'case_id': identifier, 'space_id': case.space, 'owner_id': case.owner,
        'title': '账本案件', 'description': '', 'severity': 'high', 'status': 'open',
        'assignee': 'analyst-a', 'alert_ids': [], 'merged_into': None, 'tags': [],
        'custom_values': {}, 'closed_at': None, 'revision': 1,
        'created_at': _at(case, -3600), 'updated_at': _at(case, -3600)}
    row.update(changes or {})
    return row


# LLM: 反馈有准确 alert_id 与创建时间，不能只用最后一条列表位置决定覆盖。
# 函数用途: 构造规范人工反馈记录。
def _feedback(case, identifier, alert_id, changes=None):
    row = {'override_id': identifier, 'alert_id': alert_id, 'space_id': case.space,
        'rule_id': 'rule-a', 'original_verdict': 'true_positive', 'override_verdict': 'benign',
        'reason': '人工复核', 'analyst': 'analyst-a', 'source': 'override', 'owner_id': case.owner,
        'revision': 1, 'created_at': _at(case, -60), 'updated_at': _at(case, -60)}
    row.update(changes or {})
    return row


# LLM: SLA 按空间和严重度存储，分钟与空目标都来自规范契约。
# 函数用途: 种入一份真实 SLA 策略。
def _sla(case, minutes=30):
    return {'space_id': case.space, 'owner_id': case.owner, 'revision': 1,
        'created_at': _at(case, -86400), 'updated_at': _at(case, -86400),
        'policies': [{'severity': level, 'ack_minutes': None, 'resolve_minutes': minutes}
            for level in ('info', 'low', 'medium', 'high', 'critical')]}


# LLM: W8 调查关联实际 task；无 task 的缺口由动作显式返回未知。
# 函数用途: 构造规范调查运行记录。
def _investigation(case, identifier, task_id, changes=None):
    row = {'run_id': identifier, 'space_id': case.space, 'owner_id': case.owner,
        'case_id': None, 'alert_id': None, 'mode': 'analysis', 'job_id': 'job-' + identifier,
        'task_id': task_id, 'agent_id': None, 'state': 'completed', 'verdict': None,
        'summary': None, 'artifact_ids': [], 'started_at': _at(case, -1800),
        'finished_at': _at(case, -60), 'revision': 1, 'created_at': _at(case, -1800),
        'updated_at': _at(case, -60)}
    row.update(changes or {})
    return row
























# LLM: 用真实 ConversationStore 追加模型事件，不手写 usage.get 返回或替换生产 reader。
# 函数用途: 在规范模型账本记录一次合成供应商用量和尝试次数。
def _append_usage(case, thread_id, task_id, event_id, input_tokens, age=-60):
    return case.host.conversation_store.model_usage.append_once({
        'event_id': event_id, 'thread_id': thread_id, 'request_id': 'request-' + event_id,
        'run_id': 'run-' + event_id, 'task_id': task_id, 'source': 'model', 'now': case.now + age,
        'model_calls': {'schema': 'model_call_summary.v1', 'physical_model_attempt_count': 2, 'models': ['model-a'],
            'model_attempt_counts': {'model-a': 2},
            'usage_breakdown': {'provider': {'input_tokens': input_tokens, 'output_tokens': 7,
                'cache_read_input_tokens': 0, 'cache_write_input_tokens': 0, 'call_count': 1}},
            'purpose_breakdown': {'schema': 'model_call_purpose_breakdown.v1', 'decision': {'physical_model_attempt_count': 2,
                'status_counts': {'finished': 2}, 'usage_breakdown': {'provider': {
                    'input_tokens': input_tokens, 'input_tokens_reported_call_count': 1}}}}}})


# LLM: 追加返回时来源投影可能仍在复用池上排空，覆盖由原维护入口分片补全；读前先等本进程排空者退役，
#   再按维护入口推进到完整，用例的 FD、读取计量和断言只覆盖请求本身。
# 函数用途: 把刚追加的用量来源结清到完整覆盖。
def _settle_usage(store):
    assert store.model_usage.wait_window_sources(5)
    for _ in range(64):
        if store.model_usage.prepare_window_sources(limit=128)['coverage'] == 'complete':
            return
    pytest.fail('usage source coverage did not settle')


















# LLM: 共享 fixture 启动隔离真实 HTTP Server，客户端解析真实响应，不手写 JSON 返回。
# 函数用途: 验证原生运输、SOC 别名与闭合参数失败信封。
def test_native_http_soc_alias_and_closed_params(v13_native):
    status, result = v13_call(v13_native, 'metrics.soc', {}, user='business-alice')
    alias_status, alias = v13_call(v13_native, 'telemetry.soc_metrics.get', {}, user='business-alice')
    assert status == alias_status == 200, (result, alias)
    assert result['state'] == alias['state'] == 'completed'
    assert result['error'] is None and alias['error'] is None
    assert result['data'] == alias['data']
    assert result['data']['mttd_seconds'] is None and result['data']['analysts'] == []
    status, rejected = v13_call(v13_native, 'metrics.dashboard', {'owner_id': 'other'}, user='business-alice')
    assert status == 400 and rejected['error']['code'] == 'INVALID_SCHEMA'
    assert rejected['state'] == 'failed' and rejected['data'] == {}
