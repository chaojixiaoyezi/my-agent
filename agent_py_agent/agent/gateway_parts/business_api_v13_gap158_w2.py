"""W2 命令审批与目标范围的静态契约；仅由 W0 显式合入，不在运行时读取任务文件。"""
from ..business_spaces.gap158_w2_policy_store import dispatch
from ..plugin_host.schemas import closed, integer, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema

# Coverage/Cursor 沿用 V13 共享定义，不能把 x-reuse 当作真实 schema。
V13_DEFS = {
    "JudgeConfig": closed_with_required(
        {
            "enabled": {"type": "boolean"},
            "model_profile_id": text(128),
            "max_calls_per_hour": integer(10000),
            "timeout_seconds": integer(120, minimum=1),
        },
        ["enabled", "max_calls_per_hour", "timeout_seconds"],
    ),
    "PendingApproval": closed_with_required(
        {
            "approval_id": v13_identifier_schema(),
            "task_id": text(128),
            "run_id": text(128),
            "tool": text(128, minimum=1),
            "summary": text(500),
            "rule_id": text(128),
            "created_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "expires_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "judge_state": {"type": "string", "enum": ["none", "queued", "decided", "failed"]},
        },
        ["approval_id", "tool", "summary", "created_at", "expires_at", "judge_state"],
    ),
    "PolicyDecisionRecord": closed_with_required(
        {
            "record_id": v13_identifier_schema(),
            "at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "task_id": text(128),
            "run_id": text(128),
            "execution_id": text(128),
            "tool": text(128, minimum=1),
            "decision": {"type": "string", "enum": ["allow", "ask", "deny", "judge_pending"]},
            "rule_id": text(128),
            "rule_source": {"type": "string", "enum": ["task", "global", "tool_config", "default"]},
            "scope_rule_id": text(128),
            "approval_id": text(128),
        },
        ["record_id", "at", "tool", "decision", "rule_source"],
    ),
    "PolicyRule": closed_with_required(
        {
            "rule_id": v13_identifier_schema(),
            "name": text(120, minimum=1),
            "tool": text(128, minimum=1),
            "command_argv0": text(128),
            "command_prefix": {"type": "array", "items": text(256, minimum=1), "maxItems": 16},
            "path_prefix": text(1024),
            "decision": {"type": "string", "enum": ["allow", "ask", "deny", "judge"]},
            "priority": integer(1000),
            "enabled": {"type": "boolean"},
            "reason": text(500),
            "created_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "updated_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        },
        ["rule_id", "name", "tool", "decision", "priority", "enabled", "created_at", "updated_at"],
    ),
    "PolicyTaskSummary": closed({
        "task_id": text(128, minimum=1),
        "allow": {"type": "integer", "minimum": 0},
        "ask": {"type": "integer", "minimum": 0},
        "deny": {"type": "integer", "minimum": 0},
        "last_decision_at": {
            "type": "number",
            "minimum": 0,
            "description": "unix epoch seconds",
        },
    }),
    "ScopeRule": closed_with_required(
        {
            "rule_id": v13_identifier_schema(),
            "task_id": text(128),
            "kind": {
                "type": "string",
                "enum": ["path_allow", "path_deny", "domain_allow", "domain_deny"],
            },
            "pattern": text(1024, minimum=1),
            "priority": integer(1000),
            "enabled": {"type": "boolean"},
            "note": text(500),
        },
        ["rule_id", "kind", "pattern", "priority", "enabled"],
    ),
    "TaskConstraint": closed({
        "constraint_id": v13_identifier_schema(),
        "task_id": v13_identifier_schema(),
        "kind": {"type": "string", "enum": ["tool_allowlist", "tool_denylist"]},
        "tools": {"type": "array", "items": text(128, minimum=1), "maxItems": 64},
    }),
    "TaskScope": closed({
        "task_id": v13_identifier_schema(),
        "workspace_subpaths": {
            "type": "array",
            "items": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "maxItems": 32,
        },
        "network": {"type": "string", "enum": ["inherit", "none", "allowlist"]},
    }),
    "TimeWindow": closed({
        "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        "until": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
    }),
    "ToolFilterConfig": closed({
        "tool": text(128, minimum=1),
        "default_decision": {"type": "string", "enum": ["inherit", "allow", "ask", "deny"]},
        "judge_enabled": {"type": "boolean"},
    }),
}

V13_COLLECTIONS = {'policy_command_rules': 'owner',
 'policy_pending_index': 'owner',
 'policy_tool_config': 'owner',
 'policy_judge_config': 'owner',
 'scope_rules': 'owner',
 'scope_task_rules': 'owner',
 'scope_task_scopes': 'owner',
 'scope_task_constraints': 'owner'}

V13_ACTIONS = (
    V13Action('intercept.rules.list', 'read',
        closed(
            {},
            {
                "enabled": {"type": "boolean"},
                "tool": text(128),
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "revision": {"type": "integer", "minimum": 0},
                "items": {"type": "array", "items": {"$ref": "#/$defs/PolicyRule"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.rules.create', 'config',
        closed_with_required(
            {
                "name": text(120, minimum=1),
                "tool": text(128, minimum=1),
                "command_argv0": text(128),
                "command_prefix": {"type": "array", "items": text(256, minimum=1), "maxItems": 16},
                "path_prefix": text(1024),
                "decision": {"type": "string", "enum": ["allow", "ask", "deny", "judge"]},
                "priority": integer(1000),
                "enabled": {"type": "boolean"},
                "reason": text(500),
            },
            ["name", "tool", "decision"],
        ),
        closed(
            {"rule": {"$ref": "#/$defs/PolicyRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('intercept.rules.update', 'config',
        closed(
            {"rule_id": v13_identifier_schema()},
            {
                "name": text(120, minimum=1),
                "tool": text(128, minimum=1),
                "command_argv0": text(128),
                "command_prefix": {"type": "array", "items": text(256, minimum=1), "maxItems": 16},
                "path_prefix": text(1024),
                "decision": {"type": "string", "enum": ["allow", "ask", "deny", "judge"]},
                "priority": integer(1000),
                "reason": text(500),
            },
        ),
        closed(
            {"rule": {"$ref": "#/$defs/PolicyRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('intercept.rules.delete', 'config',
        closed({"rule_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "revision": {"type": "integer", "minimum": 0}}),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('intercept.rules.toggle', 'config',
        closed({"rule_id": v13_identifier_schema(), "enabled": {"type": "boolean"}}),
        closed(
            {"rule": {"$ref": "#/$defs/PolicyRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('intercept.pending.list', 'read',
        closed(
            {},
            {
                "task_id": text(128),
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/PendingApproval"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.pending.decide', 'control',
        closed(
            {
                "approval_id": v13_identifier_schema(),
                "decision": {"type": "string", "enum": ["approved", "denied"]},
            },
            {"reason": text(500)},
        ),
        closed({
            "approval_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["approved", "denied", "expired"]},
            "decided_by": {"type": "string", "enum": ["owner", "judge", "timeout"]},
        }),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('intercept.history.list', 'read',
        closed(
            {},
            {
                "decision": {"type": "string", "enum": ["allow", "ask", "deny", "judge_pending"]},
                "tool": text(128),
                "task_id": text(128),
                "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "items": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/PolicyDecisionRecord"},
                    "maxItems": 100,
                }
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.history.execution', 'read',
        closed({"execution_id": v13_identifier_schema()}),
        closed(
            {"decision": {"$ref": "#/$defs/PolicyDecisionRecord"}}, {"tool_call": {"type": "object"}}
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.task.list', 'read',
        closed(
            {},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/PolicyTaskSummary"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.tool_config.get', 'read',
        closed({"tool": text(128, minimum=1)}),
        closed(
            {"config": {"$ref": "#/$defs/ToolFilterConfig"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.tool_config.set', 'config',
        closed({
            "tool": text(128, minimum=1),
            "default_decision": {"type": "string", "enum": ["inherit", "allow", "ask", "deny"]},
            "judge_enabled": {"type": "boolean"},
        }),
        closed(
            {"config": {"$ref": "#/$defs/ToolFilterConfig"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('intercept.judge.get', 'read',
        closed({}),
        closed(
            {"config": {"$ref": "#/$defs/JudgeConfig"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('intercept.judge.set', 'config',
        closed_with_required(
            {
                "enabled": {"type": "boolean"},
                "model_profile_id": text(128),
                "max_calls_per_hour": integer(10000),
                "timeout_seconds": integer(120, minimum=1),
            },
            ["enabled", "max_calls_per_hour", "timeout_seconds"],
        ),
        closed(
            {"config": {"$ref": "#/$defs/JudgeConfig"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('intercept.judge.usage', 'read',
        closed(
            {},
            {
                "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
                "until": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            },
        ),
        closed({
            "window": {"$ref": "#/$defs/TimeWindow"},
            "calls": {"type": "integer", "minimum": 0},
            "approved": {"type": "integer", "minimum": 0},
            "denied": {"type": "integer", "minimum": 0},
            "escalated_to_owner": {"type": "integer", "minimum": 0},
            "failed": {"type": "integer", "minimum": 0},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
        }),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('scope_policy.rules.list', 'read',
        closed(
            {},
            {
                "kind": {
                    "type": "string",
                    "enum": ["path_allow", "path_deny", "domain_allow", "domain_deny"],
                },
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "revision": {"type": "integer", "minimum": 0},
                "items": {"type": "array", "items": {"$ref": "#/$defs/ScopeRule"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('scope_policy.rules.create', 'config',
        closed(
            {
                "kind": {
                    "type": "string",
                    "enum": ["path_allow", "path_deny", "domain_allow", "domain_deny"],
                },
                "pattern": text(1024, minimum=1),
            },
            {"priority": integer(1000), "enabled": {"type": "boolean"}, "note": text(500)},
        ),
        closed(
            {"rule": {"$ref": "#/$defs/ScopeRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('scope_policy.rules.update', 'config',
        closed(
            {"rule_id": v13_identifier_schema()},
            {"pattern": text(1024, minimum=1), "priority": integer(1000), "note": text(500)},
        ),
        closed(
            {"rule": {"$ref": "#/$defs/ScopeRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.rules.delete', 'config',
        closed({"rule_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "revision": {"type": "integer", "minimum": 0}}),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.rules.toggle', 'config',
        closed({"rule_id": v13_identifier_schema(), "enabled": {"type": "boolean"}}),
        closed(
            {"rule": {"$ref": "#/$defs/ScopeRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.task_rules.list', 'read',
        closed(
            {"task_id": v13_identifier_schema()},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "revision": {"type": "integer", "minimum": 0},
                "items": {"type": "array", "items": {"$ref": "#/$defs/ScopeRule"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('scope_policy.task_rules.create', 'config',
        closed(
            {
                "task_id": v13_identifier_schema(),
                "kind": {
                    "type": "string",
                    "enum": ["path_allow", "path_deny", "domain_allow", "domain_deny"],
                },
                "pattern": text(1024, minimum=1),
            },
            {"priority": integer(1000), "enabled": {"type": "boolean"}, "note": text(500)},
        ),
        closed(
            {"rule": {"$ref": "#/$defs/ScopeRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('scope_policy.task_rules.update', 'config',
        closed(
            {"task_id": v13_identifier_schema(), "rule_id": v13_identifier_schema()},
            {"pattern": text(1024, minimum=1), "priority": integer(1000), "note": text(500)},
        ),
        closed(
            {"rule": {"$ref": "#/$defs/ScopeRule"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.task_rules.delete', 'config',
        closed({"task_id": v13_identifier_schema(), "rule_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "revision": {"type": "integer", "minimum": 0}}),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.task_scope.get', 'read',
        closed({"task_id": v13_identifier_schema()}),
        closed_with_required(
            {"scope": {"$ref": "#/$defs/TaskScope"}, "revision": {"type": "integer", "minimum": 0}},
            ["revision"],
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('scope_policy.task_scope.set', 'config',
        closed({
            "task_id": v13_identifier_schema(),
            "workspace_subpaths": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
                "maxItems": 32,
            },
            "network": {"type": "string", "enum": ["inherit", "none", "allowlist"]},
        }),
        closed(
            {"scope": {"$ref": "#/$defs/TaskScope"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.task_scope.delete', 'config',
        closed({"task_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "revision": {"type": "integer", "minimum": 0}}),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.task_constraints.list', 'read',
        closed(
            {"task_id": v13_identifier_schema()},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "revision": {"type": "integer", "minimum": 0},
                "items": {"type": "array", "items": {"$ref": "#/$defs/TaskConstraint"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        dispatch, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('scope_policy.task_constraints.create', 'config',
        closed({
            "task_id": v13_identifier_schema(),
            "kind": {"type": "string", "enum": ["tool_allowlist", "tool_denylist"]},
            "tools": {"type": "array", "items": text(128, minimum=1), "maxItems": 64},
        }),
        closed({
            "constraint": {"$ref": "#/$defs/TaskConstraint"},
            "revision": {"type": "integer", "minimum": 0},
        }),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('scope_policy.task_constraints.update', 'config',
        closed({
            "task_id": v13_identifier_schema(),
            "constraint_id": v13_identifier_schema(),
            "tools": {"type": "array", "items": text(128, minimum=1), "maxItems": 64},
        }),
        closed({
            "constraint": {"$ref": "#/$defs/TaskConstraint"},
            "revision": {"type": "integer", "minimum": 0},
        }),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('scope_policy.task_constraints.delete', 'config',
        closed({"task_id": v13_identifier_schema(), "constraint_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "revision": {"type": "integer", "minimum": 0}}),
        dispatch, admin=False, idempotency_required=True,
        expected_revision_required=True),
)
