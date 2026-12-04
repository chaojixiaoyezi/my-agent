"""W8 ACP 静态 DTO：由派工合同逐字段投影，不在运行时读取仓外文件。"""
from ..business_spaces.gap158_w8_acp_bridge import bridge_for
from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema


def _ready(call):
    return bool(getattr(call.services.host.config, "acp_bridge_enabled", False))


def _handle(call):
    return bridge_for(call).invoke(call)


V13_DEFS = {
    "AcpAgentEntry": closed_with_required(
        {
            "agent_id": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
            "display_name": text(120),
            "probe_state": {"type": "string", "enum": ["unknown", "ok", "failed"]},
            "protocol_version": text(32),
            "last_probe_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        },
        ["agent_id", "probe_state"],
    ),
    "AcpContentBlock": closed(
        {"type": {"type": "string", "enum": ["text", "resource_link"]}},
        {"text": text(100000), "uri": text(2048)},
    ),
    "AcpEvent": closed(
        {
            "seq": {"type": "integer", "minimum": 0},
            "kind": {
                "type": "string",
                "enum": [
                    "agent_message",
                    "agent_thought",
                    "tool_call",
                    "tool_call_update",
                    "plan",
                    "permission_requested",
                    "permission_resolved",
                    "question_asked",
                    "question_answered",
                    "config_state",
                    "turn_completed",
                    "turn_failed",
                    "process_exited",
                    "overflow",
                ],
            },
            "at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        },
        {"turn_id": text(128), "data": {"type": "object"}},
    ),
    "AcpSession": closed_with_required(
        {
            "session_id": v13_identifier_schema(),
            "agent_id": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
            "project_root": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "runtime_id": text(128, minimum=1),
            "acp_session_id": text(256),
            "state": {
                "type": "string",
                "enum": ["starting", "ready", "running", "closed", "failed"],
            },
            "turn_id": text(128),
            "created_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "process_alive": {"type": "boolean"},
        },
        [
            "session_id",
            "agent_id",
            "project_root",
            "runtime_id",
            "state",
            "created_at",
            "process_alive",
        ],
    ),
    "ProcessCleanupReceipt": closed_with_required(
        {
            "terminated": {"type": "boolean"},
            "signal": text(16),
            "exit_code": {"type": "integer", "minimum": 0},
            "process_group_released": {"type": "boolean"},
            "duration_ms": {"type": "integer", "minimum": 0},
        },
        ["terminated", "process_group_released", "duration_ms"],
    ),
}

V13_COLLECTIONS = {"acp_sessions": "owner"}

V13_ACTIONS = (
    V13Action('acp_bridge.catalog', 'read',
        closed({}),
        closed({
            "enabled": {"type": "boolean"},
            "agents": {"type": "array", "items": {"$ref": "#/$defs/AcpAgentEntry"}, "maxItems": 32},
        }),
        _handle, ready=None, idempotency_required=False),
    V13Action('acp_bridge.probe', 'execute',
        closed({"agent_id": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"}}),
        closed_with_required(
            {
                "agent_id": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                "ok": {"type": "boolean"},
                "protocol_version": text(32),
                "capabilities": {"type": "object"},
                "error_code": text(64),
                "duration_ms": {"type": "integer", "minimum": 0},
            },
            ["agent_id", "ok", "duration_ms"],
        ),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.create', 'execute',
        closed(
            {
                "agent_id": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                "project_root": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
            },
            {"client_session_key": text(128)},
        ),
        closed({"session": {"$ref": "#/$defs/AcpSession"}, "created": {"type": "boolean"}}),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.resume', 'execute',
        closed({"session_id": v13_identifier_schema()}),
        closed({"session": {"$ref": "#/$defs/AcpSession"}}),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.restart', 'control',
        closed({"session_id": v13_identifier_schema()}),
        closed({
            "session": {"$ref": "#/$defs/AcpSession"},
            "cleanup": {"$ref": "#/$defs/ProcessCleanupReceipt"},
        }),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.prompt', 'execute',
        closed({
            "session_id": v13_identifier_schema(),
            "content": {"type": "array", "items": {"$ref": "#/$defs/AcpContentBlock"}, "maxItems": 64},
        }),
        closed(
            {"turn_id": v13_identifier_schema(), "state": {"type": "string", "enum": ["running"]}}
        ),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.cancel_turn', 'control',
        closed({"session_id": v13_identifier_schema(), "turn_id": v13_identifier_schema()}),
        closed({
            "turn_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["cancelling", "cancelled", "completed"]},
        }),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.events', 'read',
        closed(
            {"session_id": v13_identifier_schema(), "after_seq": {"type": "integer", "minimum": 0}},
            {"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}},
        ),
        closed({
            "events": {"type": "array", "items": {"$ref": "#/$defs/AcpEvent"}, "maxItems": 100},
            "next_seq": {"type": "integer", "minimum": 0},
            "overflow": {"type": "boolean"},
        }),
        _handle, ready=_ready, idempotency_required=False),
    V13Action('acp_bridge.permission.decide', 'control',
        closed(
            {
                "session_id": v13_identifier_schema(),
                "permission_request_id": v13_identifier_schema(),
                "decision": {"type": "string", "enum": ["approved", "denied"]},
            },
            {"option_id": text(128)},
        ),
        closed({
            "permission_request_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["approved", "denied", "expired"]},
        }),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.answer', 'control',
        closed({
            "session_id": v13_identifier_schema(),
            "question_id": v13_identifier_schema(),
            "answer": text(8000, minimum=1),
        }),
        closed({
            "question_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["answered", "expired"]},
        }),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.config.set', 'control',
        closed({
            "session_id": v13_identifier_schema(),
            "key": text(64, minimum=1),
            "value": {"x-any-json": True, "x-max-bytes-constant": "see contract notes"},
        }),
        closed({
            "key": text(64, minimum=1),
            "state": {"type": "string", "enum": ["pending_next_turn", "command_ack", "observed"]},
        }),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.close', 'control',
        closed({"session_id": v13_identifier_schema()}),
        closed(
            {"closed": {"type": "boolean"}, "cleanup": {"$ref": "#/$defs/ProcessCleanupReceipt"}}
        ),
        _handle, ready=_ready, idempotency_required=True),
    V13Action('acp_bridge.list', 'read',
        closed(
            {},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/AcpSession"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        _handle, ready=_ready, idempotency_required=False),
)
