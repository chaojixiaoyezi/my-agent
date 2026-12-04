"""W11平台、知识与治理动作目录；冻结JSON契约静态投影，不执行包或学习内容。"""
from functools import partial
from importlib import import_module

from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action


# LLM: 按静态合同定位处理函数；只在实际调用时导入分片领域模块。
# 函数用途: 将已验证的调用送到本片对应业务实现。
def _handle(module_name, function_name, call):
    return getattr(import_module(module_name), function_name)(call)


# LLM: 业务开关、原身份与可写路径由W0统一复核；本回调没有持久化副作用。
# 函数用途: 声明仅使用已有业务存储的动作可被宿主调用。
def _store_ready(call):
    return call.owner_home is not None


# LLM: 与W0作业口一致，只依赖真实后台写口和任务观察口，不用目录存在假装模型就绪。
# 函数用途: 仅在能够派发并观察原生异步作业时开放回测。
def _backtest_ready(call):
    return (callable(getattr(call.services.background, 'execute', None))
            and call.services.ready('tasks.get'))


# LLM: readiness只做来源路由，不触发网络、模型或持久写入。
# 函数用途: 为静态动作选择合同指定的依赖检查。
def _readiness(action):
    if action == 'skills.backtest':
        return _backtest_ready
    return _store_ready


# LLM: 模型输出必须经原生学习模块的结构化校验，不按自然语言猜测成功。
# 函数用途: 整理异步Skill回测结果。
def _finalize_backtest(text):
    from ..business_spaces.v13_w11_skills_learning import finalize_backtest
    return finalize_backtest(text)


V13_DEFS = {
    "V13ActionAgreement": closed(
        {
            "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "suggested": {"type": "integer", "minimum": 0},
            "reviewed": {"type": "integer", "minimum": 0},
            "agreed": {"type": "integer", "minimum": 0},
            "agreement_rate": {
                "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
            },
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
    "V13AutonomyGrant": closed(
        {
            "grant_id": {"$ref": "#/$defs/Id"},
            "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "subject": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "level": {"type": "string", "enum": ["manual_approval", "shadow", "autonomous"]},
            "expires_at": {"$ref": "#/$defs/Timestamp"},
            "granted_by": text(128, minimum=1),
            "created_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13AutonomyPolicy": closed(
        {
            "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "level": {"type": "string", "enum": ["manual_approval", "shadow", "autonomous"]},
            "updated_by": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13Branding": closed(
        {
            "configured": {"type": "boolean"},
            "product_name": {"anyOf": [text(120, minimum=1), {"type": "null"}]},
            "primary_color": {
                "anyOf": [{"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"}, {"type": "null"}]
            },
            "logo": {"anyOf": [{"$ref": "#/$defs/V13ArtifactRef"}, {"type": "null"}]},
            "logo_url": {"anyOf": [text(512, minimum=1), {"type": "null"}]},
            "revision": {"type": "integer", "minimum": 0},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13BusinessContextRule": closed(
        {
            "rule_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "enabled": {"type": "boolean"},
            "match": {"$ref": "#/$defs/V13ContextMatch"},
            "effect": {"$ref": "#/$defs/V13ContextEffect"},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13ContextEffect": closed(
        {
            "severity_boost": {"type": "integer", "minimum": -2, "maximum": 2},
            "priority_label": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
        }
    ),
    "V13ContextMatch": closed(
        {
            "entity_type": {"type": "string", "enum": ["user", "host", "ip", "domain", "any"]},
            "pattern": text(512, minimum=1),
        },
        {"tags": {"type": "array", "items": text(128, minimum=1), "maxItems": 20}},
    ),
    "V13ContextRef": closed(
        {
            "kind": {"type": "string", "enum": ["alert", "case", "rule"]},
            "id": {"$ref": "#/$defs/Id"},
        }
    ),
    "V13ContextualAction": closed(
        {
            "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "title": text(120, minimum=1),
            "description": text(500),
            "kind": {"type": "string", "enum": ["ai", "script"]},
            "script_id": {"$ref": "#/$defs/NullableId"},
        }
    ),
    "V13ControlMapping": closed(
        {
            "framework": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "control_id": text(64, minimum=1),
            "asset_kind": {"type": "string", "enum": ["rule", "workflow", "script", "skill"]},
            "asset_ref": text(256, minimum=1),
        }
    ),
    "V13ControlStatus": closed(
        {
            "control_id": text(64, minimum=1),
            "title": text(300, minimum=1),
            "family": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
            "status": {"type": "string", "enum": ["met", "partial", "unmet", "unknown"]},
            "evidence_count": {"type": "integer", "minimum": 0},
            "last_collected_at": {"$ref": "#/$defs/Timestamp"},
            "mapped_assets": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13ControlMapping"},
                "maxItems": 200,
            },
        }
    ),
    "V13Conversation": closed(
        {
            "conversation_id": {"$ref": "#/$defs/Id"},
            "thread_id": {"$ref": "#/$defs/Id"},
            "agent_id": {"$ref": "#/$defs/Id"},
            "space_id": {"$ref": "#/$defs/Id"},
            "title": text(200, minimum=1),
            "archived": {"type": "boolean"},
            "context_ref": {"anyOf": [{"$ref": "#/$defs/V13ContextRef"}, {"type": "null"}]},
            "last_message_at": {"$ref": "#/$defs/Timestamp"},
            "revision": {"type": "integer", "minimum": 0},
            "created_at": {"$ref": "#/$defs/Timestamp"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13FieldError": closed(
        {"path": text(256, minimum=1), "code": text(64, minimum=1), "message": text(512)}
    ),
    "V13LearningCandidate": closed(
        {
            "candidate_id": {"$ref": "#/$defs/Id"},
            "kind": {"type": "string", "enum": ["memory", "skill"]},
            "title": text(300, minimum=1),
            "summary": text(4000),
            "status": {"type": "string", "enum": ["pending", "previewed", "confirmed", "rejected"]},
            "source_thread_id": {"$ref": "#/$defs/NullableId"},
            "created_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13ManagementAction": closed(
        {
            "name": text(64, minimum=1),
            "available": {"type": "boolean"},
            "unavailable_reason": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
        }
    ),
    "V13OnboardingStep": closed(
        {
            "step": {
                "type": "string",
                "enum": [
                    "llm_configured",
                    "connector_added",
                    "space_created",
                    "sample_data_loaded",
                    "first_rule_enabled",
                    "branding_set",
                ],
            },
            "done": {"type": "boolean"},
        }
    ),
    "V13PackageContents": closed(
        {
            "skills": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13PackageEntry"},
                "maxItems": 500,
            },
            "workflows": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13PackageEntry"},
                "maxItems": 500,
            },
            "scripts": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13PackageEntry"},
                "maxItems": 500,
            },
            "detection_rules": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13PackageEntry"},
                "maxItems": 1000,
            },
            "compliance_mappings": {
                "type": "array",
                "items": {"$ref": "#/$defs/V13ControlMapping"},
                "maxItems": 2000,
            },
        }
    ),
    "V13PackageEntry": closed(
        {"ref": text(256, minimum=1), "name": text(200, minimum=1), "summary": text(2000)}
    ),
    "V13PackageIndexItem": closed(
        {
            "package_id": {"$ref": "#/$defs/Id"},
            "title": text(200, minimum=1),
            "summary": text(4096),
            "kind": {"type": "string", "enum": ["capability_pack", "plugin"]},
            "versions": {"type": "array", "items": text(64, minimum=1), "maxItems": 100},
            "latest_version": text(64, minimum=1),
            "compliance_frameworks": {
                "type": "array",
                "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                "maxItems": 20,
            },
            "installed_version": {"anyOf": [text(64, minimum=1), {"type": "null"}]},
        }
    ),
    "V13PluginView": closed(
        {
            "plugin_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "version": text(64, minimum=1),
            "enabled": {"type": "boolean"},
            "installation_revision": {"type": "integer", "minimum": 0},
            "installation_ref": {"anyOf": [text(256, minimum=1), {"type": "null"}]},
            "activation_id": {"$ref": "#/$defs/NullableId"},
            "has_config_schema": {"type": "boolean"},
            "category": {"type": "string", "enum": ["channel", "intel", "response", "other"]},
        }
    ),
    "V13PreviewSample": closed(
        {
            "alert_id": {"$ref": "#/$defs/Id"},
            "entity": text(512, minimum=1),
            "before_severity": text(16, minimum=1),
            "after_severity": text(16, minimum=1),
        }
    ),
    "V13ShadowClass": closed(
        {
            "alert_class": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
            "shadow": {"type": "boolean"},
            "updated_at": {"$ref": "#/$defs/Timestamp"},
        }
    ),
    "V13SkillResource": closed(
        {
            "path": text(256, minimum=1),
            "size_bytes": {"type": "integer", "minimum": 0},
            "text": {"anyOf": [text(65536), {"type": "null"}]},
        }
    ),
    "V13SkillView": closed(
        {
            "skill_id": {"$ref": "#/$defs/Id"},
            "name": text(200, minimum=1),
            "description": text(4000),
            "layer": {"type": "string", "enum": ["workspace", "user", "builtin", "learned"]},
            "enabled": {"type": "boolean"},
            "version_ref": text(64, minimum=1),
            "tags": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
            "resources": {"type": "array", "items": text(256, minimum=1), "maxItems": 200},
        }
    ),
}

V13_COLLECTIONS = {'monitor_rules': 'owner',
 'soc_alerts': 'owner',
 'soc_cases': 'owner',
 'soc_feedback': 'owner',
 'compliance_evidence': 'owner',
 'conversations': 'owner',
 'onboarding': 'owner',
 'branding': 'owner',
 'autonomy_policies': 'owner',
 'autonomy_grants': 'owner',
 'business_context_rules': 'owner'}

V13_JOB_KINDS = {'skill_backtest': {'result_schema': closed(
    {
        "skill_id": {"$ref": "#/$defs/Id"},
        "cases_run": {"type": "integer", "minimum": 0},
        "passed": {"type": "integer", "minimum": 0},
        "failed": {"type": "integer", "minimum": 0},
        "findings": {"type": "array", "items": text(1000), "maxItems": 50},
    }
), 'finalize': _finalize_backtest}}

_ACTION_CONTRACTS = ({'action': 'packages.inspect',
  'effect': 'read',
  'params_schema': closed({"package_id": {"$ref": "#/$defs/Id"}}, {"version": text(64, minimum=1)}),
  'result_schema': closed(
      {
          "package_id": {"$ref": "#/$defs/Id"},
          "version": text(64, minimum=1),
          "installed": {"type": "boolean"},
          "manifest": {"$ref": "#/$defs/JsonObject"},
          "contents": {"$ref": "#/$defs/V13PackageContents"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_packages.py::inspect(call) -> dict'},
 {'action': 'packages.uninstall',
  'effect': 'config',
  'params_schema': closed({"package_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed(
      {
          "package_id": {"$ref": "#/$defs/Id"},
          "uninstalled": {"type": "boolean"},
          "detached_spaces": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 100},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_packages.py::uninstall(call) -> dict'},
 {'action': 'compliance.status',
  'effect': 'read',
  'params_schema': closed(
      {"framework": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}},
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed(
      {
          "framework": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "controls": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13ControlStatus"},
              "maxItems": 2000,
          },
          "summary": closed(
              {
                  "met": {"type": "integer", "minimum": 0},
                  "partial": {"type": "integer", "minimum": 0},
                  "unmet": {"type": "integer", "minimum": 0},
                  "unknown": {"type": "integer", "minimum": 0},
              }
          ),
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_packages.py::compliance_status(call) -> dict'},
 {'action': 'compliance.collect',
  'effect': 'execute',
  'params_schema': closed(
      {"framework": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}},
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed(
      {
          "framework": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "collected": {"type": "integer", "minimum": 0},
          "controls_updated": {"type": "integer", "minimum": 0},
          "collected_at": {"$ref": "#/$defs/Timestamp"},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_packages.py::compliance_collect(call) -> dict'},
 {'action': 'compliance.export',
  'effect': 'execute',
  'params_schema': closed(
      {
          "framework": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "format": {"type": "string", "enum": ["json", "csv", "html"]},
      },
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed(
      {
          "export": closed(
              {
                  "artifact_id": {"$ref": "#/$defs/Id"},
                  "version_ref": {"$ref": "#/$defs/Id"},
                  "name": text(256, minimum=1),
                  "mime_type": text(128, minimum=1),
                  "size_bytes": {"type": "integer", "minimum": 0},
                  "content_sha256": text(64, minimum=1),
                  "format": {"type": "string", "enum": ["json", "csv", "html"]},
              }
          )
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_packages.py::compliance_export(call) -> dict'},
 {'action': 'plugins.catalog',
  'effect': 'read',
  'params_schema': closed({}),
  'result_schema': closed(
      {
          "plugins": {"type": "array", "items": {"$ref": "#/$defs/V13PluginView"}, "maxItems": 500},
          "installable": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13PackageIndexItem"},
              "maxItems": 100,
          },
          "management_actions": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13ManagementAction"},
              "maxItems": 20,
          },
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::catalog(call) -> dict'},
 {'action': 'plugins.list',
  'effect': 'read',
  'params_schema': closed({}, {"space_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed(
      {"items": {"type": "array", "items": {"$ref": "#/$defs/V13PluginView"}, "maxItems": 500}}
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::list_plugins(call) -> dict'},
 {'action': 'plugins.enable',
  'effect': 'control',
  'params_schema': closed({"plugin_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed({"plugin": {"$ref": "#/$defs/V13PluginView"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::enable(call) -> dict'},
 {'action': 'plugins.disable',
  'effect': 'control',
  'params_schema': closed({"plugin_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed({"plugin": {"$ref": "#/$defs/V13PluginView"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::disable(call) -> dict'},
 {'action': 'plugins.config.get',
  'effect': 'read',
  'params_schema': closed({"plugin_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed(
      {
          "plugin_id": {"$ref": "#/$defs/Id"},
          "config_schema": {"$ref": "#/$defs/JsonObject"},
          "values": {"$ref": "#/$defs/JsonObject"},
          "secret_fields": {"type": "array", "items": text(128, minimum=1), "maxItems": 100},
          "revision": {"type": "integer", "minimum": 0},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::config_get(call) -> dict'},
 {'action': 'plugins.config.update',
  'effect': 'config',
  'params_schema': closed({"plugin_id": {"$ref": "#/$defs/Id"}, "values": {"$ref": "#/$defs/JsonObject"}}),
  'result_schema': closed(
      {
          "plugin_id": {"$ref": "#/$defs/Id"},
          "values": {"$ref": "#/$defs/JsonObject"},
          "revision": {"type": "integer", "minimum": 0},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': True,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::config_update(call) -> dict'},
 {'action': 'plugins.test_connection',
  'effect': 'execute',
  'params_schema': closed({"plugin_id": {"$ref": "#/$defs/Id"}}, {"target": text(256, minimum=1)}),
  'result_schema': closed(
      {
          "plugin_id": {"$ref": "#/$defs/Id"},
          "ok": {"type": "boolean"},
          "latency_ms": {"anyOf": [{"type": "number"}, {"type": "null"}]},
          "error_code": {"anyOf": [text(128, minimum=1), {"type": "null"}]},
          "detail": {"anyOf": [text(1000), {"type": "null"}]},
          "tested_at": {"$ref": "#/$defs/Timestamp"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_plugins.py::test_connection(call) -> dict'},
 {'action': 'skills.list',
  'effect': 'read',
  'params_schema': closed(
      {},
      {
          "space_id": {"$ref": "#/$defs/Id"},
          "layer": {"type": "string", "enum": ["workspace", "user", "builtin", "learned"]},
          "enabled": {"type": "boolean"},
          "query": text(256, minimum=1),
          "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
          "cursor": {"$ref": "#/$defs/Cursor"},
      },
  ),
  'result_schema': closed(
      {
          "items": {"type": "array", "items": {"$ref": "#/$defs/V13SkillView"}, "maxItems": 100},
          "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::list_skills(call) -> dict'},
 {'action': 'skills.get',
  'effect': 'read',
  'params_schema': closed({"skill_id": {"$ref": "#/$defs/Id"}}, {"space_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed(
      {
          "skill": {"$ref": "#/$defs/V13SkillView"},
          "body_markdown": text(200000),
          "resources": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13SkillResource"},
              "maxItems": 200,
          },
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::get_skill(call) -> dict'},
 {'action': 'skills.validate',
  'effect': 'read',
  'params_schema': closed({"body_markdown": text(200000)}, {"skill_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed(
      {
          "valid": {"type": "boolean"},
          "errors": {"type": "array", "items": {"$ref": "#/$defs/V13FieldError"}, "maxItems": 100},
          "warnings": {"type": "array", "items": text(500), "maxItems": 50},
          "descriptor": {"anyOf": [{"$ref": "#/$defs/JsonObject"}, {"type": "null"}]},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::validate(call) -> dict'},
 {'action': 'skills.create',
  'effect': 'config',
  'params_schema': closed(
      {"skill_id": {"$ref": "#/$defs/Id"}, "body_markdown": text(200000)},
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed({"skill": {"$ref": "#/$defs/V13SkillView"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::create_skill(call) -> dict'},
 {'action': 'skills.update',
  'effect': 'config',
  'params_schema': closed(
      {
          "skill_id": {"$ref": "#/$defs/Id"},
          "body_markdown": text(200000),
          "expected_version_ref": text(64, minimum=1),
      }
  ),
  'result_schema': closed({"skill": {"$ref": "#/$defs/V13SkillView"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::update_skill(call) -> dict'},
 {'action': 'skills.activate',
  'effect': 'control',
  'params_schema': closed(
      {"skill_id": {"$ref": "#/$defs/Id"}}, {"expected_version_ref": text(64, minimum=1)}
  ),
  'result_schema': closed({"skill": {"$ref": "#/$defs/V13SkillView"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::activate(call) -> dict'},
 {'action': 'skills.retire',
  'effect': 'control',
  'params_schema': closed(
      {"skill_id": {"$ref": "#/$defs/Id"}}, {"expected_version_ref": text(64, minimum=1)}
  ),
  'result_schema': closed({"skill": {"$ref": "#/$defs/V13SkillView"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::retire(call) -> dict'},
 {'action': 'skills.backtest',
  'effect': 'execute',
  'params_schema': closed(
      {"skill_id": {"$ref": "#/$defs/Id"}},
      {
          "space_id": {"$ref": "#/$defs/Id"},
          "cases": {"type": "array", "items": {"$ref": "#/$defs/JsonObject"}, "maxItems": 20},
      },
  ),
  'result_schema': closed({"job_id": {"$ref": "#/$defs/Id"}}),
  'accepted_result_schema': closed(
      {
          "state": {"const": "accepted"},
          "operation_id": {"$ref": "#/$defs/Id"},
          "job_id": {"$ref": "#/$defs/Id"},
          "task_id": {"$ref": "#/$defs/Id"},
      }
  ),
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::backtest(call) -> '
             'DomainResult(202)'},
 {'action': 'learning.candidates.list',
  'effect': 'read',
  'params_schema': closed(
      {},
      {
          "space_id": {"$ref": "#/$defs/Id"},
          "status": {"type": "string", "enum": ["pending", "previewed", "confirmed", "rejected"]},
          "kind": {"type": "string", "enum": ["memory", "skill"]},
          "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
          "cursor": {"$ref": "#/$defs/Cursor"},
      },
  ),
  'result_schema': closed(
      {
          "items": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13LearningCandidate"},
              "maxItems": 100,
          },
          "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::candidates_list(call) -> '
             'dict'},
 {'action': 'learning.candidates.preview',
  'effect': 'control',
  'params_schema': closed({"candidate_id": {"$ref": "#/$defs/Id"}}, {"space_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed(
      {
          "preview_id": text(128, minimum=1),
          "candidate": {"$ref": "#/$defs/V13LearningCandidate"},
          "full_preview": text(200000),
          "target": {"$ref": "#/$defs/JsonObject"},
          "version_ref": text(128, minimum=1),
          "expires_at": {"$ref": "#/$defs/Timestamp"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::candidates_preview(call) -> '
             'dict'},
 {'action': 'learning.candidates.confirm',
  'effect': 'control',
  'params_schema': closed(
      {"preview_id": text(128, minimum=1), "expected_version_ref": text(128, minimum=1)},
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed(
      {
          "candidate": {"$ref": "#/$defs/V13LearningCandidate"},
          "receipt": {"$ref": "#/$defs/JsonObject"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::candidates_confirm(call) -> '
             'dict'},
 {'action': 'learning.candidates.reject',
  'effect': 'control',
  'params_schema': closed({"preview_id": text(128, minimum=1)}, {"space_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed({"candidate": {"$ref": "#/$defs/V13LearningCandidate"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_skills_learning.py::candidates_reject(call) -> '
             'dict'},
 {'action': 'conversations.list',
  'effect': 'read',
  'params_schema': closed(
      {},
      {
          "space_id": {"$ref": "#/$defs/Id"},
          "archived": {"type": "boolean"},
          "query": text(200, minimum=1),
          "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
          "cursor": {"$ref": "#/$defs/Cursor"},
      },
  ),
  'result_schema': closed(
      {
          "items": {"type": "array", "items": {"$ref": "#/$defs/V13Conversation"}, "maxItems": 100},
          "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::list_conversations(call) -> '
             'dict'},
 {'action': 'conversations.create',
  'effect': 'config',
  'params_schema': closed(
      {"space_id": {"$ref": "#/$defs/Id"}},
      {"title": text(200, minimum=1), "context_ref": {"$ref": "#/$defs/V13ContextRef"}},
  ),
  'result_schema': closed({"conversation": {"$ref": "#/$defs/V13Conversation"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::create_conversation(call) -> '
             'dict'},
 {'action': 'conversations.get',
  'effect': 'read',
  'params_schema': closed(
      {"conversation_id": {"$ref": "#/$defs/Id"}},
      {
          "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
          "cursor": {"$ref": "#/$defs/Cursor"},
      },
  ),
  'result_schema': closed(
      {
          "conversation": {"$ref": "#/$defs/V13Conversation"},
          "messages": {"type": "array", "items": {"$ref": "#/$defs/MessageView"}, "maxItems": 100},
          "next_cursor": {"anyOf": [{"$ref": "#/$defs/Cursor"}, {"type": "null"}]},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::get_conversation(call) -> dict'},
 {'action': 'conversations.archive',
  'effect': 'config',
  'params_schema': closed({"conversation_id": {"$ref": "#/$defs/Id"}}, {"archived": {"type": "boolean"}}),
  'result_schema': closed({"conversation": {"$ref": "#/$defs/V13Conversation"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': True,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::archive_conversation(call) -> '
             'dict'},
 {'action': 'copilot.explain',
  'effect': 'execute',
  'params_schema': closed(
      {"context_ref": {"$ref": "#/$defs/V13ContextRef"}},
      {
          "question": text(4000),
          "conversation_id": {"$ref": "#/$defs/Id"},
          "space_id": {"$ref": "#/$defs/Id"},
      },
  ),
  'result_schema': closed({"conversation_id": {"$ref": "#/$defs/Id"}, "task_id": {"$ref": "#/$defs/Id"}}),
  'accepted_result_schema': closed(
      {
          "state": {"const": "accepted"},
          "operation_id": {"$ref": "#/$defs/Id"},
          "conversation_id": {"$ref": "#/$defs/Id"},
          "task_id": {"$ref": "#/$defs/Id"},
          "thread_id": {"$ref": "#/$defs/Id"},
      }
  ),
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::explain(call) -> '
             'DomainResult(202)'},
 {'action': 'copilot.contextual_action',
  'effect': 'execute',
  'params_schema': closed(
      {
          "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "context_ref": {"$ref": "#/$defs/V13ContextRef"},
      },
      {
          "conversation_id": {"$ref": "#/$defs/Id"},
          "instruction": text(4000),
          "space_id": {"$ref": "#/$defs/Id"},
      },
  ),
  'result_schema': closed({"conversation_id": {"$ref": "#/$defs/Id"}, "task_id": {"$ref": "#/$defs/Id"}}),
  'accepted_result_schema': closed(
      {
          "state": {"const": "accepted"},
          "operation_id": {"$ref": "#/$defs/Id"},
          "conversation_id": {"$ref": "#/$defs/Id"},
          "task_id": {"$ref": "#/$defs/Id"},
          "thread_id": {"$ref": "#/$defs/Id"},
      }
  ),
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::contextual_action(call) -> '
             'DomainResult(202)'},
 {'action': 'copilot.contextual_actions.list',
  'effect': 'read',
  'params_schema': closed(
      {"context_kind": {"type": "string", "enum": ["alert", "case", "rule"]}},
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed(
      {"items": {"type": "array", "items": {"$ref": "#/$defs/V13ContextualAction"}, "maxItems": 100}}
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_conversations.py::contextual_actions(call) -> '
             'dict'},
 {'action': 'onboarding.status',
  'effect': 'read',
  'params_schema': closed({}),
  'result_schema': closed(
      {
          "completed_steps": {"type": "array", "items": text(64, minimum=1), "maxItems": 10},
          "steps": {"type": "array", "items": {"$ref": "#/$defs/V13OnboardingStep"}, "maxItems": 10},
          "has_connectors": {"type": "boolean"},
          "has_llm": {"type": "boolean"},
          "sample_data_loaded": {"type": "boolean"},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_onboarding.py::status(call) -> dict'},
 {'action': 'branding.get',
  'effect': 'read',
  'params_schema': closed({}),
  'result_schema': closed({"branding": {"$ref": "#/$defs/V13Branding"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_onboarding.py::branding_get(call) -> dict'},
 {'action': 'branding.update',
  'effect': 'config',
  'params_schema': closed(
      {},
      {
          "product_name": text(120, minimum=1),
          "primary_color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
          "logo_artifact_id": {"$ref": "#/$defs/Id"},
          "logo_version_ref": {"$ref": "#/$defs/Id"},
      },
  ),
  'result_schema': closed({"branding": {"$ref": "#/$defs/V13Branding"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': True,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_onboarding.py::branding_update(call) -> dict'},
 {'action': 'autonomy_policy.list',
  'effect': 'read',
  'params_schema': closed({}),
  'result_schema': closed(
      {
          "policies": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13AutonomyPolicy"},
              "maxItems": 200,
          },
          "default_level": {"type": "string", "enum": ["manual_approval", "shadow", "autonomous"]},
          "enforcement": {"const": "advisory"},
          "revision": {"type": "integer", "minimum": 0},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::list_policies(call) -> dict'},
 {'action': 'autonomy_policy.update',
  'effect': 'config',
  'params_schema': closed(
      {
          "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "level": {"type": "string", "enum": ["manual_approval", "shadow", "autonomous"]},
      }
  ),
  'result_schema': closed(
      {"policy": {"$ref": "#/$defs/V13AutonomyPolicy"}, "revision": {"type": "integer", "minimum": 0}}
  ),
  'accepted_result_schema': None,
  'admin_required': True,
  'idempotency_required': True,
  'expected_revision_required': True,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::update_policy(call) -> dict'},
 {'action': 'autonomy_policy.reset',
  'effect': 'config',
  'params_schema': closed({"action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}}),
  'result_schema': closed(
      {
          "action": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "level": {"type": "string", "enum": ["manual_approval", "shadow", "autonomous"]},
          "revision": {"type": "integer", "minimum": 0},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': True,
  'idempotency_required': True,
  'expected_revision_required': True,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::reset_policy(call) -> dict'},
 {'action': 'autonomy_policy.shadow_mode.get',
  'effect': 'read',
  'params_schema': closed({}),
  'result_schema': closed(
      {
          "classes": {"type": "array", "items": {"$ref": "#/$defs/V13ShadowClass"}, "maxItems": 200},
          "revision": {"type": "integer", "minimum": 0},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::shadow_get(call) -> dict'},
 {'action': 'autonomy_policy.shadow_mode.set',
  'effect': 'config',
  'params_schema': closed(
      {
          "alert_class": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
          "shadow": {"type": "boolean"},
      }
  ),
  'result_schema': closed(
      {"class": {"$ref": "#/$defs/V13ShadowClass"}, "revision": {"type": "integer", "minimum": 0}}
  ),
  'accepted_result_schema': None,
  'admin_required': True,
  'idempotency_required': True,
  'expected_revision_required': True,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::shadow_set(call) -> dict'},
 {'action': 'autonomy_policy.grants.list',
  'effect': 'read',
  'params_schema': closed({}, {"include_expired": {"type": "boolean"}}),
  'result_schema': closed(
      {"items": {"type": "array", "items": {"$ref": "#/$defs/V13AutonomyGrant"}, "maxItems": 500}}
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::grants_list(call) -> dict'},
 {'action': 'autonomy_policy.grants.create',
  'effect': 'config',
  'params_schema': {'type': 'object',
                    'properties': {'action': {'type': 'string', 'pattern': '^[a-z][a-z0-9_]{0,31}$'},
                                   'subject': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                                   'level': {'type': 'string',
                                             'enum': ['manual_approval', 'shadow', 'autonomous']},
                                   'expires_in_hours': {'type': 'integer', 'minimum': 1, 'maximum': 720}},
                    'required': ['action', 'level'],
                    'additionalProperties': False},
  'result_schema': closed({"grant": {"$ref": "#/$defs/V13AutonomyGrant"}}),
  'accepted_result_schema': None,
  'admin_required': True,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::grants_create(call) -> dict'},
 {'action': 'autonomy_policy.grants.revoke',
  'effect': 'config',
  'params_schema': closed({"grant_id": {"$ref": "#/$defs/Id"}}),
  'result_schema': closed({"grant_id": {"$ref": "#/$defs/Id"}, "revoked": {"type": "boolean"}}),
  'accepted_result_schema': None,
  'admin_required': True,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::grants_revoke(call) -> dict'},
 {'action': 'autonomy_policy.agreement',
  'effect': 'read',
  'params_schema': closed(
      {"window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"}},
      {"space_id": {"$ref": "#/$defs/Id"}},
  ),
  'result_schema': closed(
      {
          "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
          "ai_suggestions": {"type": "integer", "minimum": 0},
          "human_reviewed": {"type": "integer", "minimum": 0},
          "agreed": {"type": "integer", "minimum": 0},
          "agreement_rate": {
              "anyOf": [{"type": "number", "minimum": 0.0, "maximum": 1.0}, {"type": "null"}]
          },
          "by_action": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13ActionAgreement"},
              "maxItems": 200,
          },
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::agreement(call) -> dict'},
 {'action': 'business_context.rules.list',
  'effect': 'read',
  'params_schema': closed({}, {"enabled": {"type": "boolean"}}),
  'result_schema': closed(
      {
          "items": {
              "type": "array",
              "items": {"$ref": "#/$defs/V13BusinessContextRule"},
              "maxItems": 500,
          }
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::rules_list(call) -> dict'},
 {'action': 'business_context.rules.create',
  'effect': 'config',
  'params_schema': closed(
      {
          "name": text(200, minimum=1),
          "match": {"$ref": "#/$defs/V13ContextMatch"},
          "effect": {"$ref": "#/$defs/V13ContextEffect"},
      },
      {"enabled": {"type": "boolean"}},
  ),
  'result_schema': closed({"rule": {"$ref": "#/$defs/V13BusinessContextRule"}}),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': True,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::rules_create(call) -> dict'},
 {'action': 'business_context.rules.preview',
  'effect': 'read',
  'params_schema': closed(
      {},
      {
          "rule_id": {"$ref": "#/$defs/Id"},
          "rule": closed(
              {
                  "match": {"$ref": "#/$defs/V13ContextMatch"},
                  "effect": {"$ref": "#/$defs/V13ContextEffect"},
              }
          ),
          "space_id": {"$ref": "#/$defs/Id"},
          "window": {"type": "string", "pattern": "^[1-9][0-9]{0,3}[mhd]$"},
      },
  ),
  'result_schema': closed(
      {
          "matched_alerts": {"type": "integer", "minimum": 0},
          "affected_entities": {"type": "integer", "minimum": 0},
          "severity_changes": {"$ref": "#/$defs/JsonObject"},
          "sample": {"type": "array", "items": {"$ref": "#/$defs/V13PreviewSample"}, "maxItems": 50},
          "coverage": {"$ref": "#/$defs/Coverage"},
      }
  ),
  'accepted_result_schema': None,
  'admin_required': False,
  'idempotency_required': False,
  'expected_revision_required': False,
  'aliases': [],
  'handler': 'agent_py_agent/agent/business_spaces/v13_w11_autonomy.py::rules_preview(call) -> dict'})

# LLM: 构建记录只来自冻结合同；别名、Schema及权限位与来源一一对应。
# 函数用途: 为W0生成本片静态动作注册表。
def _actions():
    result = []
    for item in _ACTION_CONTRACTS:
        file_name, signature = item['handler'].split('::')
        function_name = signature.split('(', 1)[0]
        module_name = file_name.removesuffix('.py').replace('/', '.')
        result.append(V13Action(
            name=item['action'], effect=item['effect'],
            params_schema=item['params_schema'], result_schema=item['result_schema'],
            accepted_result_schema=item['accepted_result_schema'],
            handler=partial(_handle, module_name, function_name),
            ready=_readiness(item['action']),
            admin=item['admin_required'], idempotency_required=item['idempotency_required'],
            expected_revision_required=item['expected_revision_required'], aliases=tuple(item['aliases']),
        ))
    return tuple(result)


V13_ACTIONS = _actions()
