"""W10身份和访问动作的冻结契约投影；运行时不读取任务资料。"""
from __future__ import annotations

from ..business_spaces import v13_w10_access_review as access_review
from ..business_spaces import v13_w10_credentials as credentials
from ..business_spaces import v13_w10_identity as identity
from ..business_spaces import v13_w10_mfa as mfa
from ..business_spaces import v13_w10_tenancy as tenancy
from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action


# LLM: ready无live context只读组合根的接线事实；执行时仍由v13_provider复核实时授权。
# 函数用途: 检查可选模型连通性提供者。
def _probe_ready(call):
    return getattr(call.services.host, 'business_v13_providers', {}).get('llm_probe') is not None


V13_DEFS = {
    "V13AccessFinding": closed(
        {
            "finding_id": {"$ref": "#/$defs/Id"},
            "kind": {
                "type": "string",
                "enum": ["dormant_account", "stale_token", "privilege_drift"],
            },
            "provider": text(32, minimum=1),
            "subject": text(256, minimum=1),
            "severity": {"type": "string", "enum": ["low", "medium", "high"]},
            "status": {
                "type": "string",
                "enum": ["open", "acknowledged", "revocation_marked", "resolved"],
            },
            "evidence": {"$ref": "#/$defs/JsonObject"},
            "first_seen_at": {"$ref": "#/$defs/Timestamp"},
            "last_seen_at": {"$ref": "#/$defs/Timestamp"},
            "acknowledged_by": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "note": {"anyOf": [text(2000), {"type": "null"}]},
            "revision": {"type": "integer", "minimum": 0},
        }
    ),
    "V13AccessKind": closed(
        {
            "kind": {
                "type": "string",
                "enum": ["dormant_account", "stale_token", "privilege_drift"],
            },
            "description": text(500),
            "providers": {"type": "array", "items": text(32, minimum=1), "maxItems": 10},
        }
    ),
    "V13AdminUser": closed(
        {
            "user_id": text(128, minimum=1),
            "display_name": text(200, minimum=1),
            "status": {"type": "string", "enum": ["enabled", "disabled"]},
            "roles": {"type": "array", "items": text(64, minimum=1), "maxItems": 50},
            "is_admin": {"type": "boolean"},
            "has_password": {"type": "boolean"},
            "mfa_enabled": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
            "in_audit_group": {"type": "boolean"},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13ApiKey": closed(
        {
            "key_id": {"$ref": "#/$defs/Id"},
            "name": text(120, minimum=1),
            "prefix": text(16, minimum=1),
            "scopes": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
            "enabled": {"type": "boolean"},
            "expires_at": {"$ref": "#/$defs/Timestamp"},
            "last_used_at": {"$ref": "#/$defs/Timestamp"},
            "created_by": text(128, minimum=1),
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13ChildTenant": closed(
        {
            "tenant_id": {"$ref": "#/$defs/Id"},
            "display_name": text(200, minimum=1),
            "status": text(32, minimum=1),
            "alerts_open": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "alerts_critical_open": {
                "anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]
            },
            "cases_open": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            "last_alert_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13EndpointLocality": closed(
        {
            "provider_id": text(128, minimum=1),
            "host": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
            "locality": {"type": "string", "enum": ["loopback", "private", "public", "unknown"]},
        }
    ),
    "V13GrantedPermission": closed(
        {
            "permission": text(128, minimum=1),
            "granted_by": {"type": "array", "items": text(64, minimum=1), "maxItems": 50},
        }
    ),
    "V13LlmProvider": closed(
        {
            "provider_id": text(128, minimum=1),
            "display_name": {"anyOf": [text(200, minimum=1), {"type": "null"}]},
            "api_base_host": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
            "has_secret": {"type": "boolean"},
            "enabled": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
            "models": {"type": "array", "items": text(256, minimum=1), "maxItems": 500},
        }
    ),
    "V13MfaPolicy": closed(
        {
            "required": {"type": "boolean"},
            "enforce_for": {"type": "string", "enum": ["all", "admins"]},
            "grace_days": {"type": "integer", "minimum": 0, "maximum": 90},
            "revision": {"type": "integer", "minimum": 0},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13PasskeyView": closed(
        {
            "credential_id": text(1024, minimum=1),
            "label": text(120, minimum=1),
            "algorithm": {"type": "string", "enum": ["ES256", "RS256"]},
            "sign_count": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "last_used_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13PermissionEntry": closed(
        {
            "permission": text(128, minimum=1),
            "effect": {
                "type": "string",
                "enum": ["read", "config", "control", "execute", "dispatch"],
            },
            "domain": text(64, minimum=1),
            "source": {"type": "string", "enum": ["frozen", "v13"]},
        }
    ),
    "V13PortfolioAlert": closed(
        {
            "tenant_id": {"$ref": "#/$defs/Id"},
            "alert_id": {"$ref": "#/$defs/Id"},
            "title": text(300, minimum=1),
            "severity": {"type": "string", "enum": ["info", "low", "medium", "high", "critical"]},
            "status": text(32, minimum=1),
            "created_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13Preferences": closed(
        {
            "theme": {"type": "string", "enum": ["light", "dark", "system"]},
            "default_time_window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
            "locale": text(16, minimum=1),
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13ProviderLink": closed(
        {
            "provider": {"type": "string", "enum": ["local", "feishu"]},
            "linked": {"type": "boolean"},
            "subject": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
        }
    ),
    "V13Role": closed(
        {
            "role_id": {"$ref": "#/$defs/Id"},
            "name": text(64, minimum=1),
            "description": text(1000),
            "permissions": {"type": "array", "items": text(128, minimum=1), "maxItems": 1000},
            "builtin": {"type": "boolean"},
            "member_count": {"type": "integer", "minimum": 0},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13ScimToken": closed(
        {
            "token_id": {"$ref": "#/$defs/Id"},
            "name": text(120, minimum=1),
            "prefix": text(16, minimum=1),
            "enabled": {"type": "boolean"},
            "expires_at": {"$ref": "#/$defs/Timestamp"},
            "last_used_at": {"$ref": "#/$defs/Timestamp"},
            "rotated_from": {"$ref": "#/$defs/NullableId"},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13SessionMe": closed(
        {
            "user_id": text(128, minimum=1),
            "owner_id": {"$ref": "#/$defs/Id"},
            "display_name": text(200, minimum=1),
            "email": {"anyOf": [text(320, minimum=1), {"type": "null"}]},
            "roles": {"type": "array", "items": text(64, minimum=1), "maxItems": 50},
            "is_admin": {"type": "boolean"},
            "preferences": {"$ref": "#/$defs/V13Preferences"},
            "mfa": closed(
                {
                    "enabled": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                    "required_by_policy": {"type": "boolean"},
                }
            ),
            "auth_method": {"type": "string", "enum": ["gateway_token", "session"]},
        }
    ),
    "V13Tenant": closed(
        {
            "tenant_id": {"$ref": "#/$defs/Id"},
            "owner_id": {"$ref": "#/$defs/Id"},
            "kind": {
                "type": "string",
                "enum": ["main", "local_user", "provider_user", "provider_group"],
            },
            "display_name": text(200, minimum=1),
            "status": {"type": "string", "enum": ["enabled", "disabled", "active", "unknown"]},
            "is_admin": {"type": "boolean"},
            "quota": closed(
                {
                    "used_bytes": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                    "limit_bytes": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                }
            ),
            "created_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13WaitlistEntry": closed(
        {
            "entry_id": {"$ref": "#/$defs/Id"},
            "email": text(320, minimum=1),
            "organization": {"anyOf": [text(200, minimum=1), {"type": "null"}]},
            "note": {"anyOf": [text(2000), {"type": "null"}]},
            "status": {
                "type": "string",
                "enum": ["pending", "approved", "rejected", "provisioned"],
            },
            "decided_by": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "tenant_id": {"$ref": "#/$defs/NullableId"},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
}

V13_COLLECTIONS = {'access_findings': 'main',
 'access_review_runs': 'main',
 'api_keys': 'owner',
 'mfa_policy': 'main',
 'passkeys': 'owner',
 'rbac_assignments': 'main',
 'rbac_roles': 'main',
 'scim_tokens': 'main',
 'soc_alerts': 'owner',
 'soc_cases': 'owner',
 'user_preferences': 'owner',
 'waitlist_entries': 'main',
 'webauthn_challenges': 'owner'}

V13_JOB_KINDS = {}

V13_ACTIONS = (
    V13Action(
        name='auth.sso.status', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "enabled": {"type": "boolean"},
                "provider": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
                "issuer_host": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
                "client_id_masked": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
                "login_supported": {"type": "boolean"},
                "revision": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
            }
        ),
        handler=identity.sso_status, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='auth.session.me', effect='read',
        params_schema=closed({}),
        result_schema=closed({"me": {"$ref": "#/$defs/V13SessionMe"}}),
        handler=identity.session_me, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='auth.session.login', effect='control',
        params_schema=closed(
            {"password": text(1024, minimum=1)},
            {
                "totp_code": {"type": "string", "pattern": "^[0-9]{6}$"},
                "ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 604800},
            },
        ),
        result_schema=closed(
            {
                "principal_id": text(128, minimum=1),
                "account_source": text(32, minimum=1),
                "owner_id": {"$ref": "#/$defs/Id"},
                "display_name": text(200, minimum=1),
                "revision": {"type": "integer", "minimum": 0},
                "issued_at": {"type": "integer", "minimum": 0},
                "expires_at": {"type": "integer", "minimum": 0},
                "session_token": text(4096, minimum=1),
            }
        ),
        handler=identity.login, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.preferences.get', effect='read',
        params_schema=closed({}),
        result_schema=closed({"preferences": {"$ref": "#/$defs/V13Preferences"}}),
        handler=identity.get_preferences, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='auth.preferences.update', effect='config',
        params_schema=closed(
            {},
            {
                "theme": {"type": "string", "enum": ["light", "dark", "system"]},
                "default_time_window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
                "locale": text(16, minimum=1),
            },
        ),
        result_schema=closed({"preferences": {"$ref": "#/$defs/V13Preferences"}}),
        handler=identity.update_preferences, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.mfa.status', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "enabled": {"type": "boolean"},
                "pending": {"type": "boolean"},
                "recovery_codes_remaining": {
                    "anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]
                },
                "passkeys": {"type": "integer", "minimum": 0},
                "policy": {"$ref": "#/$defs/V13MfaPolicy"},
            }
        ),
        handler=mfa.status, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='auth.mfa.enroll_begin', effect='config',
        params_schema=closed({}),
        result_schema=closed(
            {
                "secret": text(64, minimum=1),
                "otpauth_uri": text(1024, minimum=1),
                "recovery_codes": {"type": "array", "items": text(32, minimum=1), "maxItems": 8},
                "expires_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        handler=mfa.enroll_begin, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.mfa.enroll_confirm', effect='config',
        params_schema=closed({"code": {"type": "string", "pattern": "^[0-9]{6}$"}}),
        result_schema=closed({"enabled": {"type": "boolean"}}),
        handler=mfa.enroll_confirm, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.mfa.verify', effect='control',
        params_schema=closed({"code": text(64, minimum=1)}),
        result_schema=closed({"verified": {"type": "boolean"}, "recovery_code_used": {"type": "boolean"}}),
        handler=mfa.verify, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.mfa.policy.set', effect='config',
        params_schema=closed(
            {"required": {"type": "boolean"}},
            {
                "enforce_for": {"type": "string", "enum": ["all", "admins"]},
                "grace_days": {"type": "integer", "minimum": 0, "maximum": 90},
            },
        ),
        result_schema=closed({"policy": {"$ref": "#/$defs/V13MfaPolicy"}}),
        handler=mfa.set_policy, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='auth.mfa.disable', effect='config',
        params_schema=closed({"code": text(64, minimum=1)}),
        result_schema=closed({"enabled": {"type": "boolean"}}),
        handler=mfa.disable, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.mfa.reset', effect='config',
        params_schema=closed({"user_id": text(128, minimum=1)}),
        result_schema=closed({"user_id": text(128, minimum=1), "enabled": {"type": "boolean"}}),
        handler=mfa.reset, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.passkeys.register', effect='config',
        params_schema=closed(
            {"phase": {"type": "string", "enum": ["begin", "finish"]}},
            {
                "rp_id": text(253, minimum=1),
                "origin": {"type": "string", "minLength": 1, "maxLength": 2048, "pattern": "^https?://"},
                "label": text(120, minimum=1),
                "challenge_id": {"$ref": "#/$defs/Id"},
                "credential": {"$ref": "#/$defs/JsonObject"},
            },
        ),
        result_schema=closed(
            {
                "phase": {"type": "string", "enum": ["begin", "finish"]},
                "challenge_id": {"$ref": "#/$defs/NullableId"},
                "options": {"anyOf": [{"$ref": "#/$defs/JsonObject"}, {"type": "null"}]},
                "passkey": {"anyOf": [{"$ref": "#/$defs/V13PasskeyView"}, {"type": "null"}]},
            }
        ),
        handler=mfa.passkey_register, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.passkeys.authenticate', effect='control',
        params_schema=closed(
            {"phase": {"type": "string", "enum": ["begin", "finish"]}},
            {
                "rp_id": text(253, minimum=1),
                "origin": {"type": "string", "minLength": 1, "maxLength": 2048, "pattern": "^https?://"},
                "challenge_id": {"$ref": "#/$defs/Id"},
                "credential": {"$ref": "#/$defs/JsonObject"},
            },
        ),
        result_schema=closed(
            {
                "phase": {"type": "string", "enum": ["begin", "finish"]},
                "challenge_id": {"$ref": "#/$defs/NullableId"},
                "options": {"anyOf": [{"$ref": "#/$defs/JsonObject"}, {"type": "null"}]},
                "verified": {"type": "boolean"},
                "credential_id": {"anyOf": [text(1024, minimum=1), {"type": "null"}]},
            }
        ),
        handler=mfa.passkey_authenticate, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='auth.passkeys.list', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/V13PasskeyView"}, "maxItems": 50}}
        ),
        handler=mfa.passkey_list, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='auth.passkeys.delete', effect='config',
        params_schema=closed({"credential_id": text(1024, minimum=1)}),
        result_schema=closed({"credential_id": text(1024, minimum=1), "deleted": {"type": "boolean"}}),
        handler=mfa.passkey_delete, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='rbac.roles.list', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {"roles": {"type": "array", "items": {"$ref": "#/$defs/V13Role"}, "maxItems": 200}}
        ),
        handler=identity.list_roles, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='rbac.roles.create', effect='config',
        params_schema={'type': 'object',
         'properties': {'name': {'type': 'string', 'minLength': 1, 'maxLength': 64},
                        'description': {'type': 'string', 'minLength': 0, 'maxLength': 1000},
                        'permissions': {'type': 'array',
                                        'items': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                                        'maxItems': 1000}},
         'required': ['name', 'permissions'],
         'additionalProperties': False},
        result_schema=closed({"role": {"$ref": "#/$defs/V13Role"}}),
        handler=identity.create_role, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='rbac.roles.update', effect='config',
        params_schema=closed(
            {"role_id": {"$ref": "#/$defs/Id"}},
            {
                "name": text(64, minimum=1),
                "description": text(1000),
                "permissions": {"type": "array", "items": text(128, minimum=1), "maxItems": 1000},
            },
        ),
        result_schema=closed({"role": {"$ref": "#/$defs/V13Role"}}),
        handler=identity.update_role, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='rbac.roles.delete', effect='config',
        params_schema=closed({"role_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"role_id": {"$ref": "#/$defs/Id"}, "deleted": {"type": "boolean"}}),
        handler=identity.delete_role, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='rbac.roles.seed', effect='config',
        params_schema=closed({}),
        result_schema=closed(
            {
                "roles": {"type": "array", "items": {"$ref": "#/$defs/V13Role"}, "maxItems": 200},
                "created": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 10},
            }
        ),
        handler=identity.seed_roles, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='rbac.permissions.list', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "permissions": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13PermissionEntry"},
                    "maxItems": 2000,
                },
                "catalog_revision": text(64, minimum=1),
            }
        ),
        handler=identity.list_permissions, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='admin.users.list', effect='read',
        params_schema=closed(
            {},
            {
                "status": {"type": "string", "enum": ["enabled", "disabled"]},
                "query": text(128, minimum=1),
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13AdminUser"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=identity.list_users, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='admin.users.get', effect='read',
        params_schema=closed({"user_id": text(128, minimum=1)}),
        result_schema=closed({"user": {"$ref": "#/$defs/V13AdminUser"}}),
        handler=identity.get_user, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='admin.users.set_roles', effect='config',
        params_schema=closed(
            {
                "user_id": text(128, minimum=1),
                "roles": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 50},
            },
            {"mode": {"type": "string", "enum": ["replace", "add", "remove"]}},
        ),
        result_schema=closed(
            {
                "user_id": text(128, minimum=1),
                "roles": {"type": "array", "items": text(64, minimum=1), "maxItems": 50},
                "revision": {"type": "integer", "minimum": 0},
            }
        ),
        handler=identity.set_user_roles, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='admin.users.set_status', effect='control',
        params_schema=closed(
            {
                "user_id": text(128, minimum=1),
                "status": {"type": "string", "enum": ["enabled", "disabled"]},
            },
            {"reason": text(1000)},
        ),
        result_schema=closed({"user": {"$ref": "#/$defs/V13AdminUser"}}),
        handler=identity.set_user_status, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='identity.effective_permissions', effect='read',
        params_schema=closed(
            {},
            {
                "user_id": text(128, minimum=1),
                "provider": {"type": "string", "enum": ["all", "local", "feishu"]},
            },
        ),
        result_schema=closed(
            {
                "user_id": text(128, minimum=1),
                "providers": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13ProviderLink"},
                    "maxItems": 10,
                },
                "is_admin": {"type": "boolean"},
                "roles": {"type": "array", "items": text(64, minimum=1), "maxItems": 50},
                "permissions": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13GrantedPermission"},
                    "maxItems": 2000,
                },
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=identity.effective_permissions, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='tenants.me', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "tenant": {"$ref": "#/$defs/V13Tenant"},
                "identity": closed({"subject_id": text(128, minimum=1), "channel": text(32, minimum=1)}),
            }
        ),
        handler=tenancy.me, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='tenants.users.list', effect='read',
        params_schema=closed(
            {},
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13AdminUser"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=tenancy.my_users, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='tenants.admin.list', effect='read',
        params_schema=closed(
            {},
            {
                "status": text(32, minimum=1),
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13Tenant"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=tenancy.admin_list, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='tenants.admin.provision', effect='config',
        params_schema=closed(
            {"user_id": text(128, minimum=1)},
            {
                "display_name": text(200, minimum=1),
                "quota_bytes": {"type": "integer", "minimum": 0},
                "waitlist_entry_id": {"$ref": "#/$defs/Id"},
            },
        ),
        result_schema=closed(
            {
                "tenant": {"$ref": "#/$defs/V13Tenant"},
                "waitlist_entry": {"anyOf": [{"$ref": "#/$defs/V13WaitlistEntry"}, {"type": "null"}]},
            }
        ),
        handler=tenancy.provision, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='mssp.children.list', effect='read',
        params_schema=closed(
            {},
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13ChildTenant"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=tenancy.children, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='mssp.portfolio.get', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "tenants": {"type": "integer", "minimum": 0},
                "alerts_open": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "alerts_by_severity": {"$ref": "#/$defs/JsonObject"},
                "cases_open": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
                "top_tenants": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13ChildTenant"},
                    "maxItems": 20,
                },
                "generated_at": {"$ref": "#/$defs/Timestamp"},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=tenancy.portfolio, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='mssp.portfolio.alerts', effect='read',
        params_schema=closed(
            {},
            {
                "severity": {"type": "string", "enum": ["info", "low", "medium", "high", "critical"]},
                "status": text(32, minimum=1),
                "tenant_id": {"$ref": "#/$defs/Id"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13PortfolioAlert"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=tenancy.portfolio_alerts, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='waitlist.entries.list', effect='read',
        params_schema=closed(
            {},
            {
                "status": {"type": "string", "enum": ["pending", "approved", "rejected", "provisioned"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13WaitlistEntry"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=tenancy.waitlist_list, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='waitlist.entries.update', effect='control',
        params_schema=closed(
            {
                "entry_id": {"$ref": "#/$defs/Id"},
                "status": {"type": "string", "enum": ["approved", "rejected"]},
            },
            {"note": text(2000)},
        ),
        result_schema=closed({"entry": {"$ref": "#/$defs/V13WaitlistEntry"}}),
        handler=tenancy.waitlist_update, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='waitlist.entries.create', effect='config',
        params_schema=closed(
            {"email": text(320, minimum=1)}, {"organization": text(200, minimum=1), "note": text(2000)}
        ),
        result_schema=closed({"entry": {"$ref": "#/$defs/V13WaitlistEntry"}}),
        handler=tenancy.waitlist_create, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='access_review.kinds', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {"kinds": {"type": "array", "items": {"$ref": "#/$defs/V13AccessKind"}, "maxItems": 10}}
        ),
        handler=access_review.kinds, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='access_review.summary', effect='read',
        params_schema=closed(
            {},
            {
                "provider": {
                    "type": "string",
                    "enum": ["all", "local", "feishu", "api_keys", "scim", "inbox_tokens"],
                }
            },
        ),
        result_schema=closed(
            {
                "provider": text(32, minimum=1),
                "last_run_at": {"$ref": "#/$defs/Timestamp"},
                "open": {"type": "integer", "minimum": 0},
                "by_kind": {"$ref": "#/$defs/JsonObject"},
                "by_severity": {"$ref": "#/$defs/JsonObject"},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=access_review.summary, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='access_review.findings.list', effect='read',
        params_schema=closed(
            {},
            {
                "provider": {
                    "type": "string",
                    "enum": ["all", "local", "feishu", "api_keys", "scim", "inbox_tokens"],
                },
                "kind": {"type": "string", "enum": ["dormant_account", "stale_token", "privilege_drift"]},
                "status": {
                    "type": "string",
                    "enum": ["open", "acknowledged", "revocation_marked", "resolved"],
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
                "cursor": {"$ref": "#/$defs/Cursor"},
            },
        ),
        result_schema=closed(
            {
                "items": {"type": "array", "items": {"$ref": "#/$defs/V13AccessFinding"}, "maxItems": 100},
                "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=access_review.findings, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='access_review.run', effect='execute',
        params_schema=closed(
            {},
            {
                "provider": {
                    "type": "string",
                    "enum": ["all", "local", "feishu", "api_keys", "scim", "inbox_tokens"],
                }
            },
        ),
        result_schema=closed(
            {
                "run": closed(
                    {
                        "run_id": {"$ref": "#/$defs/Id"},
                        "state": {"type": "string", "enum": ["completed", "failed"]},
                        "provider": text(32, minimum=1),
                        "started_at": {"$ref": "#/$defs/Timestamp"},
                        "finished_at": {"$ref": "#/$defs/Timestamp"},
                        "findings_created": {"type": "integer", "minimum": 0},
                        "findings_resolved": {"type": "integer", "minimum": 0},
                        "coverage": {"$ref": "#/$defs/Coverage"},
                    }
                )
            }
        ),
        handler=access_review.run, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='access_review.findings.acknowledge', effect='control',
        params_schema=closed(
            {"finding_id": {"$ref": "#/$defs/Id"}},
            {
                "decision": {"type": "string", "enum": ["acknowledge", "mark_revocation"]},
                "note": text(2000),
            },
        ),
        result_schema=closed({"finding": {"$ref": "#/$defs/V13AccessFinding"}}),
        handler=access_review.acknowledge, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='deployment.airgap_status', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "airgapped": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                "outbound_network": {"type": "string", "enum": ["allowed", "blocked", "unknown"]},
                "model_endpoints": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13EndpointLocality"},
                    "maxItems": 100,
                },
                "evidence": {"type": "array", "items": text(500), "maxItems": 20},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=credentials.airgap_status, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='deployment.llm.status', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {
                "selected_profile_id": {"$ref": "#/$defs/NullableId"},
                "profiles": {"type": "integer", "minimum": 0},
                "providers": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/V13LlmProvider"},
                    "maxItems": 100,
                },
                "runtime": {"$ref": "#/$defs/JsonObject"},
                "coverage": {"$ref": "#/$defs/Coverage"},
            }
        ),
        handler=credentials.llm_status, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='deployment.llm.credentials.get', effect='read',
        params_schema=closed({}, {"provider_id": text(128, minimum=1)}),
        result_schema=closed(
            {"providers": {"type": "array", "items": {"$ref": "#/$defs/V13LlmProvider"}, "maxItems": 100}}
        ),
        handler=credentials.credentials_get, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='deployment.llm.credentials.upsert', effect='config',
        params_schema=closed(
            {"provider_id": text(128, minimum=1)},
            {
                "display_name": text(200, minimum=1),
                "api_base": {"type": "string", "minLength": 1, "maxLength": 2048, "pattern": "^https?://"},
                "api_key": text(4096, minimum=1),
                "models": {"type": "array", "items": text(256, minimum=1), "maxItems": 500},
                "enabled": {"type": "boolean"},
            },
        ),
        result_schema=closed({"provider": {"$ref": "#/$defs/V13LlmProvider"}}),
        handler=credentials.credentials_upsert, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='deployment.llm.credentials.delete', effect='config',
        params_schema=closed({"provider_id": text(128, minimum=1)}),
        result_schema=closed({"provider_id": text(128, minimum=1), "deleted": {"type": "boolean"}}),
        handler=credentials.credentials_delete, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='deployment.llm.credentials.test', effect='execute',
        params_schema=closed({"provider_id": text(128, minimum=1)}),
        result_schema=closed(
            {
                "provider_id": text(128, minimum=1),
                "ok": {"type": "boolean"},
                "latency_ms": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "error_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
                "tested_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        handler=credentials.credentials_test, admin=False,
        idempotency_required=True, expected_revision_required=False, ready=_probe_ready,
    ),
    V13Action(
        name='deployment.llm.credentials.discover_models', effect='execute',
        params_schema=closed({"provider_id": text(128, minimum=1)}),
        result_schema=closed(
            {
                "provider_id": text(128, minimum=1),
                "models": {"type": "array", "items": text(256, minimum=1), "maxItems": 1000},
                "fetched_at": {"$ref": "#/$defs/Timestamp"},
            }
        ),
        handler=credentials.discover_models, admin=False,
        idempotency_required=True, expected_revision_required=False, ready=_probe_ready,
    ),
    V13Action(
        name='api_keys.list', effect='read',
        params_schema=closed({}, {"include_revoked": {"type": "boolean"}}),
        result_schema=closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/V13ApiKey"}, "maxItems": 500}}
        ),
        handler=credentials.api_keys_list, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='api_keys.create', effect='config',
        params_schema=closed(
            {"name": text(120, minimum=1)},
            {
                "scopes": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
                "expires_in_days": {"type": "integer", "minimum": 1, "maximum": 730},
            },
        ),
        result_schema=closed({"key": {"$ref": "#/$defs/V13ApiKey"}, "secret": text(128, minimum=1)}),
        handler=credentials.api_keys_create, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='api_keys.update', effect='config',
        params_schema=closed(
            {"key_id": {"$ref": "#/$defs/Id"}},
            {
                "name": text(120, minimum=1),
                "scopes": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
                "enabled": {"type": "boolean"},
            },
        ),
        result_schema=closed({"key": {"$ref": "#/$defs/V13ApiKey"}}),
        handler=credentials.api_keys_update, admin=False,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='api_keys.revoke', effect='config',
        params_schema=closed({"key_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"key": {"$ref": "#/$defs/V13ApiKey"}}),
        handler=credentials.api_keys_revoke, admin=False,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='api_keys.verify', effect='read',
        params_schema=closed({"secret": text(256, minimum=1)}),
        result_schema=closed(
            {
                "valid": {"type": "boolean"},
                "key_id": {"$ref": "#/$defs/NullableId"},
                "scopes": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
            }
        ),
        handler=credentials.api_keys_verify, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='scim_tokens.list', effect='read',
        params_schema=closed({}),
        result_schema=closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/V13ScimToken"}, "maxItems": 100}}
        ),
        handler=credentials.scim_list, admin=True,
        idempotency_required=False, expected_revision_required=False,
    ),
    V13Action(
        name='scim_tokens.create', effect='config',
        params_schema=closed(
            {"name": text(120, minimum=1)},
            {"expires_in_days": {"type": "integer", "minimum": 1, "maximum": 730}},
        ),
        result_schema=closed({"token": {"$ref": "#/$defs/V13ScimToken"}, "secret": text(128, minimum=1)}),
        handler=credentials.scim_create, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='scim_tokens.rotate', effect='config',
        params_schema=closed({"token_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"token": {"$ref": "#/$defs/V13ScimToken"}, "secret": text(128, minimum=1)}),
        handler=credentials.scim_rotate, admin=True,
        idempotency_required=True, expected_revision_required=True,
    ),
    V13Action(
        name='scim_tokens.revoke', effect='config',
        params_schema=closed({"token_id": {"$ref": "#/$defs/Id"}}),
        result_schema=closed({"token": {"$ref": "#/$defs/V13ScimToken"}}),
        handler=credentials.scim_revoke, admin=True,
        idempotency_required=True, expected_revision_required=False,
    ),
    V13Action(
        name='scim_tokens.verify', effect='read',
        params_schema=closed({"secret": text(256, minimum=1)}),
        result_schema=closed({"valid": {"type": "boolean"}, "token_id": {"$ref": "#/$defs/NullableId"}}),
        handler=credentials.scim_verify, admin=False,
        idempotency_required=False, expected_revision_required=False,
    ),
)
