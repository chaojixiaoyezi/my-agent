"""模型对同一错误取得可执行的恢复入口，并保留未确认效果。"""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.delivery_contracts import MAX_PENDING_DELIVERY_COUNT
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.capability.router import CapabilityCard, CapabilityRouter
from agent_py_agent.agent.capability.skill_search_tool import (
    SkillSearchTool,
    build_skill_search_model_spec,
)
from agent_py_agent.agent.contracts.errors import error_contract
from agent_py_agent.agent.contracts.recovery import (
    RecoveryEnvelopeRequest,
    recovery_envelope_from_gate_payload,
)
from agent_py_agent.agent.plugin_management import _enable_policy
from agent_py_agent.agent.tooling.asset_delivery_tool import AssetDeliveryTool
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.user_space.task_credential_material import classify_credential_exception
from agent_py_agent.agent.user_space.task_credential_storage import CredentialInputError
from agent_py_agent.tests.test_cross_owner_asset_delivery import kit  # noqa: F401
from agent_py_agent.tests.test_plugin_management import manager


@pytest.mark.parametrize('sender', ['local/main', 'providers/feishu/users/ou_fixture'])
@pytest.mark.parametrize(('failure', 'code', 'next_step'), [
    ('missing_target', 'DELIVERY_TARGET_NOT_FOUND', 'targets'),
    ('blocked', 'DELIVERY_BLOCKED_BY_RECIPIENT', '停止'),
    ('missing_dependency', 'ASSET_DELIVERY_DEPENDENCY_MISSING', 'missing_refs'),
    ('missing_asset', 'ASSET_NOT_FOUND', 'scripts(action="list"'),
    ('secret', 'ASSET_DELIVERY_SECRET_DETECTED', 'allow_secret_placeholder_replace'),
    ('quota', 'ASSET_DELIVERY_QUOTA_EXCEEDED', 'asset_delivery(action="inbox"'),
])
def test_unpublished_delivery_refusals_explain_preflight(kit, sender, failure, code, next_step):  # noqa: F811
    tool = AssetDeliveryTool(kit.root, sender)
    recipient = 'local/alice'
    asset = {'asset_kind': 'workflow', 'asset_id': 'partial'}
    if failure == 'missing_target':
        recipient = 'providers/feishu/users/ou_absent'
    elif failure == 'blocked':
        kit.service.update_blocklist(recipient, 'add', sender)
    elif failure == 'missing_dependency':
        descriptor = AssetDescriptor('partial', 'workflow', '缺少依赖')
        definition = WorkflowDefinition(descriptor, (
            WorkflowStepSpec('collect', '取数', 'deterministic_script', script_id='absent'),))
        WorkflowStore(kit.root / 'owners' / sender).save_workflow(definition)
    elif failure in ('secret', 'quota'):
        ScriptStore(kit.root / 'owners' / sender).save_script(AssetDescriptor('probe', 'script', '核对'), 'print("{}")')
        asset = {'asset_kind': 'script', 'asset_id': 'probe'}
        if failure == 'secret':
            asset['note'] = 'api_key = "synthetic-' + 'x' * 20 + '"'
        else:
            for _ in range(MAX_PENDING_DELIVERY_COUNT):
                kit.service.send_bundle(sender, recipient, 'script', 'probe')
    before = kit.service.list_inbox('local/alice')['deliveries']
    reply = tool.execute({'action': 'send', 'recipient_owner_id': recipient, **asset})
    assert not reply.ok and reply.result_envelope['error_code'] == code
    assert reply.result_envelope['effect_outcome'] == reply.effect_outcome == 'not_started'
    assert next_step in reply.next_action and kit.service.list_inbox('local/alice')['deliveries'] == before


def test_ambiguous_receive_keeps_inbox_pending_and_offers_safe_choices(kit, monkeypatch):  # noqa: F811
    from agent_py_agent.agent.assets import script_store_support

    sender = 'providers/feishu/users/ou_fixture'
    home = kit.root / 'owners' / sender
    ScriptStore(home).save_script(AssetDescriptor('Collect', 'script', '核对'), 'print("{}")')
    sent = AssetDeliveryTool(kit.root, sender).execute({
        'action': 'send', 'recipient_owner_id': 'local/alice', 'asset_kind': 'script', 'asset_id': 'Collect'})
    assert sent.ok
    delivery_id = sent.result_envelope['delivery_id']
    records = {'script:' + name: {'id': name} for name in ('COLLECT', 'collect')}
    monkeypatch.setattr(script_store_support, '_raw_catalog', lambda _: records)
    receiver = AssetDeliveryTool(kit.root, 'local/alice')
    reply = receiver.execute({'action': 'accept', 'delivery_id': delivery_id, 'conflict_strategy': 'skip'})
    assert reply.error_code == 'ASSET_DELIVERY_CONFLICT_AMBIGUOUS' and reply.effect_outcome == 'not_started'
    assert 'keep_both_rename' in reply.next_action and '拒收' in reply.next_action
    assert kit.service.list_inbox('local/alice')['deliveries'][0]['status'] == 'pending'


@pytest.mark.parametrize(('code', 'action'), [
    ('TOOL_NOT_ALLOWED', 'request_capability'), ('DOCUMENT_UNVERIFIED', 'change_strategy'),
    ('TOOL_RUNTIME_ERROR', 'manual_review'), ('TOOL_INVOCATION_VALIDATOR_FAILED', 'report_blocker'),
    ('TOOL_GUARDRAIL_NO_PROGRESS_BLOCKED', 'change_strategy'),
])
def test_gate_uses_specific_action_for_tool_failure(code, action):
    envelope = recovery_envelope_from_gate_payload(RecoveryEnvelopeRequest(
        gate='tool', status='NEED_REPAIR', allowed=False, findings=[{'code': code}]))
    item = envelope.actions[0]
    assert envelope.recommended_action == item['recommended_action'] == action
    assert not item['retryable'] and item['recovery_hint'] == error_contract(code).recovery_hint


@pytest.mark.parametrize('code', ['TOOL_TIMEOUT', 'TOOL_EXECUTION_FAILED'])
def test_transient_tool_failure_retries_only_with_prelaunch_receipt(code):
    for outcome, retryable, action in (
        ('not_started', True, 'retry'), ('unknown', False, 'manual_review'),
        ('failed', False, 'manual_review'), ('', False, 'manual_review'),
    ):
        handler = ToolHandlerOutcome('probe', False, '', error_code=code, effect_outcome=outcome)
        result = ToolResult('call', 'probe', 'failed', error_code=code, effect_outcome=outcome)
        assert handler.retryable is result.retryable is retryable
        assert handler.recommended_action == result.recommended_action == action
        assert handler.recovery_hint == result.recovery_hint
        assert 'effect_outcome' in handler.recovery_hint


def test_explicit_unknown_read_timeout_stops_after_one_actual_dispatch(tmp_path):
    from agent_py_agent.tests.test_registry_resilience_contract import FlakyReadTool, _execute

    class UnknownRead(FlakyReadTool):
        def execute(self, params):
            self.calls += 1
            return ToolHandlerOutcome('flaky_read', False, 'timeout', error_code='TOOL_TIMEOUT',
                                      effect_outcome='unknown')

    tool = UnknownRead()
    result = _execute({'tool': 'flaky_read'}, {'flaky_read': tool}, tmp_path)
    assert tool.calls == 1 and result.effect_outcome == 'unknown'
    assert not result.retryable and result.recommended_action == 'manual_review'
    assert result.recovery_hint == error_contract('TOOL_TIMEOUT').recovery_hint


def test_stale_state_allows_fresh_read_but_refuses_replaying_a_write():
    for effect, outcome, retryable in (
        ('read_only', 'not_started', True), ('mutating', 'not_started', False),
        ('read_only', 'unknown', False), ('', '', False),
    ):
        result = ToolResult('call', 'probe', 'failed', error_code='STALE_VERSION', effect_outcome=outcome,
                            metadata={'action_decision': {'resolved_effect': effect}})
        assert result.retryable is retryable
        assert result.recommended_action == 'change_strategy'
        assert 'file_version' in result.recovery_hint and 'expected_version' in result.recovery_hint


def test_terminal_gate_does_not_offer_tool_retry_after_backoff():
    envelope = recovery_envelope_from_gate_payload(RecoveryEnvelopeRequest(
        gate='tool', status='DENY', allowed=False, findings=[{'code': 'TOOL_OPERATION_BUSY_CONFLICT'}]))
    assert envelope.terminal and envelope.recommended_action == 'report_blocker'
    assert not envelope.actions[0]['retryable']


def test_enable_policy_uses_live_change_in_both_directions(tmp_path):
    service, _ = manager(tmp_path)
    config = SimpleNamespace(capability_pack_mcp_enabled=False)
    context = replace(service.context, config=config, capability_pack_mcp_enabled=False)
    for value in (False, True, False):
        config.capability_pack_mcp_enabled = value
        assert _enable_policy(context, {}).pack_mcp_enabled is value


def test_credential_call_guidance_matches_each_tool_schema():
    error = CredentialInputError('TOOL_INVALID_ARGUMENTS', '无效引用')
    script = classify_credential_exception(error, tool_name='scripts')
    shell = classify_credential_exception(error, tool_name='run_command')
    assert 'scripts(action="run", script_id=' in script['next_action'] and 'command=' not in script['next_action']
    assert 'run_command(command=' in shell['next_action']
    typed = ValueError('拒绝')
    typed.error_code = 'CREDENTIAL_NOT_FOUND'
    answer = classify_credential_exception(typed, tool_name='scripts')
    assert 'operation="status"' in answer['next_action'] and '飞书' not in answer['next_action']


@pytest.mark.parametrize('name', ['scripts', 'workflows'])
def test_structured_refusal_survives_outer_handler(tmp_path, monkeypatch, name):
    from agent_py_agent.agent.assets.asset_dependents import AssetActionError

    tool = (ScriptsTool if name == 'scripts' else WorkflowsTool)(tmp_path)

    def refuse(params, **kwargs):
        raise AssetActionError('ASSET_CHANGE_APPROVAL_REQUIRED', {'next_action': '请本人批准这次修改。'})

    monkeypatch.setattr(tool, '_dispatch', refuse)
    outcome = tool.execute({'action': 'list'})
    assert not outcome.ok and outcome.effect_outcome == 'not_started'
    assert outcome.next_action == outcome.result_envelope['next_action'] == '请本人批准这次修改。'


def test_skill_and_delivery_descriptions_identify_next_read_and_receipt():
    skill = build_skill_search_model_spec()
    assert 'next_read' in skill.description and 'categories' in skill.description
    denial = SkillSearchTool(SimpleNamespace()).execute({'action': 'get', 'resource_path': 'entry.md'})
    assert 'package_id' in denial.next_action and denial.effect_outcome == 'not_started'
    desc = AssetDeliveryTool.model_spec.description
    assert all(term in desc for term in ('targets', 'preview', 'send', 'inbox', 'accept', 'toggle'))


def test_skill_search_stale_and_conflicting_pages_restart_same_query():
    cards = [CapabilityCard(id=name, kind='skill', name=name, description='发票核对', metadata={
        'stable_id': name, 'category': 'finance'}) for name in ('invoice-a', 'invoice-b')]
    tool = SkillSearchTool(SimpleNamespace(capability_router=CapabilityRouter(extra_cards=cards)))
    query = {'action': 'search', 'query': '发票核对', 'category': 'finance', 'limit': 1}
    first = tool.execute(query)
    assert first.ok
    cursor = json.loads(first.output)['next_cursor']
    assert cursor
    for position, code in (({'cursor': 'expired:1'}, 'SKILL_SEARCH_CURSOR_STALE'),
                           ({'cursor': cursor, 'offset': 0}, 'SKILL_SEARCH_CURSOR_CONFLICT')):
        failed = tool.execute({**query, **position})
        assert not failed.ok and json.loads(failed.output)['error'] == code
        assert 'cursor 和 offset' in failed.next_action and '原 query 和 category' in failed.next_action
    assert tool.execute(query).ok
    invalid_offset = tool.execute({**query, 'offset': -1})
    assert not invalid_offset.ok and '非负整数' in invalid_offset.output
    assert '去掉 cursor' not in invalid_offset.next_action
