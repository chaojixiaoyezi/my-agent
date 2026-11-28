# LLM: Pin the 529f4dff input contracts; descriptions may shrink without changing ownership or validation.
# 模块用途: 核对上下文瘦身后的工具参数、审计口径、错误分类和温度校验。
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.tool_specs import (
    build_create_subagents_model_spec,
    build_task_progress_model_spec,
)
from agent_py_agent.agent.capability.memory_tool import build_remember_model_spec
from agent_py_agent.agent.capability.skill_search_tool import build_skill_search_model_spec
from agent_py_agent.agent.contracts.error_taxonomy import classify_error, error_contract
from agent_py_agent.agent.conversation.goal_tools import UpdateGoalTool
from agent_py_agent.agent.ingestion.watch_tool_spec import build_watch_stream_model_spec
from agent_py_agent.agent.settings.model_provider_schema import ModelProfileError, validate_model
from agent_py_agent.agent.settings.services import _normalize
from agent_py_agent.agent.tooling import audit_records_tool as audit
from agent_py_agent.agent.tooling.package_build_tool import PackageBuildTool
from agent_py_agent.agent.tooling.package_install_tool import PackageInstallTool
from agent_py_agent.agent.tooling.task_credential_tool import RequestCredentialsTool
from agent_py_agent.tests.ctxopt_c7_contract_snapshot import (
    DESCRIPTION_HASHES as _DESCRIPTION_HASHES,
)
from agent_py_agent.tests.ctxopt_c7_contract_snapshot import (
    SCHEMA_HASHES as _SCHEMA_HASHES,
)

# 7101c9fa2 有意收窄：create_subagents 顶层只留 items/batch_summary（items 必填且非空、每项 goal 非空），说明改为
# “一项或多项统一用items”；task_progress 的 action 枚举去掉 create。以下四项按该提交后的当前生产 spec 重算，其余沿用冻结快照。
# WS-F2 显式扩展：request_credentials 支持 access_scope 范围（owner/group/task），按生产 spec 同步 hash。
# Workstream B 显式补齐嵌套参数中文 description（结构、类型、枚举与必填零删改），按当前生产 spec 同步 hash。
# remember 的 scope/scope_key 说明写明 global 与 <类型>:<id> 必填形式（结构、枚举、必填与校验零改），同步 hash。
# UWave 明确扩展 audit_records 的请求/消息链/工具遥测与分页字段；冻结扩展后的完整合同。
# M01 review: remember adds only the optional top-level list cursor string (Wave-1 S4 OL-10, f3651653e).
# M01 review: request_credentials adds optional auth_config.body_encoding json|form plus description text (FC1, fa2e6ebf8).
_SCHEMA_HASHES = {
    **_SCHEMA_HASHES,
    'create_subagents': 'ef1b9cf22c2f295fd45e0028a813a477a322410abdc9df9c4478a93918e5f5da',
    'create_subagents_media': 'ce6289c046eeb5401fdcc3e4e2a6e65ca5663f9e0d7b34468c5e8f633c26800b',
    'task_progress': 'c86032c3c99ec9d562d658b4b0e9503ee96974f4b6d98eaf309a2218c719b0d1',
    'remember': '124dda386030e5fe6c08600ad180abcc386c4ad62db770a3fd692569380f4aed',
    # M49 已发布的游标说明包含固定首查历史窗口及换代后的重查指引。
    'audit_records': 'aa673ba9ffe1500fbc8760f062cda9820d94da62fe34dd6440613e49b8b179ef',
    'request_credentials': '6ff4f8186220cb33fbd9bcfe882ad6e5a6e919cadf3d4fc7fbf0a725b3aa03e2',
    'update_goal': '390f15d94028bcccbf55e1a7532acc3ad803090bcdd2081f3ba5f259150ed680',
    'package_build': '0272c8997985e250c437530980369f6621b3c412b25e99ed688d46e40c7a209a',
    'watch_ordinary': 'f5f02b0fd146c611935d2c72edc96bd1af3863327623acf009b81603718daf86',
    'watch_audit_prepare': 'ca7e33908e3afe293dd5a9523d47dc5fb429db5e142cb4658a2e39df557ecce0',
    'watch_audit_binding': '5779ff5c662606744de469600a72dfba5033d77adc6663655e1b5307830dbedd',
    'watch_audit_source': '10ac093a7326198d63ae88cb625c9b8802e4709693f990c2ba79f2e0ce00c4b6',
}
# M01 review: request_credentials routes collected refs to run_command/browser-lite fill or configure+web_fetch (FC1).
_DESCRIPTION_HASHES = {
    **_DESCRIPTION_HASHES,
    'remember': '3c1caae9d04bf663488f7f086d4db61158a8f320650cd3a48cc839888b0776c8',
    'create_subagents': 'b653088995df2929e2d41b1e40a9ab6bfd014b46fedd8f86987810da58b29fa9',
    'request_credentials': 'ecbaa068dcfb2ba12878ebec1161379d7f3765bee51fa80ecf78c47943f082b2',
    'audit_records': '7840cb38479495190236671b35db4a09bf8e45b1cf7f50521baef2136b58a0c9',
}


# LLM: Only instantiate metadata; never execute tools or initialize an owner.
# 函数用途: 收集本次涉及的原生工具契约。
def _specs():
    specs = [build_create_subagents_model_spec(), build_task_progress_model_spec(),
             build_skill_search_model_spec(), build_remember_model_spec(),
             audit.AuditRecordsTool.model_spec, RequestCredentialsTool(None).model_spec,
             UpdateGoalTool.model_spec, PackageBuildTool.model_spec, PackageInstallTool.model_spec]
    result = {spec.name: spec for spec in specs}
    result['create_subagents_media'] = build_create_subagents_model_spec(input_media=True)
    for surface in ('ordinary', 'audit_prepare', 'audit_binding', 'audit_source', 'audit_coordinator'):
        result['watch_' + surface] = build_watch_stream_model_spec(surface=surface)
    return result


def _create_schema_legacy_view(schema):
    """逐项锁定已声明的审核线索与说明增量，其余验证字段仍用原摘要核对。"""
    result = deepcopy(schema)
    item = result['properties']['items']['items']
    props = item['properties']
    assert 'review_requirement_id' not in item.get('required', [])
    assert props.pop('review_requirement_id') == {'type': 'string', 'minLength': 1, 'maxLength': 128, 'description': '本次独立审核的候选编号。它是查询线索；审核时由宿主另核真实身份、原任务和版本。'}
    assert props['allowed_tools']['description'] == '初始工具选择。普通角色仍会补齐默认发现和任务工具。创建时需要精确清单请用 delegation_constraints.permitted_tools。所有工具仍受父级授权上界约束。'
    props['allowed_tools']['description'] = '一般省略；不完整列表不会剥夺子代理基础读写能力。'
    assert props['model'] == {
        'type': ['string', 'null'],
        'description': ('仅当用户要求或任务需要独立模型时填写。只选当前 owner 与父会话允许的可用配置；'
                        '同名多配置用回执中的 id，不传地址或密钥。省略、空字符串或 null 都继承父级模型。'
                        '每个 item 可分别选择；子孙默认继续继承其直接父级。'),
    }
    props['model'] = {
        'type': 'string', 'minLength': 1,
        'description': ('仅当用户要求或任务需要独立模型时填写。只认当前 owner 已新增配置；'
                        '同名多配置用回执中的 id，未知模型先请用户 /model 新增，不传地址或密钥。'
                        '每个 item 可分别选择；子孙默认继续继承其直接父级。'),
    }
    constraints = props['delegation_constraints']['properties']
    assert constraints['permitted_tools'].pop('description') == '创建时的精确工具清单，覆盖 allowed_tools 的默认补齐，不能超过父级当前权限。后续缺失能力须走原 capability_request 和父级裁决。审批不能绕过宿主禁用项、路径围栏或不可扩大的授权上界。'
    assert constraints['max_descendant_depth'].pop('description') == '交给该子代理的剩余后代代数（非根树绝对深度）：0 禁止它再派子代，1 允许再派一代；每次派工继承时减1，子代显式值必须小于父级原剩余值。省略表示继承父级剩余值减1；无父级限制时省略表示不加此限。'
    reviewer = '- reviewer: 独立审核子代理；核对原任务的结构化候选与证据，沿原账本登记独立审核；不执行候选或代替发布。；适用=需要独立身份核对明确候选、版本和证据并登记审核。；不适用=未设置；能力=read_only\n'
    assert props['role']['description'].count(reviewer) == 1
    props['role']['description'] = props['role']['description'].replace(reviewer, '')
    return result


# LLM: Canonical JSON includes descriptions as well as nested validation fields.
# 函数用途: 计算可复核的契约快照摘要。
def _sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


# LLM: Only TOOL-10's two ordinary parameter descriptions are allowed to change.
# 函数用途: 排除明示可改文案，保留所有动作和嵌套参数约束作比较。
def _ordinary_schema(schema):
    schema = deepcopy(schema)
    for name in ('action', 'source_adapter'):
        schema['properties'][name].pop('description', None)
    return schema


# LLM: Constants below were captured before editing the pristine 529f4dff tree.
# 函数用途: 防止描述调整偷偷改动任何七项工具输入schema或Audit表面。
@pytest.mark.parametrize('name', [
    'create_subagents', 'task_progress', 'skill_search', 'remember', 'audit_records',
    'request_credentials', 'update_goal', 'package_build', 'package_install',
    'create_subagents_media', 'watch_ordinary', 'watch_audit_prepare',
    'watch_audit_binding', 'watch_audit_source', 'watch_audit_coordinator',
])
def test_input_contract_is_unchanged(name):
    schema = _specs()[name].input_schema
    if name == 'watch_ordinary':
        schema = _ordinary_schema(schema)
    if name in {'create_subagents', 'create_subagents_media'}:
        schema = _create_schema_legacy_view(schema)
    assert _sha(schema) == _SCHEMA_HASHES[name]


# LLM: Check exact reviewed candidates without retaining the former long prose.
# 函数用途: 验证七个描述确实替换为任务给出的候选版本。
@pytest.mark.parametrize('name', ['create_subagents', 'task_progress', 'skill_search',
                                 'remember', 'audit_records', 'request_credentials', 'update_goal'])
def test_description_matches_candidate(name):
    assert _sha(_specs()[name].description) == _DESCRIPTION_HASHES[name]


# LLM: Both packaging metadata surfaces must route ordinary skills and native automation elsewhere.
# 函数用途: 验证打包安装说明及提示都保留用户明确要求和产品边界。
@pytest.mark.parametrize('tool', [PackageBuildTool, PackageInstallTool])
def test_packaging_is_explicit_and_not_a_skill_or_workflow(tool):
    spec = tool.model_spec
    for text in (spec.description, ' '.join(spec.hints.avoid_when)):
        assert '用户明确' in text
        for token in ('CAPABILITY.md', 'SKILL.md', 'workflows', 'scripts'):
            assert token in text


# LLM: Ordinary text stays compact; published actions remain unchanged even on the older baseline.
# 函数用途: 防止普通盯守继续携带整段Audit保证档说明，审计表面则保留原约束。
def test_watch_descriptions_are_surface_specific():
    ordinary = build_watch_stream_model_spec()
    audit_spec = build_watch_stream_model_spec(surface='audit_binding')
    adapter = ordinary.input_schema['properties']['source_adapter']['description']
    assert '命名 Audit' in adapter and 'sha256' in adapter
    assert 'record_keys' in adapter and 'checkpoint 必须是 JSON 对象' in adapter
    assert len(ordinary.description) < 250
    assert '每条完整记录' in audit_spec.description
    assert 'verdict_token' in audit_spec.input_schema['properties']['verdicts']['description']
    assert '保证档' not in ordinary.description


# LLM: Topic collectors must supply definitions even when the source context is unavailable.
# 函数用途: 核对审计字段解释从描述迁到真实回执，而不是消失。
@pytest.mark.parametrize('topic', ['decision', 'requests'])
def test_audit_topics_return_field_glossary(monkeypatch, topic):
    monkeypatch.setattr(audit, '_thread_ids', lambda store: ([], 0))
    monkeypatch.setattr(audit, '_observations', lambda *args: {'available': False})
    monkeypatch.setattr(audit, '_decision_owner_report', lambda owner, *args: {'owner_id': owner})
    from agent_py_agent.agent.tooling import audit_requests_topic
    monkeypatch.setattr(audit_requests_topic, 'requests_topic', lambda *args, **kw: {'available': False})
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_id='alice'), conversation_store=None)
    query = audit.AuditQuery(topic, 'owner', '', 0, 10)
    result = audit._TOPIC_COLLECTORS[topic](agent, query)
    glossary = result.get('field_glossary', {})
    assert 'send_intent_uncertain' in glossary
    assert 'usage' in glossary['send_intent_uncertain']
    if topic == 'decision':
        for key in ('jev_failures', 'not_sent_calls', 'input_tokens_estimated_unfinished',
                    'points.not_sent', 'status=skipped', 'reason=privacy_url',
                    'point_diagnostics.covered', 'not_called.label'):
            assert key in glossary
        assert 'HTTP' in glossary['not_sent_calls']
        assert '不是供应商回报' in glossary['input_tokens_estimated_unfinished']
        assert '不要对比或相加' in glossary['points.not_sent']
        assert '不要说成 0 次' in glossary['point_diagnostics.covered']
    glossary['send_intent_uncertain'] = 'tampered'
    assert audit._TOPIC_COLLECTORS[topic](agent, query)['field_glossary']['send_intent_uncertain'] != 'tampered'


# LLM: These deterministic denials require user/host intervention, never blind retry.
# 函数用途: 保证四个真实错误码具有准确类别与非重试恢复提示。
@pytest.mark.parametrize('code,category,fragment', [
    ('AGENTS_WRITE_USER_ONLY', 'permission', '/agents'),
    ('AGENTS_SOURCE_UNAVAILABLE', 'state', '来源'),
    ('AUDIT_CONSUMER_CONTEXT_UNAVAILABLE', 'state', '来源'),
    ('NETWORK_DISABLED', 'permission', '网络'),
])
def test_error_codes_are_known_non_retryable(code, category, fragment):
    result = error_contract(code)
    assert result.code == code
    assert result.category == category
    assert result.retryable is False
    assert fragment in result.recovery_hint
    assert classify_error('error_code=' + code).code == code


# LLM: Config keeps warning+fallback while model profile rejects the same booleans.
# 函数用途: 复现原配置归一化把布尔值当成温度数字的缺陷。
@pytest.mark.parametrize('value', [True, False])
def test_temperature_booleans_are_rejected_consistently(value):
    out = {'temperature': value}
    warnings = _normalize._normalize_temperature(out, SimpleNamespace(temperature=None))
    assert out['temperature'] is None
    assert len(warnings) == 1 and 'temperature' in warnings[0]
    with pytest.raises(ModelProfileError, match='温度'):
        validate_model(_profile(value))


# LLM: Keep config string formatting and profile canonical float formatting separately.
# 函数用途: 验证共用校验后两种既有输出格式、空值和非法值仍各守原合同。
@pytest.mark.parametrize('value,config,profile', [(0, '0.0', '0.0'), (2, '2.0', '2.0'),
                                                (' 0.70 ', '0.70', '0.7')])
def test_valid_temperature_keeps_caller_format(value, config, profile):
    out = {'temperature': value}
    assert _normalize._normalize_temperature(out, SimpleNamespace(temperature=None)) == []
    assert out['temperature'] == config
    assert validate_model(_profile(value))['temperature'] == profile


# LLM: Invalid numerics must not leak into sampling or become config failures.
# 函数用途: 覆盖范围、非有限数、对象和字符串的失败路径。
@pytest.mark.parametrize('value', [-1, 2.01, 'nan', 'inf', 'oops', {}, [1]])
def test_invalid_temperature_warns_or_raises(value):
    out = {'temperature': value}
    assert _normalize._normalize_temperature(out, SimpleNamespace(temperature=None))
    assert out['temperature'] is None
    with pytest.raises(ModelProfileError):
        validate_model(_profile(value))


# LLM: The profile helper input has no secret and exercises the public validator.
# 函数用途: 为温度校验构造最小合法模型档案。
def _profile(temperature):
    return {'provider_id': 'demo', 'model_name': 'demo', 'model_backend': 'openai_compatible',
            'model_context_window_tokens': 4096, 'temperature': temperature}


@pytest.mark.parametrize('name', ['create_subagents', 'create_subagents_media'])
def test_create_review_hint_is_optional_and_does_not_open_legacy_shape(name):
    from agent_py_agent.agent.tooling.input_schema import validate_tool_input

    schema = _specs()[name].input_schema
    old = {'items': [{'goal': '核对冻结材料', 'allowed_tools': ['read_file'],
                     'delegation_constraints': {'max_descendant_depth': 0, 'permitted_tools': ['read_file']}}]}
    assert validate_tool_input(old, schema).ok
    current = deepcopy(old)
    current['items'][0]['review_requirement_id'] = 'requirement'
    assert validate_tool_input(current, schema).ok
    for invalid in ('', 'x' * 129, True):
        current['items'][0]['review_requirement_id'] = invalid
        assert not validate_tool_input(current, schema).ok
    assert not validate_tool_input({'goal': '不能绕过items'}, schema).ok
    current['items'][0]['review_requirement_id'] = 'requirement'
    current['items'][0]['trusted_review'] = True
    assert not validate_tool_input(current, schema).ok
