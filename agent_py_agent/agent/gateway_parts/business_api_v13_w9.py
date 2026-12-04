"""W9 业务动作：冻结 schema、原生桥接、provider 就绪与异步任务声明。"""
from __future__ import annotations

from ..business_spaces import v13_w9_ai_assets as assets
from ..business_spaces import v13_w9_canary_markers as markers
from ..business_spaces import v13_w9_datasources as datasources
from ..business_spaces import v13_w9_hunting as hunting
from ..business_spaces import v13_w9_inbox_oauth as inbox
from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action


# LLM: 读取就绪事实不取任何令牌、连接或写权限。
# 函数用途: 判断 owner 业务存储是否已开启。
def _store_ready(call):
    return bool(getattr(call.services.host.config, "business_spaces_enabled", False))


# LLM: provider 仅从宿主绑定取得；未绑定不发布对应动作。
# 函数用途: 判断已声明的外部适配器是否可用。
def _provider_ready(call, name):
    return _store_ready(call) and getattr(call.services.host, "business_v13_providers", {}).get(name) is not None


# LLM: 只读解析器不会发 HTTP。
# 函数用途: 报告 OAuth 交换适配器就绪情况。
def _oauth_ready(call):
    return _provider_ready(call, "oauth_http")


# LLM: 当前没有内建 FIM 引擎，必须有宿主适配器。
# 函数用途: 报告 FIM 查询适配器就绪情况。
def _fim_ready(call):
    return _provider_ready(call, "osquery_fim")


V13_DEFS = {
    "V13AiAsset": closed(
        {
            "asset_id": {"$ref": "#/$defs/Id"},
            "kind": {
                "type": "string",
                "enum": ["model_endpoint", "mcp_server", "agent_plugin", "external_service"],
            },
            "name": text(200, minimum=1),
            "provider": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "endpoint_host": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
            "discovered_from": {
                "type": "string",
                "enum": ["model_profiles", "mcp_config", "plugins", "usage"],
            },
            "first_seen_at": {"$ref": "#/$defs/Timestamp"},
            "last_seen_at": {"$ref": "#/$defs/Timestamp"},
            "sanction_state": {
                "type": "string",
                "enum": ["unreviewed", "sanctioned", "restricted"],
            },
            "sanctioned_by": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "sanctioned_at": {"$ref": "#/$defs/Timestamp"},
            "reason": {"anyOf": [text(2000), {"type": "null"}]},
            "risk": closed(
                {
                    "level": {"type": "string", "enum": ["low", "medium", "high", "unknown"]},
                    "reasons": {"type": "array", "items": text(256), "maxItems": 10},
                }
            ),
        }
    ),
    "V13ArtifactRef": closed(
        {
            "artifact_id": {"$ref": "#/$defs/Id"},
            "version_ref": {"$ref": "#/$defs/Id"},
            "name": text(256, minimum=1),
            "mime_type": text(128, minimum=1),
            "size_bytes": {"type": "integer", "minimum": 0},
            "content_sha256": text(64, minimum=1),
        }
    ),
    "V13CanaryMarker": closed(
        {
            "token_id": {"$ref": "#/$defs/Id"},
            "space_id": {"$ref": "#/$defs/Id"},
            "kind": {"type": "string", "enum": ["credential", "api_key", "document"]},
            "label": text(120, minimum=1),
            "placement_hint": {"anyOf": [text(500), {"type": "null"}]},
            "state": {"type": "string", "enum": ["active", "revoked"]},
            "fingerprint": text(16, minimum=1),
            "artifact": {"anyOf": [{"$ref": "#/$defs/V13ArtifactRef"}, {"type": "null"}]},
            "expires_at": {"$ref": "#/$defs/Timestamp"},
            "trigger_count": {"type": "integer", "minimum": 0},
            "last_triggered_at": {"$ref": "#/$defs/Timestamp"},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13CountRow": closed(
        {"key": text(4096, minimum=1), "count": {"type": "integer", "minimum": 0}}
    ),
    "V13DatasourceView": closed(
        {
            "datasource_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "kind": text(64, minimum=1),
            "scope": {"type": "string", "enum": ["owner", "workspace"]},
            "queryable": {"type": "boolean"},
            "credential_ref": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
            "has_secret": {"type": "boolean"},
            "credential_keys": {"type": "array", "items": text(128, minimum=1), "maxItems": 50},
            "allowed_tables": {"type": "array", "items": text(128, minimum=1), "maxItems": 500},
            "poll_interval_sec": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "revision": {"type": "integer", "minimum": 0},
            "deleted": {"type": "boolean"},
        }
    ),
    "V13Entity": closed(
        {
            "type": {
                "type": "string",
                "enum": ["user", "host", "ip", "domain", "file_hash", "process", "url", "email"],
            },
            "value": text(512, minimum=1),
        }
    ),
    "V13FimEvent": closed(
        {
            "event_id": {"$ref": "#/$defs/Id"},
            "host": text(256, minimum=1),
            "path": text(4096, minimum=1),
            "action": {
                "type": "string",
                "enum": ["created", "modified", "deleted", "attributes_changed"],
            },
            "sha256_before": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
            "sha256_after": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
            "observed_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13FleetItem": closed(
        {
            "datasource_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "kind": text(64, minimum=1),
            "status": {"type": "string", "enum": ["healthy", "lagging", "down", "unknown"]},
            "last_event_at": {"$ref": "#/$defs/Timestamp"},
            "poll_interval_sec": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "lag_sec": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "last_test": {"anyOf": [{"$ref": "#/$defs/V13LastTest"}, {"type": "null"}]},
        }
    ),
    "V13HuntFinding": closed(
        {
            "title": text(300, minimum=1),
            "evidence": text(4000),
            "entities": {"type": "array", "items": {"$ref": "#/$defs/V13Entity"}, "maxItems": 50},
        }
    ),
    "V13InboxTemplate": closed(
        {
            "template_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "source": {"type": "string", "enum": ["builtin", "package"]},
            "package_id": {"$ref": "#/$defs/NullableId"},
            "body_schema": {"$ref": "#/$defs/JsonObject"},
            "sample": {"anyOf": [{"$ref": "#/$defs/JsonObject"}, {"type": "null"}]},
            "signing": {"$ref": "#/$defs/JsonObject"},
        }
    ),
    "V13InboxToken": closed(
        {
            "fingerprint": text(16, minimum=1),
            "token_id": {"$ref": "#/$defs/Id"},
            "label": text(120, minimum=1),
            "template_id": {"$ref": "#/$defs/NullableId"},
            "datasource_id": {"$ref": "#/$defs/NullableId"},
            "enabled": {"type": "boolean"},
            "expires_at": {"$ref": "#/$defs/Timestamp"},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "last_used_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13LakeColumn": closed(
        {
            "name": text(256, minimum=1),
            "type": text(64, minimum=1),
            "notnull": {"type": "boolean"},
            "pk": {"type": "boolean"},
        }
    ),
    "V13LakeTable": closed(
        {
            "datasource_id": {"$ref": "#/$defs/Id"},
            "table": text(256, minimum=1),
            "ocsf_class": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "columns": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13LakeColumn"},
                "maxItems": 500,
            },
            "row_count_estimate": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
        }
    ),
    "V13LakeUnsupported": closed(
        {
            "datasource_id": {"$ref": "#/$defs/Id"},
            "kind": text(64, minimum=1),
            "error_code": text(128, minimum=1),
        }
    ),
    "V13LastTest": closed(
        {
            "ok": {"type": "boolean"},
            "error_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "latency_ms": {"type": "number"},
            "tested_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13MarkerTrigger": closed(
        {
            "trigger_id": {"$ref": "#/$defs/Id"},
            "token_id": {"$ref": "#/$defs/Id"},
            "observed_at": {"$ref": "#/$defs/Timestamp"},
            "source": {"type": "string", "enum": ["inbox_push", "alert"]},
            "source_ref": {"$ref": "#/$defs/Id"},
            "details": {"$ref": "#/$defs/JsonObject"},
        }
    ),
    "V13OAuthApp": closed(
        {
            "connector_type": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "client_id": text(256, minimum=1),
            "authorize_url": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "pattern": "^https?://",
            },
            "token_url": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "pattern": "^https?://",
            },
            "scopes": {"type": "array", "items": text(256, minimum=1), "maxItems": 50},
            "redirect_uri": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "pattern": "^https?://",
            },
            "has_secret": {"type": "boolean"},
            "secret_ref_redacted": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
            "revision": {"type": "integer", "minimum": 0},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13PushSigning": closed(
        {
            "endpoint": {"const": "/remote-agent/push"},
            "headers": {"type": "array", "items": text(64, minimum=1), "maxItems": 4},
            "signature": text(256, minimum=1),
        }
    ),
    "V13QueryResult": closed(
        {
            "datasource_id": {"$ref": "#/$defs/Id"},
            "ok": {"type": "boolean"},
            "columns": {"type": "array", "items": text(256, minimum=1), "maxItems": 500},
            "rows": {
                "type": "array",
                "items": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/JsonScalar"},
                    "maxItems": 500,
                },
                "maxItems": 1000,
            },
            "truncated": {"type": "boolean"},
            "error_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "latency_ms": {"type": "number"},
        }
    ),
    "V13SavedHunt": closed(
        {
            "hunt_id": {"$ref": "#/$defs/Id"},
            "space_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "description": text(4000),
            "query": text(20000),
            "language": {"type": "string", "enum": ["sql"]},
            "datasource_ids": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 20},
            "created_by": text(128, minimum=1),
            "last_run": {"anyOf": [{"$ref": "#/$defs/JsonObject"}, {"type": "null"}]},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
}

V13_COLLECTIONS = {'datasource_health': 'owner',
 'datasource_tombstones': 'owner',
 'oauth_apps': 'owner',
 'oauth_states': 'owner',
 'ai_asset_decisions': 'owner',
 'saved_hunts': 'owner',
 'retro_hunt_settings': 'owner',
 'canary_markers': 'owner',
 'canary_triggers': 'owner'}

V13_JOB_KINDS = {
    'nl_query_translation': {"result_schema": closed(
        {
            "query": text(20000),
            "target": {"type": "string", "enum": ["sql", "sigma", "kql"]},
            "tables_used": {"type": "array", "items": text(256, minimum=1), "maxItems": 100},
            "explanation": text(4000),
            "warnings": {"type": "array", "items": text(500), "maxItems": 20},
        }
    ), "finalize": hunting.finalize_translation},
    'hunt_agent': {"result_schema": closed(
        {
            "summary": text(8000),
            "findings": {"type": "array", "items": {"$ref": "#/$defs/V13HuntFinding"}, "maxItems": 100},
            "queries_run": {"type": "array", "items": text(20000), "maxItems": 50},
        }
    ), "finalize": hunting.finalize_hunt},
}

V13_ACTIONS = (
    V13Action(
        name='datasources.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "kind": text(64, minimum=1),
                "queryable": {"type": "boolean"},
                "include_deleted": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13DatasourceView"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=datasources.list_datasources, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='datasources.create',
        effect='config',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'datasource_id': {'$ref': '#/$defs/Id'},
                'name': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                'kind': {'type': 'string', 'minLength': 1, 'maxLength': 64},
                'scope': {'type': 'string', 'enum': ['owner', 'workspace']},
                'dsn_template': {'type': 'string', 'minLength': 1, 'maxLength': 2048},
                'allowed_tables': {'type': 'array',
                                   'items': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                                   'maxItems': 500},
                'poll_interval_sec': {'type': 'integer', 'minimum': 10, 'maximum': 86400},
                'credentials': {'$ref': '#/$defs/JsonObject'}},
 'required': ['datasource_id', 'name', 'kind'],
 'additionalProperties': False},
        result_schema=closed({"datasource": {"$ref": "#/$defs/V13DatasourceView"}}),
        accepted_result_schema=None,
        handler=datasources.create_datasource, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='datasources.update',
        effect='config',
        params_schema=closed(
            {"datasource_id": {"$ref": "#/$defs/Id"}},
            {
                "name": text(200, minimum=1),
                "dsn_template": text(2048, minimum=1),
                "allowed_tables": {"type": "array", "items": text(128, minimum=1), "maxItems": 500},
                "poll_interval_sec": {"type": "integer", "minimum": 10, "maximum": 86400},
                "credentials": {"$ref": "#/$defs/JsonObject"},
            },
        ),
        result_schema=closed({"datasource": {"$ref": "#/$defs/V13DatasourceView"}}),
        accepted_result_schema=None,
        handler=datasources.update_datasource, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=True,
        aliases=(),
    ),
    V13Action(
        name='datasources.delete',
        effect='config',
        params_schema=closed({"datasource_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed(
            {
                "datasource_id": {"$ref": "#/$defs/Id"},
                "deleted": {"type": "boolean"},
                "mode": {"const": "tombstone"},
            }
        ),
        accepted_result_schema=None,
        handler=datasources.delete_datasource, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=True,
        aliases=(),
    ),
    V13Action(
        name='datasources.test',
        effect='execute',
        params_schema=closed({"datasource_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed(
            {
                "ok": {"type": "boolean"},
                "datasource_id": {"$ref": "#/$defs/Id"},
                "kind": text(64, minimum=1),
                "error_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
                "observation": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
                "connected": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                "latency_ms": {"type": "number"},
                "tested_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        accepted_result_schema=None,
        handler=datasources.test_datasource, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='datasources.fleet_health',
        effect='read',
        params_schema=closed(
            {}, {"space_id": {"$ref": "#/$defs/Id"}, "datasource_id": {"$ref": "#/$defs/Id"}}
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13FleetItem"}, "maxItems": 500},
                "generated_at": {"$ref": "#/$defs/Timestamp"},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=datasources.fleet_health, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='datasources.query',
        effect='read',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'statement': {'type': 'string', 'minLength': 0, 'maxLength': 20000},
                'language': {'type': 'string', 'enum': ['sql']},
                'datasource_ids': {'type': 'array', 'items': {'$ref': '#/$defs/Id'}, 'maxItems': 20},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000}},
 'required': ['statement'],
 'additionalProperties': False},
        result_schema=closed(
            {
                "results": {"type": "array", "items": {"$ref": "#/$defs/V13QueryResult"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=datasources.query, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='inbox.templates.list',
        effect='read',
        params_schema=closed({}, {"space_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13InboxTemplate"}, "maxItems": 200},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.list_templates, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='inbox.tokens.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "datasource_id": {"$ref": "#/$defs/Id"},
                "include_disabled": {"type": "boolean"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13InboxToken"}, "maxItems": 500},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.list_tokens, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='inbox.tokens.mint',
        effect='config',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'subscription_id': {'$ref': '#/$defs/Id'},
                'label': {'type': 'string', 'minLength': 1, 'maxLength': 120},
                'template_id': {'$ref': '#/$defs/Id'},
                'datasource_id': {'$ref': '#/$defs/Id'},
                'expires_in_days': {'type': 'integer', 'minimum': 1, 'maximum': 365},
                'allowed_source_ips': {'type': 'array',
                                       'items': {'type': 'string', 'minLength': 1, 'maxLength': 64},
                                       'maxItems': 20}},
 'required': ['label'],
 'additionalProperties': False},
        result_schema=closed(
            {
                "token": {"$ref": "#/$defs/V13InboxToken"},
                "secret": text(128, minimum=1),
                "signing": {"$ref": "#/$defs/V13PushSigning"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.mint_token, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='inbox.tokens.rotate',
        effect='config',
        params_schema=closed(
            {"fingerprint": text(16, minimum=1)},
            {"grace_hours": {"type": "integer", "minimum": 0, "maximum": 168}},
        ),
        result_schema=closed(
            {
                "token": {"$ref": "#/$defs/V13InboxToken"},
                "secret": text(128, minimum=1),
                "signing": {"$ref": "#/$defs/V13PushSigning"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.rotate_token, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='inbox.tokens.revoke',
        effect='config',
        params_schema=closed({"fingerprint": text(16, minimum=1)}),
        result_schema=closed({"token": {"$ref": "#/$defs/V13InboxToken"}}),
        accepted_result_schema=None,
        handler=inbox.revoke_token, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oauth.app.get',
        effect='read',
        params_schema=closed({"connector_type": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}}),
        result_schema=closed({"app": {"$ref": "#/$defs/V13OAuthApp"}}),
        accepted_result_schema=None,
        handler=inbox.get_oauth_app, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oauth.app.upsert',
        effect='config',
        params_schema={'type': 'object',
 'properties': {'connector_type': {'type': 'string', 'pattern': '^[a-z][a-z0-9_]{0,31}$'},
                'client_id': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                'client_secret_ref': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                'authorize_url': {'type': 'string', 'minLength': 1, 'maxLength': 2048, 'pattern': '^https?://'},
                'token_url': {'type': 'string', 'minLength': 1, 'maxLength': 2048, 'pattern': '^https?://'},
                'scopes': {'type': 'array',
                           'items': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                           'maxItems': 50},
                'redirect_uri': {'type': 'string', 'minLength': 1, 'maxLength': 2048, 'pattern': '^https?://'}},
 'required': ['connector_type', 'client_id', 'authorize_url', 'token_url', 'redirect_uri'],
 'additionalProperties': False},
        result_schema=closed({"app": {"$ref": "#/$defs/V13OAuthApp"}}),
        accepted_result_schema=None,
        handler=inbox.upsert_oauth_app, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oauth.app.delete',
        effect='config',
        params_schema=closed({"connector_type": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}}),
        result_schema=closed(
            {
                "connector_type": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                "deleted": {"type": "boolean"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.delete_oauth_app, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oauth.start',
        effect='config',
        params_schema=closed(
            {
                "connector_type": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                "datasource_id": {"$ref": "#/$defs/Id"},
            }
        ),
        result_schema=closed(
            {
                "authorize_url": text(4096, minimum=1),
                "state": text(128, minimum=1),
                "expires_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.oauth_start, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='oauth.complete',
        effect='config',
        params_schema=closed({"state": text(128, minimum=1), "code": text(2048, minimum=1)}),
        result_schema=closed(
            {
                "datasource_id": {"$ref": "#/$defs/Id"},
                "connected": {"type": "boolean"},
                "credential_ref": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.oauth_complete, ready=_oauth_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='datasources.refresh_push_token',
        effect='config',
        params_schema=closed(
            {"datasource_id": {"$ref": "#/$defs/Id"}},
            {"grace_hours": {"type": "integer", "minimum": 0, "maximum": 168}},
        ),
        result_schema=closed(
            {
                "token": {"$ref": "#/$defs/V13InboxToken"},
                "secret": text(128, minimum=1),
                "signing": {"$ref": "#/$defs/V13PushSigning"},
            }
        ),
        accepted_result_schema=None,
        handler=inbox.refresh_push_token, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='ai_assets.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "kind": {
                    "type": "string",
                    "enum": ["model_endpoint", "mcp_server", "agent_plugin", "external_service"],
                },
                "sanction_state": {"type": "string", "enum": ["unreviewed", "sanctioned", "restricted"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13AiAsset"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=assets.list_assets, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='ai_assets.sanction',
        effect='control',
        params_schema=closed(
            {"asset_id": {"$ref": "#/$defs/Id"}, "sanctioned": {"type": "boolean"}}, {"reason": text(2000)}
        ),
        result_schema=closed({"asset": {"$ref": "#/$defs/V13AiAsset"}}),
        accepted_result_schema=None,
        handler=assets.sanction, ready=_store_ready, admin=True,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='lake.schema',
        effect='read',
        params_schema=closed(
            {}, {"space_id": {"$ref": "#/$defs/Id"}, "datasource_id": {"$ref": "#/$defs/Id"}}
        ),
        result_schema=closed(
            {
                "tables": {"type": "array", "items": {"$ref": "#/$defs/V13LakeTable"}, "maxItems": 2000},
                "unsupported": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13LakeUnsupported"},
                    "maxItems": 500,
                },
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=hunting.lake_schema, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='lake.sql',
        effect='read',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'statement': {'type': 'string', 'minLength': 0, 'maxLength': 20000},
                'language': {'type': 'string', 'enum': ['sql', 'kql']},
                'datasource_id': {'$ref': '#/$defs/Id'},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000}},
 'required': ['statement'],
 'additionalProperties': False},
        result_schema=closed(
            {
                "results": {"type": "array", "items": {"$ref": "#/$defs/V13QueryResult"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=hunting.lake_sql, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='nl_query.translate',
        effect='execute',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'prompt': {'type': 'string', 'minLength': 0, 'maxLength': 4000},
                'target': {'type': 'string', 'enum': ['sql', 'sigma', 'kql']},
                'datasource_id': {'$ref': '#/$defs/Id'}},
 'required': ['prompt', 'target'],
 'additionalProperties': False},
        result_schema=closed({"job_id": {"$ref": "#/$defs/Id"}}),
        accepted_result_schema=closed(
            {
                "state": {"const": "accepted"},
                "operation_id": {"$ref": "#/$defs/Id"},
                "job_id": {"$ref": "#/$defs/Id"},
                "task_id": {"$ref": "#/$defs/Id"},
            }
        ),
        handler=hunting.translate, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='hunts.search',
        effect='execute',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'query': {'type': 'string', 'minLength': 0, 'maxLength': 20000},
                'mode': {'type': 'string', 'enum': ['query', 'agent']},
                'language': {'type': 'string', 'enum': ['sql']},
                'datasource_ids': {'type': 'array', 'items': {'$ref': '#/$defs/Id'}, 'maxItems': 20},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000}},
 'required': ['query'],
 'additionalProperties': False},
        result_schema=closed(
            {
                "results": {"type": "array", "items": {"$ref": "#/$defs/V13QueryResult"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=closed(
            {
                "state": {"const": "accepted"},
                "operation_id": {"$ref": "#/$defs/Id"},
                "job_id": {"$ref": "#/$defs/Id"},
                "task_id": {"$ref": "#/$defs/Id"},
            }
        ),
        handler=hunting.search, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=('soc.hunt.search',),
    ),
    V13Action(
        name='hunts.saved.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13SavedHunt"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=hunting.list_saved, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=('soc.hunt.saved.list',),
    ),
    V13Action(
        name='hunts.saved.get',
        effect='read',
        params_schema=closed({"hunt_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"hunt": {"$ref": "#/$defs/V13SavedHunt"}}),
        accepted_result_schema=None,
        handler=hunting.get_saved, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='hunts.saved.create',
        effect='config',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'name': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                'description': {'type': 'string', 'minLength': 0, 'maxLength': 4000},
                'query': {'type': 'string', 'minLength': 0, 'maxLength': 20000},
                'language': {'type': 'string', 'enum': ['sql']},
                'datasource_ids': {'type': 'array', 'items': {'$ref': '#/$defs/Id'}, 'maxItems': 20}},
 'required': ['name', 'query'],
 'additionalProperties': False},
        result_schema=closed({"hunt": {"$ref": "#/$defs/V13SavedHunt"}}),
        accepted_result_schema=None,
        handler=hunting.create_saved, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=('soc.hunt.saved.create',),
    ),
    V13Action(
        name='hunts.saved.delete',
        effect='config',
        params_schema=closed({"hunt_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"hunt_id": {"$ref": "#/$defs/Id"}, "deleted": {"type": "boolean"}}),
        accepted_result_schema=None,
        handler=hunting.delete_saved, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=True,
        aliases=(),
    ),
    V13Action(
        name='hunts.saved.run',
        effect='execute',
        params_schema=closed(
            {"hunt_id": {"$ref": "#/$defs/Id"}},
            {"limit": {"type": "integer", "minimum": 1, "maximum": 1000}},
        ),
        result_schema=closed(
            {
                "hunt": {"$ref": "#/$defs/V13SavedHunt"},
                "results": {"type": "array", "items": {"$ref": "#/$defs/V13QueryResult"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=hunting.run_saved, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=('soc.hunt.saved.run',),
    ),
    V13Action(
        name='retro_hunts.settings.get',
        effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "settings": closed(
                    {
                        "enabled": {"type": "boolean"},
                        "lookback_days": {"type": "integer", "minimum": 1, "maximum": 365},
                        "indicator_types": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["ip", "domain", "sha256", "md5", "url"]},
                            "maxItems": 5,
                        },
                        "max_matches_per_sync": {"type": "integer", "minimum": 1, "maximum": 500},
                        "revision": {"type": "integer", "minimum": 0},
                        "updated_at": {"$ref": "#/$defs/Timestamp"},
                    }
                ),
                "configured": {"type": "boolean"},
            }
        ),
        accepted_result_schema=None,
        handler=hunting.get_retro_settings, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='retro_hunts.settings.set',
        effect='config',
        params_schema=closed(
            {
                "enabled": {"type": "boolean"},
                "lookback_days": {"type": "integer", "minimum": 1, "maximum": 365},
                "indicator_types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["ip", "domain", "sha256", "md5", "url"]},
                    "maxItems": 5,
                },
                "max_matches_per_sync": {"type": "integer", "minimum": 1, "maximum": 500},
            }
        ),
        result_schema=closed(
            {
                "settings": closed(
                    {
                        "enabled": {"type": "boolean"},
                        "lookback_days": {"type": "integer", "minimum": 1, "maximum": 365},
                        "indicator_types": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["ip", "domain", "sha256", "md5", "url"]},
                            "maxItems": 5,
                        },
                        "max_matches_per_sync": {"type": "integer", "minimum": 1, "maximum": 500},
                        "revision": {"type": "integer", "minimum": 0},
                        "updated_at": {"$ref": "#/$defs/Timestamp"},
                    }
                ),
                "configured": {"type": "boolean"},
            }
        ),
        accepted_result_schema=None,
        handler=hunting.set_retro_settings, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=True,
        aliases=(),
    ),
    V13Action(
        name='fim.events.list',
        effect='read',
        params_schema=closed(
            {},
            {
                "space_id": {"$ref": "#/$defs/Id"},
                "host": text(256, minimum=1),
                "path_prefix": text(4096, minimum=1),
                "since": {"$ref": "#/$defs/Timestamp"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13FimEvent"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=markers.fim_events, ready=_fim_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='fim.summary.get',
        effect='read',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'window': {'type': 'string', 'pattern': '^[1-9][0-9]{0,3}[mhd]$'}},
 'required': ['window'],
 'additionalProperties': False},
        result_schema=closed(
            {
                "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "events_total": {"type": "integer", "minimum": 0},
                "by_action": {"$ref": "#/$defs/JsonObject"},
                "top_hosts": {"type": "array", "items": {"$ref": "#/$defs/V13CountRow"}, "maxItems": 20},
                "top_paths": {"type": "array", "items": {"$ref": "#/$defs/V13CountRow"}, "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=markers.fim_summary, ready=_fim_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='honeytokens.create',
        effect='config',
        params_schema={'type': 'object',
 'properties': {'space_id': {'$ref': '#/$defs/Id'},
                'kind': {'type': 'string', 'enum': ['credential', 'api_key', 'document']},
                'label': {'type': 'string', 'minLength': 1, 'maxLength': 120},
                'placement_hint': {'type': 'string', 'minLength': 0, 'maxLength': 500},
                'expires_in_days': {'type': 'integer', 'minimum': 1, 'maximum': 365}},
 'required': ['kind', 'label'],
 'additionalProperties': False},
        result_schema=closed({"marker": {"$ref": "#/$defs/V13CanaryMarker"}, "secret": text(512, minimum=1)}),
        accepted_result_schema=None,
        handler=markers.create_marker, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='honeytokens.triggers.list',
        effect='read',
        params_schema=closed(
            {"token_id": {"$ref": "#/$defs/Id"}},
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13MarkerTrigger"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        accepted_result_schema=None,
        handler=markers.list_triggers, ready=_store_ready, admin=False,
        idempotency_required=False, expected_revision_required=False,
        aliases=(),
    ),
    V13Action(
        name='honeytokens.revoke',
        effect='control',
        params_schema=closed({"token_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"marker": {"$ref": "#/$defs/V13CanaryMarker"}}),
        accepted_result_schema=None,
        handler=markers.revoke_marker, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=True,
        aliases=(),
    ),
    V13Action(
        name='honeytokens.delete',
        effect='config',
        params_schema=closed({"token_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"token_id": {"$ref": "#/$defs/Id"}, "deleted": {"type": "boolean"}}),
        accepted_result_schema=None,
        handler=markers.delete_marker, ready=_store_ready, admin=False,
        idempotency_required=True, expected_revision_required=True,
        aliases=(),
    ),
)
