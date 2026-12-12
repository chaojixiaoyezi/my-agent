"""内容采用复用原安全输入和工具批准绑定，普通业务凭据不能签出批准。"""
import json
import threading
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    build_tool_approval_request,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.permission_bridge import write_gateway_permission_decision
from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call
from agent_py_agent.tests.test_mega_business_api_actions import native_request


def approve_through_original_input(tmp_path, call, owner_id, decision_kind="approved"):
    request = build_tool_approval_request(call, request_id='content-request', round_number=1,
        call_index=0, description='确认指定资料版本', require_human=True, owner_id=owner_id)
    path = tmp_path / 'content-chunks.jsonl'
    writer = BufferedChunkStreamWriter(path, interactive_approvals=True,
        approval_mode_decision_provider=lambda request: pytest.fail("人工确认不能调用自动批准器"))
    result = {}
    worker = threading.Thread(target=lambda: result.update(writer.request_permission(request.to_dict())))
    worker.start()
    deadline = time.monotonic() + 3
    while not path.exists() or 'permission_requested' not in path.read_text():
        assert time.monotonic() < deadline
        time.sleep(.01)
    write_gateway_permission_decision(path, request, ToolApprovalDecision(request.permission_id, decision_kind))
    worker.join(3)
    assert not worker.is_alive()
    decision = ToolApprovalDecision.from_mapping(result)
    return request.approved_binding(decision) if decision.approved else None








# MCP 代理调用 effect 为 dangerous：空集合或包含该 effect 的本人确认都覆盖管理员 auto/Full Access。
@pytest.mark.parametrize('effects', [(), ('dangerous',)])
def test_human_mcp_policy_overrides_admin_auto_and_effect_filter(tmp_path, effects):

    from agent_py_agent.agent.tooling.models import ApprovalPolicy
    from agent_py_agent.tests.test_admin_full_access_mcp import invoke, mcp_case

    _, registry, client, tool = mcp_case(tmp_path)
    tool.runtime_policy = replace(tool.runtime_policy,
        approval_policy=ApprovalPolicy('always', always_effects=effects, require_human=True))
    outcome = invoke(registry, tool)
    assert outcome.decision.status == 'ask'
    assert outcome.decision.evidence['human_confirmation_required'] is True
    assert client.calls == []


def test_human_policy_only_covers_declared_always_effects(tmp_path):
    from agent_py_agent.agent.tooling.models import ApprovalPolicy
    from agent_py_agent.tests.test_admin_full_access_mcp import invoke, mcp_case

    # 本人确认只作用于 always_effects 声明的 effect；未声明的 dangerous 调用沿 always 范围外的原合同，不连带弹窗。
    _, registry, client, tool = mcp_case(tmp_path)
    tool.runtime_policy = replace(tool.runtime_policy,
        approval_policy=ApprovalPolicy('always', always_effects=('read_only',), require_human=True))
    outcome = invoke(registry, tool)
    assert outcome.decision.status == 'allow'
    assert 'human_confirmation_required' not in outcome.decision.evidence
    assert len(client.calls) == 1






@pytest.mark.parametrize('secret_field', ['password', 'api_key', 'database_password', 'authorization', 'client_secret'])
def test_human_approval_redacts_opaque_nested_fields_without_changing_binding(secret_field):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.tool_loop.round_execution import _approval_description
    from agent_py_agent.agent.tooling.runtime_contracts import ToolCall

    secret = 'ordinary opaque credential value without recognizable prefix'
    arguments = {'action': 'approve-material', 'expected_revision': 17,
        'params': {'asset_id': 'asset-public-target', 'version_ref': 'version-public-target',
            'space_id': 'space-public-target', 'evidence_ref': '[RUN_STATUS] private runtime text',
            'nested': [{secret_field: secret}, {secret_field: {'opaque': secret}}],
            'public_note': 'public description ' * 700}}
    call = ToolCall(call_id='key-aware-approval', tool_name='human_mcp_tool', arguments=arguments,
        source_protocol='native', schema_hash='sha256:display-test', run_id='display-run',
        turn_id='display-turn', attempt_id='display-attempt')
    before, binding_hash = json.dumps(call.arguments, sort_keys=True), call.args_hash
    description = _approval_description(SimpleNamespace(agent=SimpleNamespace()), 1, call, require_human=True)
    assert secret not in description
    assert '<redacted>' in description
    assert '（内部运行状态已省略）' in description
    for target in ('asset-public-target', 'version-public-target', 'space-public-target', '17'):
        assert target in description[:700]
    assert binding_hash in description
    assert json.dumps(call.arguments, sort_keys=True) == before and call.args_hash == binding_hash
    assert 'public description ' * 700 in description.split('完整参数（已净化）：', 1)[1]
