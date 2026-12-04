"""W5 业务动作的静态 DTO 与原领域接线；运行时不读取任务资料。"""
from __future__ import annotations

from ..business_spaces import gap158_w5_custom_tools as custom
from ..business_spaces import gap158_w5_mcp_servers as mcp
from ..business_spaces import gap158_w5_skill_packages as skills
from ..plugin_host.schemas import closed, integer, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema


def _custom_ready(call):
    """只投影配置开关，真实调用继续经过 owner 与插件执行门。"""
    return getattr(call.services.host.config, 'custom_tools_enabled', False) is True


V13_DEFS = {
    "CustomTool": closed_with_required(
        {
            "tool_id": v13_identifier_schema(),
            "name": text(64, minimum=1),
            "language": {"type": "string", "enum": ["python", "shell"]},
            "plugin_id": text(128),
            "state": {"type": "string", "enum": ["installed", "pending_authorization", "disabled"]},
            "sha256": text(64, minimum=1),
        },
        ["tool_id", "name", "language", "state", "sha256"],
    ),
    "McpServer": closed({
        "name": text(64, minimum=1),
        "enabled": {"type": "boolean"},
        "connected": {"type": "boolean"},
        "tool_count": {"type": "integer", "minimum": 0},
        "entry": {"type": "object"},
    }),
    "McpTool": closed(
        {"name": text(128, minimum=1), "model_name": text(192, minimum=1)},
        {"description": text(1000), "effect": text(32)},
    ),
    "MissingSkill": closed(
        {
            "name": text(128, minimum=1),
            "reason": {"type": "string", "enum": ["directory_missing", "skill_md_missing"]},
        },
        {"source": text(64)},
    ),
    "PythonInterpreter": closed_with_required(
        {
            "path": text(1024, minimum=1),
            "version": text(32, minimum=1),
            "implementation": text(32),
            "free_threaded": {"type": "boolean"},
        },
        ["path", "version", "free_threaded"],
    ),
    "SkillFileEntry": closed_with_required(
        {
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "size": {"type": "integer", "minimum": 0},
            "sha256": text(64),
            "is_dir": {"type": "boolean"},
        },
        ["path", "size", "is_dir"],
    ),
    "SkillPackage": closed({
        "name": text(128, minimum=1),
        "source": {"type": "string", "enum": ["owner"]},
        "sha256": text(64, minimum=1),
        "files": {"type": "integer", "minimum": 0},
        "bytes": {"type": "integer", "minimum": 0},
        "installed_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
    }),
    "TimeWindow": closed({
        "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        "until": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
    }),
    "ToolCatalogRow": closed_with_required(
        {
            "tool": text(128, minimum=1),
            "source": {"type": "string", "enum": ["builtin", "plugin", "mcp", "custom"]},
            "category": text(64),
            "deferred": {"type": "boolean"},
            "visible": {"type": "boolean"},
        },
        ["tool", "source", "deferred", "visible"],
    ),
}

V13_COLLECTIONS = {'custom_tools': 'owner'}
V13_JOB_KINDS = {}

V13_ACTIONS = (
    V13Action('mcp_servers.list', 'read',
        closed({}),
        closed({
            "items": {"type": "array", "items": {"$ref": "#/$defs/McpServer"}, "maxItems": 64},
            "config_revision": text(128),
        }),
        mcp.HANDLERS['mcp_servers.list'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('mcp_servers.create', 'config',
        closed(
            {"name": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"}, "entry": {"type": "object"}},
            {"expected_config_revision": text(128)},
        ),
        closed({"server": {"$ref": "#/$defs/McpServer"}, "config_revision": text(128)}),
        mcp.HANDLERS['mcp_servers.create'], admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('mcp_servers.delete', 'config',
        closed({"name": text(64, minimum=1)}, {"expected_config_revision": text(128)}),
        closed({"deleted": {"type": "boolean"}, "config_revision": text(128)}),
        mcp.HANDLERS['mcp_servers.delete'], admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('mcp_servers.tools', 'read',
        closed(
            {"name": text(64, minimum=1)},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "connected": {"type": "boolean"},
                "items": {"type": "array", "items": {"$ref": "#/$defs/McpTool"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        mcp.HANDLERS['mcp_servers.tools'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('mcp_servers.refresh', 'control',
        closed({"name": text(64, minimum=1)}),
        closed(
            {
                "name": text(64, minimum=1),
                "connected": {"type": "boolean"},
                "tool_count": {"type": "integer", "minimum": 0},
            },
            {"error_code": text(64)},
        ),
        mcp.HANDLERS['mcp_servers.refresh'], admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('skills_pkg.upload_zip', 'config',
        closed(
            {
                "name": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                "archive_b64": text(67108864, minimum=1),
            },
            {"replace": {"type": "boolean"}, "expected_sha256": text(64)},
        ),
        closed({"skill": {"$ref": "#/$defs/SkillPackage"}}),
        skills.HANDLERS['skills_pkg.upload_zip'], admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('skills_pkg.missing', 'read',
        closed(
            {},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/MissingSkill"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        skills.HANDLERS['skills_pkg.missing'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('skills_pkg.usage', 'read',
        closed(
            {"name": text(128, minimum=1)},
            {"since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"}},
        ),
        closed_with_required(
            {
                "name": text(128, minimum=1),
                "loads": {"type": "integer", "minimum": 0},
                "last_loaded_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
                "window": {"$ref": "#/$defs/TimeWindow"},
                "coverage": {"$ref": "#/$defs/Coverage"},
            },
            ["name", "loads", "window"],
        ),
        skills.HANDLERS['skills_pkg.usage'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('skills_pkg.dirs.create', 'config',
        closed({
            "name": text(128, minimum=1),
            "dir": {"type": "string", "enum": ["references", "templates", "scripts"]},
        }),
        closed({"created": {"type": "boolean"}, "path": text(256, minimum=1)}),
        skills.HANDLERS['skills_pkg.dirs.create'], admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('skills_pkg.files.list', 'read',
        closed(
            {
                "name": text(128, minimum=1),
                "dir": {"type": "string", "enum": ["references", "templates", "scripts"]},
            },
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/SkillFileEntry"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        skills.HANDLERS['skills_pkg.files.list'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('skills_pkg.files.read', 'read',
        closed(
            {
                "name": text(128, minimum=1),
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4096,
                    "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
                },
            },
            {"max_bytes": integer(1048576, minimum=1)},
        ),
        closed({
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "content_b64": text(1398104),
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "size": {"type": "integer", "minimum": 0},
            "truncated": {"type": "boolean"},
        }),
        skills.HANDLERS['skills_pkg.files.read'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('skills_pkg.files.write', 'config',
        closed({
            "name": text(128, minimum=1),
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "content_b64": text(1398104, minimum=1),
            "expected_sha256": text(64, minimum=1),
        }),
        closed({
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "size": {"type": "integer", "minimum": 0},
        }),
        skills.HANDLERS['skills_pkg.files.write'], admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('skills_pkg.files.delete', 'config',
        closed({
            "name": text(128, minimum=1),
            "path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "x-path-rule": "workspace-relative POSIX path; reject absolute, '..' segments, NUL, leading '-', and any resolved target outside the confined root (symlinks resolved before the check)",
            },
            "expected_sha256": text(64, minimum=1),
        }),
        closed({"deleted": {"type": "boolean"}}),
        skills.HANDLERS['skills_pkg.files.delete'], admin=False, idempotency_required=True,
        expected_revision_required=False),
    V13Action('custom_tools.list', 'read',
        closed(
            {},
            {
                "source": {"type": "string", "enum": ["builtin", "plugin", "mcp", "custom"]},
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {"items": {"type": "array", "items": {"$ref": "#/$defs/ToolCatalogRow"}, "maxItems": 100}},
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        custom.HANDLERS['custom_tools.list'], admin=False, idempotency_required=False,
        expected_revision_required=False),
    V13Action('custom_tools.configure', 'config',
        closed(
            {"tool": text(128, minimum=1)},
            {"category": text(64), "deferred": {"type": "boolean"}, "expected_config_revision": text(128)},
        ),
        closed({"row": {"$ref": "#/$defs/ToolCatalogRow"}, "config_revision": text(128)}),
        custom.HANDLERS['custom_tools.configure'], admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('custom_tools.reset', 'config',
        closed({"tool": text(128, minimum=1)}, {"expected_config_revision": text(128)}),
        closed({"row": {"$ref": "#/$defs/ToolCatalogRow"}, "config_revision": text(128)}),
        custom.HANDLERS['custom_tools.reset'], admin=True, idempotency_required=True,
        expected_revision_required=False),
    V13Action('custom_tools.create', 'config',
        closed(
            {
                "name": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                "description": text(1000, minimum=1),
                "language": {"type": "string", "enum": ["python", "shell"]},
                "entry_script": text(200000, minimum=1),
                "input_schema": {"type": "object"},
            },
            {"timeout_seconds": integer(600, minimum=1)},
        ),
        closed({"tool": {"$ref": "#/$defs/CustomTool"}}),
        custom.HANDLERS['custom_tools.create'], admin=False, idempotency_required=True,
        expected_revision_required=False, ready=_custom_ready),
    V13Action('custom_tools.update', 'config',
        closed_with_required(
            {
                "tool_id": v13_identifier_schema(),
                "description": text(1000),
                "entry_script": text(200000),
                "input_schema": {"type": "object"},
                "timeout_seconds": integer(600, minimum=1),
                "expected_sha256": text(64, minimum=1),
            },
            ["tool_id", "expected_sha256"],
        ),
        closed({"tool": {"$ref": "#/$defs/CustomTool"}}),
        custom.HANDLERS['custom_tools.update'], admin=False, idempotency_required=True,
        expected_revision_required=False, ready=_custom_ready),
    V13Action('custom_tools.delete', 'config',
        closed({"tool_id": v13_identifier_schema(), "expected_sha256": text(64, minimum=1)}),
        closed({"deleted": {"type": "boolean"}}),
        custom.HANDLERS['custom_tools.delete'], admin=False, idempotency_required=True,
        expected_revision_required=False, ready=_custom_ready),
    V13Action('custom_tools.test', 'execute',
        closed({"tool_id": v13_identifier_schema(), "args": {"type": "object"}}),
        closed(
            {"ok": {"type": "boolean"}, "duration_ms": {"type": "integer", "minimum": 0}},
            {"result_preview": text(4000), "error_code": text(64)},
        ),
        custom.HANDLERS['custom_tools.test'], admin=False, idempotency_required=True,
        expected_revision_required=False, ready=_custom_ready),
    V13Action('custom_tools.python_detect', 'read',
        closed({}),
        closed({
            "interpreters": {
                "type": "array",
                "items": {"$ref": "#/$defs/PythonInterpreter"},
                "maxItems": 16,
            }
        }),
        custom.HANDLERS['custom_tools.python_detect'], admin=False, idempotency_required=False,
        expected_revision_required=False),
)
