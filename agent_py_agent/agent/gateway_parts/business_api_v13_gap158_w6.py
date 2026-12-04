"""通知与运维的静态 V13 契约；仅复用认证上下文和既有领域入口。"""
from __future__ import annotations

from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema


def _notify(call):
    """延迟导入领域实现，注册器只承担契约组合，不执行投递。"""
    from ..business_spaces.gap158_w6_notify import handle_notify
    return handle_notify(call)


def _ops(call):
    """运维管理身份在统一分派器和领域入口双重核验。"""
    from ..business_spaces.gap158_w6_ops import handle_ops
    return handle_ops(call)


def _delivery_ready(call):
    return bool(getattr(call.services.host.config, 'notify_delivery_enabled', False))


def _update_ready(call):
    return bool(getattr(call.services.host.config, 'ops_remote_update_enabled', False))


V13_DEFS = {
    "NotifyChannel": closed_with_required(
        {
            "channel_id": v13_identifier_schema(),
            "kind": {"type": "string", "enum": ["webhook"]},
            "name": text(120, minimum=1),
            "url_redacted": text(2048, minimum=1),
            "events": {"type": "array", "items": text(64, minimum=1), "maxItems": 32},
            "enabled": {"type": "boolean"},
            "secret_env": text(128),
            "created_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        },
        ["channel_id", "kind", "name", "url_redacted", "events", "enabled", "created_at"],
    ),
    "NotifyDelivery": closed_with_required(
        {
            "outbox_id": v13_identifier_schema(),
            "channel_id": text(128),
            "event": text(64),
            "status": text(32),
            "attempts": {"type": "integer", "minimum": 0},
            "next_retry_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "created_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "settled_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "error_code": text(64),
        },
        ["outbox_id", "status", "attempts", "created_at"],
    ),
    "OpsLogLine": closed({
        "seq": {"type": "integer", "minimum": 0},
        "at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        "stream": {"type": "string", "enum": ["stdout", "stderr", "status"]},
        "text": text(2000),
    }),
    "GcLaneReceipt": closed(
        {
            "lane": text(64, minimum=1),
            "state": {"type": "string", "enum": ["done", "partial", "skipped", "failed"]},
            "scanned": {"type": "integer", "minimum": 0},
            "removed": {"type": "integer", "minimum": 0},
            "bytes_freed": {"type": "integer", "minimum": 0},
        },
        {"error_code": text(64)},
    ),
}

V13_COLLECTIONS = {'notify_channels': 'owner', 'ops_update_jobs': 'main'}

V13_ACTIONS = (
    V13Action('notify.meta', 'read',
        closed({}),
        closed({
            "enabled": {"type": "boolean"},
            "channel_kinds": {"type": "array", "items": text(32, minimum=1), "maxItems": 8},
            "max_channels": {"type": "integer", "minimum": 0},
            "outbound_allowlist_configured": {"type": "boolean"},
            "delivery_timeout_seconds": {"type": "number", "minimum": 0},
        }),
        _notify, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('notify.channels.list', 'read',
        closed(
            {},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "revision": {"type": "integer", "minimum": 0},
                "items": {"type": "array", "items": {"$ref": "#/$defs/NotifyChannel"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        _notify, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('notify.channels.create', 'config',
        closed(
            {
                "kind": {"type": "string", "enum": ["webhook"]},
                "name": text(120, minimum=1),
                "url": text(2048, minimum=1),
                "events": {
                    "type": "array",
                    "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                    "maxItems": 32,
                },
            },
            {"enabled": {"type": "boolean"}, "secret_env": text(128)},
        ),
        closed(
            {"channel": {"$ref": "#/$defs/NotifyChannel"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        _notify, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('notify.channels.update', 'config',
        closed(
            {"channel_id": v13_identifier_schema()},
            {
                "name": text(120, minimum=1),
                "url": text(2048, minimum=1),
                "events": {
                    "type": "array",
                    "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                    "maxItems": 32,
                },
                "enabled": {"type": "boolean"},
                "secret_env": text(128),
            },
        ),
        closed(
            {"channel": {"$ref": "#/$defs/NotifyChannel"}, "revision": {"type": "integer", "minimum": 0}}
        ),
        _notify, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('notify.channels.delete', 'config',
        closed({"channel_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "revision": {"type": "integer", "minimum": 0}}),
        _notify, admin=False, idempotency_required=True,
        expected_revision_required=True),
    V13Action('notify.channels.test', 'execute',
        closed({"channel_id": v13_identifier_schema()}),
        closed_with_required(
            {
                "ok": {"type": "boolean"},
                "http_status": {"type": "integer", "minimum": 0},
                "latency_ms": {"type": "integer", "minimum": 0},
                "error_code": text(64),
                "outbox_id": text(128),
            },
            ["ok", "latency_ms"],
        ),
        _notify, ready=_delivery_ready, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('notify.deliveries.list', 'read',
        closed(
            {},
            {
                "channel_id": text(128),
                "status": text(32),
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/NotifyDelivery"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        _notify, admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('notify.deliveries.retry', 'control',
        closed({"outbox_id": v13_identifier_schema()}),
        closed({
            "outbox_id": v13_identifier_schema(),
            "status": text(32),
            "attempts": {"type": "integer", "minimum": 0},
        }),
        _notify, ready=_delivery_ready, admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('ops.update.check', 'read',
        closed({}),
        closed_with_required(
            {
                "source": {"type": "string", "enum": ["git", "pip", "offline", "unknown"]},
                "current": text(64, minimum=1),
                "latest": text(64),
                "update_available": {"type": "boolean"},
                "dirty": {"type": "boolean"},
                "notes": {"type": "array", "items": text(256), "maxItems": 8},
            },
            ["source", "current", "update_available", "dirty"],
        ),
        _ops, admin=True, idempotency_required=False,
        expected_revision_required=False),
    V13Action('ops.update.apply', 'execute',
        closed({}, {"restart": {"type": "boolean"}}),
        closed(
            {"job_id": v13_identifier_schema(), "state": {"type": "string", "enum": ["queued", "running"]}}
        ),
        _ops, ready=_update_ready, admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('ops.update.rollback', 'execute',
        closed({"job_id": v13_identifier_schema()}),
        closed({
            "job_id": v13_identifier_schema(),
            "state": {"type": "string", "enum": ["queued", "running"]},
            "pre_commit": text(64, minimum=1),
        }),
        _ops, ready=_update_ready, admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('ops.update.stream', 'read',
        closed(
            {"job_id": v13_identifier_schema()},
            {
                "after_seq": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed({
            "job_id": v13_identifier_schema(),
            "state": {
                "type": "string",
                "enum": ["queued", "running", "succeeded", "failed", "rolled_back"],
            },
            "lines": {"type": "array", "items": {"$ref": "#/$defs/OpsLogLine"}, "maxItems": 100},
            "next_seq": {"type": "integer", "minimum": 0},
            "overflow": {"type": "boolean"},
        }),
        _ops, admin=True, idempotency_required=False,
        expected_revision_required=False),
    V13Action('ops.gc.run', 'execute',
        closed(
            {},
            {
                "lanes": {
                    "type": "array",
                    "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                    "maxItems": 16,
                },
                "dry_run": {"type": "boolean"},
            },
        ),
        closed(
            {"receipt": {"type": "array", "items": {"$ref": "#/$defs/GcLaneReceipt"}, "maxItems": 16}}
        ),
        _ops, admin=True, idempotency_required=True,
        expected_revision_required=False),
)
