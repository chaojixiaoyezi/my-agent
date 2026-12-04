"""W9 的静态 DTO 与动作切片；身份、开关和持久化仍沿原 V13 边界。"""
from __future__ import annotations

from ..business_spaces import gap158_w9_collab_presence as presence
from ..business_spaces import gap158_w9_web_terminal as terminal
from ..plugin_host.schemas import closed, integer, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema

V13_COLLECTIONS = {"collab_doc_state": "owner"}
V13_DEFS = {
    "WebTerminalSession": closed_with_required(
        {
            "session_id": v13_identifier_schema(),
            "grant_id": v13_identifier_schema(),
            "workspace_root": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "cols": {"type": "integer", "minimum": 0},
            "rows": {"type": "integer", "minimum": 0},
            "exited": {"type": "boolean"},
            "exit_code": {"type": "integer", "minimum": 0},
            "created_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        },
        ["session_id", "grant_id", "workspace_root", "cols", "rows", "exited", "created_at"],
    ),
    "PresenceMember": closed({
        "member_id": v13_identifier_schema(),
        "role": {"type": "string", "enum": ["driver", "navigator", "observer"]},
        "joined_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        "last_seen_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        "expires_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
    }),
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

V13_ACTIONS = (
    V13Action(
        name='web_terminal.grant', effect='control',
        params_schema=closed({
            "workspace_root": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "capabilities": {
                "type": "array",
                "items": {"type": "string", "enum": ["read", "write", "resize"]},
                "maxItems": 3,
            },
        }),
        result_schema=closed({
            "grant_id": v13_identifier_schema(),
            "ticket": text(2048, minimum=1),
            "expires_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "capabilities": {"type": "array", "items": text(16, minimum=1), "maxItems": 3},
        }),
        handler=terminal.grant, ready=terminal.terminal_ready,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.open', effect='execute',
        params_schema=closed({
            "ticket": text(2048, minimum=1),
            "cols": integer(500, minimum=10),
            "rows": integer(300, minimum=5),
        }),
        result_schema=closed({
            "session_id": v13_identifier_schema(),
            "cols": {"type": "integer", "minimum": 0},
            "rows": {"type": "integer", "minimum": 0},
        }),
        handler=terminal.open_session, ready=terminal.terminal_ready,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.write', effect='control',
        params_schema=closed({
            "session_id": v13_identifier_schema(),
            "ticket": text(2048, minimum=1),
            "data_b64": text(87384, minimum=1),
        }),
        result_schema=closed({"accepted_bytes": {"type": "integer", "minimum": 0}}),
        handler=terminal.write, ready=terminal.terminal_ready,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.read', effect='read',
        params_schema=closed(
            {
                "session_id": v13_identifier_schema(),
                "ticket": text(2048, minimum=1),
                "cursor": {"type": "integer", "minimum": 0},
            },
            {"max_bytes": integer(65536, minimum=1)},
        ),
        result_schema=closed(
            {
                "data_b64": text(87384),
                "next_cursor": {"type": "integer", "minimum": 0},
                "overflow": {"type": "boolean"},
                "exited": {"type": "boolean"},
            },
            {"exit_code": {"type": "integer", "minimum": 0}},
        ),
        handler=terminal.read, ready=terminal.terminal_ready,
        admin=False, idempotency_required=False,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.resize', effect='control',
        params_schema=closed({
            "session_id": v13_identifier_schema(),
            "ticket": text(2048, minimum=1),
            "cols": integer(500, minimum=10),
            "rows": integer(300, minimum=5),
        }),
        result_schema=closed(
            {"cols": {"type": "integer", "minimum": 0}, "rows": {"type": "integer", "minimum": 0}}
        ),
        handler=terminal.resize, ready=terminal.terminal_ready,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.close', effect='control',
        params_schema=closed({"session_id": v13_identifier_schema()}),
        result_schema=closed_with_required(
            {
                "closed": {"type": "boolean"},
                "exit_code": {"type": "integer", "minimum": 0},
                "receipt": {"$ref": "#/$defs/ProcessCleanupReceipt"},
            },
            ["closed", "receipt"],
        ),
        handler=terminal.close, ready=terminal.terminal_ready,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.revoke', effect='control',
        params_schema=closed({"grant_id": v13_identifier_schema()}),
        result_schema=closed({
            "revoked": {"type": "boolean"},
            "closed_sessions": {"type": "array", "items": v13_identifier_schema(), "maxItems": 16},
        }),
        handler=terminal.revoke, ready=terminal.terminal_ready,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='web_terminal.list', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/WebTerminalSession"}, "maxItems": 16}}
        ),
        handler=terminal.list_sessions, ready=None,
        admin=False, idempotency_required=False,
        expected_revision_required=False,
    ),
    V13Action(
        name='collab_presence.join', effect='control',
        params_schema=closed(
            {
                "doc_id": v13_identifier_schema(),
                "member_id": v13_identifier_schema(),
                "role": {"type": "string", "enum": ["driver", "navigator", "observer"]},
            },
            {"takeover": {"type": "boolean"}, "expected_driver_member_id": text(128)},
        ),
        result_schema=closed({"member": {"$ref": "#/$defs/PresenceMember"}}, {"driver_member_id": text(128)}),
        handler=presence.join, ready=None,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='collab_presence.heartbeat', effect='control',
        params_schema=closed({"doc_id": v13_identifier_schema(), "member_id": v13_identifier_schema()}),
        result_schema=closed({"member": {"$ref": "#/$defs/PresenceMember"}}),
        handler=presence.heartbeat, ready=None,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='collab_presence.leave', effect='control',
        params_schema=closed({"doc_id": v13_identifier_schema(), "member_id": v13_identifier_schema()}),
        result_schema=closed({"left": {"type": "boolean"}}),
        handler=presence.leave, ready=None,
        admin=False, idempotency_required=True,
        expected_revision_required=False,
    ),
    V13Action(
        name='collab_presence.list', effect='read',
        params_schema=closed({"doc_id": v13_identifier_schema()}),
        result_schema=closed(
            {"members": {"type": "array", "items": {"$ref": "#/$defs/PresenceMember"}, "maxItems": 50}},
            {"driver_member_id": text(128)},
        ),
        handler=presence.list_members, ready=None,
        admin=False, idempotency_required=False,
        expected_revision_required=False,
    ),
    V13Action(
        name='collab_presence.doc_state.get', effect='read',
        params_schema=closed({"doc_id": v13_identifier_schema()}),
        result_schema=closed_with_required(
            {
                "doc_id": v13_identifier_schema(),
                "state": {"x-any-json": True, "x-max-bytes-constant": "see contract notes"},
                "revision": {"type": "integer", "minimum": 0},
                "updated_by": text(128),
                "updated_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            },
            ["doc_id", "revision"],
        ),
        handler=presence.doc_state_get, ready=None,
        admin=False, idempotency_required=False,
        expected_revision_required=False,
    ),
    V13Action(
        name='collab_presence.doc_state.propose', effect='config',
        params_schema=closed({
            "doc_id": v13_identifier_schema(),
            "member_id": v13_identifier_schema(),
            "state": {"x-any-json": True, "x-max-bytes-constant": "see contract notes"},
        }),
        result_schema=closed(
            {"doc_id": v13_identifier_schema(), "revision": {"type": "integer", "minimum": 0}}
        ),
        handler=presence.doc_state_propose, ready=None,
        admin=False, idempotency_required=True,
        expected_revision_required=True,
    ),
)
