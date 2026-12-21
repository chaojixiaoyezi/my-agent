"""恢复分类注册表与自然语言边界的钉子测试。

钉死三件事：
1. 错误码恢复处置只来自单一策略表，未知码 fail-closed（不可自动修复/恢复）。
2. finding 显式声明的结构化恢复字段优先于推导；非协议枚举的声明被忽略，不做别名兼容。
3. 自然语言错误正文分类（classify_error）只服务展示与自检，协作 raw_* 审计字段只写不读，
   两者都不得进入任务状态、验收、重试或恢复路由。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from agent_py_agent.agent.contracts.recovery import (
    RecoveryAction,
    RecoveryEnvelopeRequest,
    action_status,
    code_policy,
    recovery_category,
    recovery_envelope_from_gate_payload,
)
from agent_py_agent.agent.contracts.state_machine import (
    RunStateFacts,
    can_closeout,
    can_dispatch,
    can_repair,
    recovery_decision,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_ROOT = REPO_ROOT / "agent_py_agent" / "agent"


def test_unknown_code_fails_closed_to_blocked():
    """未知错误码不能被推导成可修复/可恢复，必须落到 blocked + REPORT_BLOCKER。"""
    code = "ZZZ_TOTALLY_UNKNOWN_FAMILY"
    assert code_policy(code).disposition != "repairable"
    assert code_policy(code).disposition != "recovering"
    assert code_policy(code).disposition != "hard_stop"
    assert recovery_category(code) == "contract"
    assert action_status("NEED_REPAIR", code) == "blocked"
    envelope = recovery_envelope_from_gate_payload(
        RecoveryEnvelopeRequest(
            gate="test_gate",
            allowed=False,
            status="NEED_REPAIR",
            findings=[{"code": code, "severity": "P1", "message": ""}],
        )
    )
    assert envelope is not None
    assert envelope.status == "blocked"
    assert not envelope.can_auto_repair
    assert envelope.actions[0]["recommended_action"] == RecoveryAction.REPORT_BLOCKER.value


def test_skill_learning_gates_preserve_specific_recovery_actions():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    for code, action in {
        "SKILL_LEARNING_DISABLED": RecoveryAction.REQUEST_USER_INPUT,
        "SKILL_PROPOSAL_SOURCE_UNREADABLE": RecoveryAction.REPORT_BLOCKER,
        "SKILL_PROPOSAL_SOURCE_MISSING": RecoveryAction.REPORT_BLOCKER,
        "SKILL_CARRIER_INELIGIBLE": RecoveryAction.CHANGE_STRATEGY,
    }.items():
        contract = error_contract(code)
        assert (contract.code, contract.retryable, contract.recommended_action) == (code, False, action.value)


def test_batch3_uncertain_effects_and_read_only_backoff_preserve_concrete_codes():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    groups = {
        (RecoveryAction.MANUAL_REVIEW, False): (
            "SKILL_LEARNING_REQUEST_CORRUPT", "REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN", "REVIEW_DISPATCH_HISTORY_LIMIT",
            "SCRIPT_WINDOWS_PROCESS_TREE_UNOBSERVED"),
        (RecoveryAction.REPORT_BLOCKER, False): ("SKILL_LEARNING_CONFIG_UNAVAILABLE",),
        (RecoveryAction.REQUEST_USER_INPUT, False): ("SKILL_LEARNING_OBSERVE_ONLY",),
        (RecoveryAction.CHANGE_STRATEGY, False): ("REVIEW_PENDING_BINDING_STALE",),
        (RecoveryAction.RETRY_AFTER_BACKOFF, True): ("SKILL_PROPOSAL_INDEX_BUSY", "SKILL_PROPOSAL_INDEX_WARMING"),
    }
    for (action, retryable), codes in groups.items():
        for code in codes:
            contract = error_contract(code)
            assert (contract.code, contract.retryable, contract.recommended_action) == (code, retryable, action.value)


def test_dispatch_delivery_and_tool_diagnostics_never_authorize_replay():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    expected = {
        "CHANNEL_RECIPIENT_REJECTED": RecoveryAction.REPAIR_CHANNEL,
        "LOCAL_MODEL_STORE_BUSY": RecoveryAction.REPORT_BLOCKER,
        "MODEL_PREFLIGHT_TIMEOUT": RecoveryAction.REPORT_BLOCKER,
        "SCHEDULER_HEARTBEAT_START_FAILED": RecoveryAction.REPORT_BLOCKER,
        "SCHEDULER_START_TIMEOUT": RecoveryAction.REPORT_BLOCKER,
        "SCHEDULER_WAKE_RETIRED": RecoveryAction.MANUAL_REVIEW,
        "TOOL_RETIRED_REDIRECT": RecoveryAction.CHOOSE_REGISTERED_TOOL,
    }
    for code, action in expected.items():
        contract = error_contract(code)
        assert (contract.code, contract.recommended_action) == (code, action.value)
        assert contract.recovery_hint and not contract.retryable
        for outcome in ("not_started", "unknown"):
            assert not contract.for_effect_outcome(outcome, read_only=True).retryable


def test_missing_authority_and_uncertain_side_effects_never_auto_retry():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    expected = {
        "ACTIVE_TURN_OUTCOME_UNCERTAIN": RecoveryAction.MANUAL_REVIEW.value,
        "PARENT_CREATION_SNAPSHOT_MISSING": RecoveryAction.REPORT_BLOCKER.value,
        "PARENT_TOOL_SNAPSHOT_UNAVAILABLE": RecoveryAction.REPORT_BLOCKER.value,
        "EXECUTION_TARGET_CHANGED": RecoveryAction.MANUAL_REVIEW.value,
    }
    for code, action in expected.items():
        contract = error_contract(code)
        assert contract.code == code
        assert contract.retryable is False
        assert contract.recommended_action == action


def test_ordinary_input_uncertainty_keeps_exact_codes_without_automatic_replay():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    for code in ("INPUT_IDENTITY_CONFLICT", "INPUT_IDENTITY_UNCONFIRMED", "INPUT_DISPOSITION_UNCONFIRMED"):
        contract = error_contract(code)
        assert contract.code == code and contract.category == "state"
        assert contract.retryable is False
        assert contract.recommended_action == RecoveryAction.MANUAL_REVIEW.value
        assert code_policy(code).disposition not in {"repairable", "recovering"}


def test_exact_code_policy_wins_over_family_prefix():
    """精确码策略优先于家族前缀（同前缀下行为可分化）。"""
    # TARGET_COVERAGE_MISSING 精确码 -> continue；同家族其它码 -> 家族策略
    assert code_policy("TARGET_COVERAGE_MISSING").repair_action == RecoveryAction.CONTINUE.value
    assert code_policy("TARGET_COVERAGE_OTHER").repair_action == ""
    # STATE_CHECKSUM_MISMATCH 是硬停；STATE_TRANSITION_* 可修复；裸 STATE_* 既非修复也非恢复
    assert code_policy("STATE_CHECKSUM_MISMATCH").disposition == "hard_stop"
    assert code_policy("STATE_TRANSITION_INVALID").disposition == "repairable"
    assert code_policy("STATE_SOMETHING_ELSE").disposition != "repairable"


def test_stale_owner_epoch_preserves_fence_without_automatic_retry():
    """旧代次必须保留准确错误码；分类不能授权重放或刷新写入身份。"""
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    contract = error_contract("STALE_OWNER_EPOCH")
    assert contract.code == "STALE_OWNER_EPOCH"
    assert contract.category == "state"
    assert contract.retryable is False
    assert contract.recommended_action == RecoveryAction.MANUAL_REVIEW.value
    assert code_policy(contract.code).disposition not in {"repairable", "recovering"}
    assert "重放" in contract.recovery_hint and "代次" in contract.recovery_hint


def test_incompatible_model_controls_report_before_sending_without_automatic_retry():
    from agent_py_agent.agent.backends.errors import ProviderModelCapabilityError
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message

    error = ProviderModelCapabilityError("forced_tool_choice_not_supported")
    contract = error_contract(error.error_code)
    assert contract.code == error.error_code and contract.category == "model"
    assert contract.retryable is False and contract.recommended_action == RecoveryAction.REPORT_BLOCKER.value
    assert "未发送" in contract.recovery_hint and "未发送" in gateway_client_error_message(contract.code)


def test_history_read_and_task_binding_errors_have_distinct_recovery():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    history = error_contract("BACKGROUND_HISTORY_UNAVAILABLE")
    assert history.code == "BACKGROUND_HISTORY_UNAVAILABLE"
    assert history.retryable is True
    assert history.recommended_action == RecoveryAction.RETRY.value

    binding = error_contract("CONVERSATION_TASK_BINDING_CONFLICT")
    assert binding.code == "CONVERSATION_TASK_BINDING_CONFLICT"
    assert binding.retryable is False
    assert binding.recommended_action == RecoveryAction.MANUAL_REVIEW.value


def test_control_errors_preserve_uncertainty_without_automatic_replay():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    stopped = error_contract("TASK_RESOURCE_STOP_UNCONFIRMED")
    assert stopped.code == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert stopped.category == "state" and stopped.retryable is False
    assert stopped.recommended_action == RecoveryAction.MANUAL_REVIEW.value
    unknown = error_contract("UNKNOWN_CONVERSATION_CONTROL")
    assert unknown.code == "UNKNOWN_CONVERSATION_CONTROL"
    assert unknown.category == "contract" and unknown.retryable is False
    assert unknown.recommended_action == RecoveryAction.CHANGE_STRATEGY.value


def test_plugin_argument_and_availability_errors_never_automatically_retry():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    for code in ("INVALID_COMMAND_ARGUMENTS", "UNKNOWN_PLUGIN", "PLUGIN_COMMAND_UNAVAILABLE"):
        contract = error_contract(code)
        assert contract.code == code and contract.category == "contract"
        assert contract.retryable is False
        assert contract.recommended_action == RecoveryAction.CHANGE_STRATEGY.value


def test_feishu_login_username_errors_require_manual_card_actions():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    expected = (
        ("FEISHU_PASSWORD_CARD_USERNAME_FIELD_STALE", "state", RecoveryAction.CHANGE_STRATEGY, "新密码卡"),
        ("LOGIN_USERNAME_REQUIRED", "validation", RecoveryAction.REQUEST_USER_INPUT, "原飞书密码卡"),
        ("UNEXPECTED_LOGIN_USERNAME", "validation", RecoveryAction.CHANGE_STRATEGY, "/account set"),
    )
    for code, category, action, next_step in expected:
        contract = error_contract(code)
        assert contract.code == code and contract.category == category
        assert contract.recommended_action == action.value and contract.retryable is False
        assert code_policy(code).disposition not in {"repairable", "recovering"}
        assert next_step in contract.recovery_hint and "凭据和锁状态未变" in contract.recovery_hint


def test_declared_recovery_action_overrides_derivation():
    """finding 显式声明的 recommended_action（当前协议枚举值）优先于注册表推导。"""
    envelope = recovery_envelope_from_gate_payload(
        RecoveryEnvelopeRequest(
            gate="test_gate",
            allowed=False,
            status="NEED_REPAIR",
            findings=[{
                "code": "ARTIFACT_MISSING",
                "severity": "P1",
                "message": "",
                "recommended_action": RecoveryAction.RERUN_ACCEPTANCE_AFTER_REPAIR.value,
                "category": "state",
            }],
        )
    )
    assert envelope is not None
    action = envelope.actions[0]
    assert action["recommended_action"] == RecoveryAction.RERUN_ACCEPTANCE_AFTER_REPAIR.value
    assert action["category"] == "state"


def test_declared_action_outside_protocol_enum_is_ignored():
    """声明值不在当前协议枚举内时按未声明处理（不做大小写/别名兼容）。"""
    envelope = recovery_envelope_from_gate_payload(
        RecoveryEnvelopeRequest(
            gate="test_gate",
            allowed=False,
            status="NEED_REPAIR",
            findings=[{
                "code": "ARTIFACT_MISSING",
                "severity": "P1",
                "message": "",
                "recommended_action": "Repair_Artifact_Against_Findings",  # 大小写变体不是协议值
            }],
        )
    )
    assert envelope is not None
    assert (
        envelope.actions[0]["recommended_action"]
        == RecoveryAction.REPAIR_ARTIFACT_AGAINST_FINDINGS.value
    )


def test_state_predicates_fail_closed_on_unknown_status():
    """未知状态值不是'可修复的 BLOCKED'：三个谓词全 False，恢复决策走 MANUAL_REVIEW。"""
    facts = RunStateFacts(status="totally_unknown_status", attempts=0, max_attempts=3)
    assert not can_dispatch(facts)
    assert not can_repair(facts)
    assert not can_closeout(facts)
    decision = recovery_decision(facts)
    assert decision.action == RecoveryAction.MANUAL_REVIEW.value
    assert not decision.allow_new_run


def test_known_status_predicates_unchanged():
    """协议内状态行为不受 fail-closed 收紧影响。"""
    assert can_dispatch(RunStateFacts(status="PENDING"))
    assert can_repair(RunStateFacts(status="BLOCKED", attempts=0, max_attempts=3))
    assert can_closeout(RunStateFacts(status="DONE", verification_status="VERIFIED"))


def _production_files() -> list[Path]:
    return [
        p for p in AGENT_ROOT.rglob("*.py")
        if "__pycache__" not in p.parts
    ]


# LLM: 缺少 WebPush 联系人是配置缺口，不得归为未知码或自动重试外部推送。
# 函数用途: 核验 VAPID subject 缺失时明确请求用户补齐配置。
def test_vapid_subject_required_has_configuration_recovery():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    contract = error_contract("VAPID_SUBJECT_REQUIRED")
    assert contract.code == "VAPID_SUBJECT_REQUIRED"
    assert contract.category == "configuration"
    assert contract.retryable is False
    assert contract.recommended_action == RecoveryAction.REQUEST_USER_INPUT.value
    assert "mailto:" in contract.recovery_hint and "https://" in contract.recovery_hint


# LLM: 原只读 locator 读取器在临时事实根缺页时必须保留 unknown 和准确错误码；分类不授予补页、枚举历史或重放权。
# 函数用途: 验证缺失的运行意图定位页有明确恢复建议，而不是被降级成未知错误。
def test_missing_run_intent_locator_preserves_unknown_without_replay(tmp_path):
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.run_intent_index import read_locator

    facts_dir = tmp_path / "runtime_facts"
    facts_dir.mkdir()
    entries, errors = read_locator(facts_dir, limit=8)
    assert entries == [] and len(errors) == 1
    assert errors[0]["source_status"] == "unknown"
    assert errors[0]["error_code"] == "RUN_INTENT_LOCATOR_MISSING"
    assert not Path(errors[0]["path"]).exists()
    contract = error_contract(errors[0]["error_code"])
    assert contract.code == "RUN_INTENT_LOCATOR_MISSING"
    assert contract.category == "state" and contract.retryable is False
    assert contract.recommended_action == RecoveryAction.CHANGE_STRATEGY.value
    assert code_policy(contract.code).disposition not in {"repairable", "recovering"}


def test_all_used_error_codes_are_registered():
    """所有 error_code="XXX" 字面量必须在 ERROR_CONTRACTS 注册。

    未注册的码经 error_contract() 会 fallback 成 UNKNOWN_ERROR
    (category=unknown / retryable=False / recommended_action=report_blocker)，
    把"模型自己可改正的工具调用格式错误"误导成"放弃并报阻塞"，而不是"修正格式重试"——
    这是 草草完成 / 幻觉归因 的底座诱因之一(deepseek-v4-pro 实测在并行工具调用里暴露:
    TOOL_CALL_MARKER_MALFORMED 此前未注册 → 显示 UNKNOWN_ERROR)。

    这条钉子守住"用了就必须注册"，杜绝再次回归。
    """
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    pattern = re.compile(r"""error_code\s*=\s*["']([A-Z_]+)["']""")
    used: set[str] = set()
    for path in _production_files():
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            used.add(match.group(1))
    # error_contract(code).code == code 当且仅当精确命中注册表(未命中则返回 UNKNOWN_ERROR)
    missing = sorted(
        code for code in used if code != "UNKNOWN_ERROR" and error_contract(code).code != code
    )
    assert not missing, (
        "这些 error_code 在生产代码中使用但未在 ERROR_CONTRACTS 注册，"
        f"会 fallback 成 UNKNOWN_ERROR(误导模型放弃而非修正重试): {missing}"
    )


def test_rollback_and_storage_error_codes_do_not_auto_retry():
    """离线回退与通用存储/预算错误码均已注册，且禁止自动重放。"""
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.contracts.recovery import RECOVERY_ACTIONS

    for code in (
        "ACTIVE_WRITER_PRESENT",
        "INVALID_BUDGET",
        "IO_ERROR",
        "RECOVERY_PENDING",
        "RUNTIME_DB_SCHEMA_MISSING",
        "SQLITE_ERROR",
    ):
        contract = error_contract(code)
        assert contract.code == code
        assert contract.retryable is False
        assert contract.recommended_action in RECOVERY_ACTIONS
        assert contract.recovery_hint


def test_storage_maintenance_diagnostics_never_authorize_replay():
    """迁移、旧终态核验和保护引用的后台复查都不授予调用方重试权。"""
    from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS

    prefixes = ("CORE_STATE_", "LOCAL_STORE_", "MEMORY_RETENTION_PIN_", "OWNER_STATE_", "RETIRE_")
    codes = {code for code in ERROR_CONTRACTS if code.startswith(prefixes)}
    assert {"CORE_STATE_INVALID_ROW", "LOCAL_STORE_ACTIVATION_UNAVAILABLE", "MEMORY_RETENTION_PIN_SCAN_PENDING",
            "OWNER_STATE_EXPORT_PENDING", "RETIRE_SOURCE_KEPT"} <= codes
    for code in codes | {"GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN"}:
        contract = ERROR_CONTRACTS[code]
        assert contract.code == code and contract.category != "unknown" and contract.recovery_hint
        # 文件精简（OWNER_STATE_FR_*）的分页/结构错误可以让调用方换策略或人工核对，但同样不授予重放。
        expected = ({RecoveryAction.CHANGE_STRATEGY.value, RecoveryAction.MANUAL_REVIEW.value}
                    | {RecoveryAction.REPORT_BLOCKER.value} if code.startswith("OWNER_STATE_FR_")
                    else {RecoveryAction.REPORT_BLOCKER.value})
        assert contract.recommended_action in expected, (code, contract.recommended_action)
        assert contract.retryable is False
        assert contract.for_effect_outcome("not_started", read_only=True).retryable is False
        assert code_policy(code).disposition not in {"repairable", "recovering"}


def test_tool_execution_gate_finding_codes_are_registered():
    """强制工具执行管线及其子门产出的 finding code 都必须注册。

    根因实锤(日志运营 2 小时):这些码由 GateFinding("XXX") / deny("gate","XXX") 产出,
    不是 error_code="XXX" 字面量——上面那条钉子(只扫 error_code= 字面量)抓不到它们。但工具
    被门拦时,runtime_gate_block_result 会把 decision.finding_codes[0] 当成 error_code,未注册
    照样 fallback 成 UNKNOWN_ERROR(retryable=False)误导主代理放弃整轮长任务(log_alert_poll
    被 tool_manifest 门拦成 TOOL_MANIFEST_IDEMPOTENCY_POLICY_MISSING→UNKNOWN_ERROR 即此)。
    这条钉子把"门产出的 finding code 必须注册"也守住,补上扫描盲区。

    扫描范围跟随唯一 ActionPolicy 和 Provider adapter 的强制门及其直接子门，包括
    Schema、path/command/owner scope、guardrail、rate limit、effect 和 approval binding。
    不能再用只列 manifest/effect 两个文件的窄名单，否则真实门已正确拒绝，错误原因仍会在
    ToolHandlerOutcome 中静默降级成 UNKNOWN_ERROR。
    """
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    gate_files = [
        AGENT_ROOT / "tooling" / "action_policy.py",
        AGENT_ROOT / "contracts" / "gates" / "path_url_command.py",
        AGENT_ROOT / "contracts" / "gates" / "command_policy.py",
        AGENT_ROOT / "path_access_policy.py",
        AGENT_ROOT / "contracts" / "gates" / "tool_guardrail.py",
        AGENT_ROOT / "contracts" / "gates" / "tool_rate_limit.py",
        AGENT_ROOT / "contracts" / "gates" / "tool_approval_binding.py",
    ]
    used: set[str] = set()
    for path in gate_files:
        used.update(_literal_gate_codes(path))

    adapter_source = (
        AGENT_ROOT / "backends" / "tool_protocol_adapter.py"
    ).read_text(encoding="utf-8")
    used.update(re.findall(r'''["']([A-Z][A-Z0-9_]+)["']''', adapter_source))

    missing = sorted(
        code for code in used if code != "UNKNOWN_ERROR" and error_contract(code).code != code
    )
    assert not missing, (
        "这些工具执行门 finding code 未在 ERROR_CONTRACTS 注册，工具被门拦时会 fallback 成 "
        f"UNKNOWN_ERROR(retryable=False)误导模型放弃: {missing}"
    )


_ERROR_CODE_LITERAL = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")


def _literal_gate_codes(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    codes: set[str] = set()
    for node in ast.walk(tree):
        codes.update(_gate_node_codes(node))
    return codes


def _gate_node_codes(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Call):
        index = _gate_call_code_arg_index(node)
        return _uppercase_code_literals(node.args[index]) if index is not None else set()
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return set()
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    names = [target.id for target in targets if isinstance(target, ast.Name)]
    return (
        _uppercase_code_literals(node.value)
        if any(name == "code" or name.endswith("_ERROR_CODES") for name in names)
        else set()
    )


def _gate_call_code_arg_index(node: ast.Call) -> int | None:
    name = _call_name(node)
    if name in {"GateFinding", "CommandPolicyFinding", "pipeline_config_decision"} and node.args:
        return 0
    if name in {"PathAccessDecision", "deny", "block", "need_approval"} and len(node.args) >= 2:
        return 1
    return None


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _uppercase_code_literals(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    return {
        item.value
        for item in ast.walk(node)
        if isinstance(item, ast.Constant)
        and isinstance(item.value, str)
        and _ERROR_CODE_LITERAL.fullmatch(item.value)
    }


def test_all_tool_effects_are_valid():
    """Literal EffectResolverPolicy defaults must use the canonical vocabulary."""

    valid_effects = {"read_only", "mutating", "dangerous"}
    invalid: dict[str, list[str]] = {}
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) != "EffectResolverPolicy":
                continue
            keywords = {item.arg: item.value for item in node.keywords if item.arg}
            candidate = node.args[0] if node.args else keywords.get("default_effect")
            value = _literal_string(candidate)
            if value and value not in valid_effects:
                invalid.setdefault(value, []).append(f"{path.name}:{node.lineno}")
    assert not invalid, (
        f"这些 effect 值不合法(只允许 {sorted(valid_effects)}): {invalid}"
    )


def test_all_literal_side_effect_runtime_policies_declare_idempotency_scope():
    """Static guard: every literal side-effect policy enters the operation ledger."""

    side_effects = {"mutating", "dangerous"}
    valid_scopes = {"operation", "business"}

    missing: list[str] = []
    invalid: list[str] = []
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) != "ToolRuntimePolicy":
                continue
            keywords = {
                item.arg: item.value
                for item in node.keywords
                if item.arg is not None
            }
            resolver = keywords.get("effect_resolver")
            if not isinstance(resolver, ast.Call) or _call_name(resolver) != "EffectResolverPolicy":
                continue
            resolver_keywords = {
                item.arg: item.value for item in resolver.keywords if item.arg
            }
            effect_node = (
                resolver.args[0]
                if resolver.args
                else resolver_keywords.get("default_effect")
            )
            effect = _literal_string(effect_node)
            if effect not in side_effects:
                continue
            idempotency = keywords.get("idempotency_policy")
            scope = ""
            if isinstance(idempotency, ast.Call) and _call_name(idempotency) == "IdempotencyPolicy":
                idempotency_keywords = {
                    item.arg: item.value for item in idempotency.keywords if item.arg
                }
                scope_node = (
                    idempotency.args[0]
                    if idempotency.args
                    else idempotency_keywords.get("scope")
                )
                scope = _literal_string(scope_node)
            location = f"{path.name}:{node.lineno}"
            if not scope:
                missing.append(location)
            elif scope not in valid_scopes:
                invalid.append(f"{location}={scope}")
    assert not missing, f"副作用 ToolRuntimePolicy 未声明 idempotency scope: {missing}"
    assert not invalid, f"副作用 ToolRuntimePolicy 的 idempotency scope 非法: {invalid}"


def _literal_string(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""
