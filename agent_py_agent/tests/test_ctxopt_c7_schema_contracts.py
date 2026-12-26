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
from agent_py_agent.agent.capability.memory_search_tool import build_memory_search_model_spec
from agent_py_agent.agent.capability.memory_tool import build_remember_model_spec
from agent_py_agent.agent.capability.skill_search_tool import build_skill_search_model_spec
from agent_py_agent.agent.contracts.error_taxonomy import classify_error, error_contract
from agent_py_agent.agent.conversation.goal_tools import UpdateGoalTool
from agent_py_agent.agent.settings.model_provider_schema import ModelProfileError, validate_model
from agent_py_agent.agent.settings.services import _normalize
from agent_py_agent.agent.tooling import audit_records_tool as audit
from agent_py_agent.agent.tooling.channel_messages_tool import ChannelMessagesTool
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
# 发卡拒绝新增宿主专用提示，提供方投影不变。有效期仍只接受 0 或 60 到 31536000，数值边界单列以保留超界提示。
# R3-1 空间凭据池：request_credentials 只新增可选 alias(系统别名)/expiry_warning_seconds，credential_name 说明去掉“本人优先”；其余结构零改。
# 两步登录新增可选 auth_config.preflight，保留表单编码和浏览器入口。
_SCHEMA_HASHES = {
    **_SCHEMA_HASHES,
    # 精简派工、进度与目标说明，派工哈希直接覆盖含审核字段的完整原生定义。
    'create_subagents': 'b5b2b703d502e218042d7fbed1bba0a98e2e5375e07cd0a2fe64f77de431d11d',
    'create_subagents_media': '7d8c5a740ddb73f7d6e9a9a200834c0a43e284794ca935577b6354ec16f0a3e4',
    'task_progress': '19c1da2f85e49ae0dd39905eaebef4a6109662f73cd96f0a3055a790beabeaba',
    # evidence_refs 的说明补上 user_explicit 不填；结构、枚举、必填与校验零改。
    'remember': '93ca14836b31e1cce710eb3bab5a4f1863be7d39fca1f503fce1f3a45f12b5ac',
    # 技能检索和审计只精简中文说明，结构约束与游标语义保持不变。
    'skill_search': 'a600a76616279d5e4c9dde1ffa0de5d083a3b414cf3050b7a7257e757878aec6',
    'audit_records': '671f12ba14664cf9368fcb4f28a5366f6428cfc8675357b1c0382bdd1a8b9cda',
    'request_credentials': '425bdbd261431ec57cebe3aa912f880b019cd8077e9d946631a0d5da5386a7c6',
    'update_goal': 'f9156b55a894e257e2111fc5193b3d6dd406e01e5546b65e5f361feba1476e41',
    # 打包格式和双语提示移入 declaration，供 schema_request 按字段读取。
    'package_build': '549103e839535678b535b1ba5e6fcb7dda082f2c28a66bbd4bda57da1012e15e',
}
# M01 review: request_credentials routes collected refs to run_command/browser-lite fill or configure+web_fetch (FC1).
# R3-1 空间凭据池：说明改为一空间一池、web_fetch 自动匹配、credential_target/credential_targets 与 401/403/不可达分类。
# 12-11 最小化公民：skill_search 描述移除 workflow，改为 skill、script 和 capability_package。
# 凭据卡说明保留登录编码、复用与确认合同，补充禁止静默缩小使用范围的提示。
_DESCRIPTION_HASHES = {
    **_DESCRIPTION_HASHES,
    'update_goal': '16054062ae7aef2b7dac49f478d334484b81256395af833269c0db9a50483da0',
    'task_progress': '631629320ffcc5dcaaa3d0f3b697d9066a69ae09fd530d695cbd6c4280f9b188',
    # p1-fix-c：按全名查询只回有或没有，不列其他项。
    'skill_search': '72f0664286f9fc4e6e8675c6c38b2bdcc77f63fa4bcadbac41128c747ff8c182',
    'remember': 'ffca44e00346e6369415f45d0673fa9585f247ef8c6c702c9fd1754de7d7c206',
    'create_subagents': 'ad176f66559221beea4c8c0dde2348086bdecda95d3d7ff74b942b4d9dd89521',
    'audit_records': '1ceff33be0da344da95719da2845095ee1919ed2eec7d6b1ce8fd9336a83ee81',
}


# LLM: Only instantiate metadata; never execute tools or initialize an owner.
# 函数用途: 收集本次涉及的原生工具契约。
def _specs():
    specs = [build_create_subagents_model_spec(), build_task_progress_model_spec(),
             build_skill_search_model_spec(), build_remember_model_spec(),
             audit.AuditRecordsTool.model_spec, RequestCredentialsTool(None).model_spec,
             UpdateGoalTool.model_spec, PackageBuildTool.model_spec, PackageInstallTool.model_spec,
             build_memory_search_model_spec(), ChannelMessagesTool.model_spec]
    result = {spec.name: spec for spec in specs}
    result['create_subagents_media'] = build_create_subagents_model_spec(input_media=True)
    return result


def _assert_create_schema_details(schema):
    """直接校验精简后的说明，完整原生结构连同审核字段一起纳入摘要。"""
    item = schema['properties']['items']['items']
    props = item['properties']
    assert 'review_requirement_id' not in item.get('required', [])
    assert props['review_requirement_id'] == {
        'type': 'string', 'minLength': 1, 'maxLength': 128,
        'description': '独立审核候选编号，宿主另核身份、任务和版本。',
    }
    assert props['allowed_tools']['description'] == '初选，普通角色会补齐默认工具。精确限制用 delegation_constraints.permitted_tools。'
    assert props['model'] == {
        'type': ['string', 'null'],
        'description': '用 user_config 或 self_map 查获准的模型名或编号，同名用编号。省略、空串或 null 继承父级，勿传密钥。',
    }
    constraints = props['delegation_constraints']['properties']
    assert constraints['permitted_tools']['description'] == '精确清单，覆盖 allowed_tools 的默认补齐。补权走 capability_request，审批不能绕过父级限制。'
    assert constraints['max_descendant_depth']['description'] == '剩余代数，每代减一，0 禁止再派。'
    assert props['role']['description'].count('reviewer 独立审核子代理 read_only') == 1


# LLM: Canonical JSON includes descriptions as well as nested validation fields.
# 函数用途: 计算可复核的契约快照摘要。
def _sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


# LLM: Constants below were captured before editing the pristine 529f4dff tree.
# 函数用途: 防止描述调整偷偷改动任何七项工具输入schema或Audit表面。
@pytest.mark.parametrize('name', [
    'create_subagents', 'task_progress', 'skill_search', 'remember', 'audit_records',
    'request_credentials', 'update_goal', 'package_build', 'package_install', 'create_subagents_media',
])
def test_input_contract_is_unchanged(name):
    schema = _specs()[name].input_schema
    if name in {'create_subagents', 'create_subagents_media'}:
        _assert_create_schema_details(schema)
    assert _sha(schema) == _SCHEMA_HASHES[name]


# LLM: Check exact reviewed candidates without retaining the former long prose.
# 函数用途: 核对已审定的说明文字。
@pytest.mark.parametrize('name', ['create_subagents', 'task_progress', 'skill_search',
                                 'remember', 'audit_records', 'request_credentials', 'update_goal',
                                 'memory_search', 'channel_messages'])
def test_description_matches_candidate(name):
    assert _sha(_specs()[name].description) == _DESCRIPTION_HASHES[name]


def test_credential_card_description_explains_consumers_and_login_body_encoding():
    spec = RequestCredentialsTool(None).model_spec
    assert 'run_command' in spec.description and 'browser-lite.fill' in spec.description
    assert 'web_fetch前先configure' in spec.description
    assert 'auth_config.body_encoding默认json，表单用form' in spec.description


def test_native_skill_search_requires_kind_and_owner_readback():
    description = build_skill_search_model_spec().description
    assert all(kind in description for kind in ('skill', 'script', 'capability_package'))
    assert 'workflow' not in description
    assert 'kind=skill' in description and 'next_read' in description
    assert '本人范围的技能 ID' in description


# LLM: Both packaging metadata surfaces must route ordinary skills and native automation elsewhere.
# 函数用途: 验证打包安装说明及提示都保留用户明确要求和产品边界。
@pytest.mark.parametrize('tool', [PackageBuildTool, PackageInstallTool])
def test_packaging_is_explicit_and_not_a_skill_or_workflow(tool):
    spec = tool.model_spec
    for text in (spec.description, ' '.join(spec.hints.avoid_when)):
        assert '用户明确' in text
        for token in ('CAPABILITY.md', 'SKILL.md', 'scripts'):
            assert token in text


# LLM: Topic collectors must supply definitions even when the source context is unavailable.
# 函数用途: 核对审计字段解释从描述迁到真实回执，而不是消失。
@pytest.mark.parametrize('topic', ['decision', 'requests'])
def test_audit_topics_return_field_glossary(monkeypatch, topic):
    store = SimpleNamespace(
        model_usage=SimpleNamespace(audit_thread_ids=lambda *, since: []),
        threads=SimpleNamespace(audit_candidates=lambda ids: ([], 0, False)),
    )
    monkeypatch.setattr(audit, '_observations', lambda agent, owners, query: {'available': False})
    monkeypatch.setattr(audit, '_decision_owner_report', lambda owner, host, ids, query: {'owner_id': owner})
    from agent_py_agent.agent.tooling import audit_requests_topic
    monkeypatch.setattr(audit_requests_topic, 'requests_topic', lambda agent, query, *, max_owners: {'available': False})
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_id='alice'), conversation_store=store)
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
# 函数用途: 保证保留的错误码具有准确类别与非重试恢复提示。
@pytest.mark.parametrize('code,category,fragment', [
    ('AGENTS_WRITE_USER_ONLY', 'permission', '/agents'),
    ('AGENTS_SOURCE_UNAVAILABLE', 'state', '来源'),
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

# p2-desc + broker-b2（12-11 合并）：按真模型测试收紧说明；request_credentials 增加 preflight 两步登录。
_SCHEMA_HASHES = {
    **_SCHEMA_HASHES,
    'request_credentials': 'd01d40675b93c6f1fa22bdd308f655e78057d5ec5abc2b51d3fdd4f418b639e8',
}
_DESCRIPTION_HASHES = {
    **_DESCRIPTION_HASHES,
    'create_subagents': '401587150a826337d30bc785eb34633f55bc569224e86e25c09007f0f17cfd53',
    'task_progress': '94d82078e87c120893bf3a7eeb0b0da2d7e6ad3253b5ac592903c46595bdb4a5',
    'remember': '76559007c2450169afa2b3bdafce8c7743ea7ec0b67673240f7acbe9c258a234',
    # 仅说明更新：查询范围与停止条件、别名查账和固定脚本的宿主调用说明。输入快照不变。
    'request_credentials': '98daf8e3111d773309cee4b2f41b79807b0e68d9681365197adc35e63b297cb9',
    'memory_search': '76bc3cecf07b2d896983ee76a03e3578e233bd355099dda78157b05c03429b05',
    'channel_messages': 'c22b941c0c12027b5a2e1d965090c1e3888cad1960046cc2cd1be09bb9966124',
}
