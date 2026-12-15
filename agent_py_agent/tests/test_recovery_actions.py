from __future__ import annotations

import ast
from pathlib import Path

import pytest


def test_recovery_action_registry_accepts_enum_and_known_values() -> None:
    from agent_py_agent.agent.contracts.recovery import (
        RecoveryAction,
        known_recovery_action_values,
        recovery_action_value,
    )

    assert RecoveryAction.CLOSEOUT.value in known_recovery_action_values()
    assert recovery_action_value(RecoveryAction.REPAIR) == "repair"
    assert recovery_action_value("repair_structured_checkpoint_json") == "repair_structured_checkpoint_json"


def test_recovery_action_registry_uses_single_action_names() -> None:
    from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS
    from agent_py_agent.agent.contracts.recovery import RECOVERY_ACTIONS

    assert all("_or_" not in action for action in RECOVERY_ACTIONS)
    assert "request_approval_or_stop" not in RECOVERY_ACTIONS
    assert "change_strategy_or_stop" not in RECOVERY_ACTIONS
    assert "repair_or_request_capability" not in RECOVERY_ACTIONS

    taxonomy_actions = {contract.recommended_action for contract in ERROR_CONTRACTS.values()}
    assert taxonomy_actions.issubset(set(RECOVERY_ACTIONS))
    assert all("_or_" not in action for action in taxonomy_actions)


def test_recovery_action_registry_rejects_unknown_strings() -> None:
    from agent_py_agent.agent.contracts.recovery import recovery_action_value

    with pytest.raises(ValueError, match="unknown recovery action"):
        recovery_action_value("invented_action")


def test_literal_recommended_actions_use_unified_vocabulary() -> None:
    from agent_py_agent.agent.contracts.recovery import RECOVERY_ACTIONS

    allowed = set(RECOVERY_ACTIONS)
    assert _unknown_literal_recommended_actions(allowed) == []


@pytest.mark.parametrize("code,category,retryable,action", [
    ("FILE_SNAPSHOT_STALE", "state", True, "change_strategy"),
    ("SCHEDULER_HISTORY_READ_FAILED", "state", False, "report_blocker"),
    ("PARENT_TOOL_ACTION_EVIDENCE_MISSING", "capability", False, "report_blocker"),
])
def test_e905_read_and_authority_failures_have_safe_recovery_contracts(code, category, retryable, action):
    from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS

    contract = ERROR_CONTRACTS.get(code)
    assert contract is not None
    assert (contract.code, contract.category, contract.retryable, contract.recommended_action) == (
        code, category, retryable, action,
    )
    assert contract.recovery_hint


def _unknown_literal_recommended_actions(allowed: set[str]) -> list[tuple[str, int, str]]:
    roots = (
        Path("agent_py_agent/agent/contracts"),
        Path("agent_py_agent/agent/agent_core"),
        Path("agent_py_agent/agent/tooling"),
    )
    unknown: list[tuple[str, int, str]] = []
    for root in roots:
        for path in root.rglob("*.py"):
            unknown.extend(_unknown_literal_recommended_actions_in_file(path, allowed))
    return unknown


def _unknown_literal_recommended_actions_in_file(path: Path, allowed: set[str]) -> list[tuple[str, int, str]]:
    unknown: list[tuple[str, int, str]] = []
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        value = _literal_recommended_action(node)
        if value and value not in allowed:
            unknown.append((str(path), node.lineno, value))
    return unknown


def _literal_recommended_action(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        if isinstance(node, ast.Dict):
            return _literal_dict_recommended_action(node)
        return ""
    for keyword in node.keywords:
        if keyword.arg != "recommended_action":
            continue
        return _constant_string(keyword.value)
    return ""


def _literal_dict_recommended_action(node: ast.Dict) -> str:
    for key, value in zip(node.keys, node.values, strict=False):
        if not isinstance(key, ast.Constant) or key.value != "recommended_action":
            continue
        return _constant_string(value)
    return ""


def _constant_string(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


@pytest.mark.parametrize('code,action', [
    ('GATEWAY_HISTORY_INDEX_PENDING', 'wait_for_local_progress'),
    ('WORKFLOW_CONCURRENCY_UNSUPPORTED', 'change_strategy'),
    ('WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING', 'change_strategy'),
    ('WORKFLOW_RUN_QUEUE_FULL', 'change_strategy'),
    ('WORKFLOW_CONCURRENCY_IDENTITY_UNAVAILABLE', 'report_blocker'),
    ('SCRIPT_CLEANUP_ERROR', 'manual_review'),
    ('SCHEDULER_START_TIMEOUT', 'report_blocker'),
    ('SCHEDULER_WAKE_RETIRED', 'manual_review'),
])
def test_exact_recovery_state_never_grants_automatic_effect_replay(code, action):
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.contracts.recovery import recovery_action_value

    contract = error_contract(code)
    assert contract.code == code and contract.recommended_action == action
    assert contract.retryable is False and contract.recovery_hint
    assert recovery_action_value(contract.recommended_action) == action
    assert not hasattr(contract, 'effect_outcome')  # 分类本身不能补造执行事实。


def test_retired_workflow_execution_codes_remain_unregistered():
    from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS

    retired = {
        "WORKFLOW_ARTIFACT_RUN_LOCATOR_INCOMPLETE", "WORKFLOW_COMPLETION_CLOCK_FAILED",
        "WORKFLOW_ISOLATION_UNAVAILABLE", "WORKFLOW_OUTPUT_CONTRACT_VIOLATION",
        "WORKFLOW_REPLAN_READY", "WORKFLOW_REPLAN_FAILED",
        "WORKFLOW_REWORK_LIMIT_REACHED", "WORKFLOW_REWORK_NO_PROGRESS",
    }
    assert retired.isdisjoint(ERROR_CONTRACTS)


def test_history_scope_denial_remains_precise_without_retry_or_authority_ticket():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    result = ToolHandlerOutcome('session_search', False, '范围内不能核验记录',
        error_code='HISTORY_SCOPE_NOT_VISIBLE', effect_outcome='not_started')
    contract = error_contract(result.error_code)
    assert result.error_code == 'HISTORY_SCOPE_NOT_VISIBLE'
    assert result.effect_outcome == 'not_started' and result.retryable is False
    assert contract.category == 'permission' and contract.retryable is False
    assert contract.recommended_action == 'change_strategy'
    assert '当前范围检索返回的引用' in contract.recovery_hint
    assert '不能换ID、声明ticket、扩大scope或冒充owner绕过' in contract.recovery_hint
    assert '不能据此判断记录是否存在' in contract.recovery_hint


@pytest.mark.parametrize('code,category,action', [
    ('CASE_OWNER_MISMATCH', 'permission', 'change_strategy'),
    ('CASE_SCOPE_MISMATCH', 'contract', 'repair_tool_arguments'),
])
def test_handoff_identity_denials_keep_distinct_recovery_contracts(code, category, action):
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    result = ToolHandlerOutcome('manage_handoff_board', False, '未创建协作单',
        error_code=code, effect_outcome='not_started')
    contract = error_contract(result.error_code)
    assert result.error_code == code and result.retryable is False
    assert result.effect_outcome == 'not_started'
    assert contract.category == category and contract.recommended_action == action
    if code == 'CASE_OWNER_MISMATCH':
        assert '不能改owner参数、借ticket或替换来源绕过' in contract.recovery_hint
    else:
        assert '省略这两个可选字段并沿原运行绑定' in contract.recovery_hint


@pytest.mark.parametrize('code,category,retryable,action', [
    ('CURSOR_EXPIRED', 'state', False, 'change_strategy'),
    ('ARTIFACT_CHANGED', 'state', False, 'change_strategy'),
    ('BINARY_CONTENT', 'contract', False, 'change_strategy'),
    ('VERSION_SCOPE_MISMATCH', 'permission', False, 'repair_tool_arguments'),
    ('ASSET_SCOPE_MISMATCH', 'permission', False, 'change_strategy'),
    ('HISTORY_STORAGE_BUSY', 'storage', True, 'retry'),
    ('HISTORY_SOURCE_CORRUPT', 'storage', False, 'change_strategy'),
    ('HISTORY_QUERY_UNAVAILABLE', 'resource', False, 'change_strategy'),
])
def test_public_reader_failures_keep_specific_recovery_and_not_started(code, category, retryable, action):
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    result = ToolHandlerOutcome('read-only-host-tool', False, '有界纯读失败',
        error_code=code, effect_outcome='not_started', failure_stage='execution', phase='history_query')
    assert result.error_code == result.reported_error_code == code
    assert result.error_category == category and result.retryable is retryable
    assert result.recommended_action == action and result.effect_outcome == 'not_started'
    rendered = result.render_for_prompt()
    assert code in rendered and 'effect_outcome=not_started' in rendered
    assert result.recovery_hint in rendered
    if code == 'VERSION_SCOPE_MISMATCH':
        assert '不能修改冻结版本、扩大pins或用新版本替代旧版本' in rendered
    if code == 'HISTORY_STORAGE_BUSY':
        assert '有限重试同一只读查询' in rendered and '不要重放写操作' in rendered
