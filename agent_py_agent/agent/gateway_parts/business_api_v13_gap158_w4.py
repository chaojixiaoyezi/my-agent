"""W4 原生动作的闭合 DTO；身份、幂等键与权限继续由 V13 运输层核验。"""
from __future__ import annotations

from ..business_spaces import gap158_w4_agent_prompts as prompts
from ..business_spaces import gap158_w4_visibility as visibility
from ..plugin_host.schemas import closed, text
from .business_api_v13_contracts import V13Action, v13_identifier_schema

V13_DEFS = {
    "AgentVisibility": closed(
        {
            "key": text(64, minimum=1),
            "visible": {"type": "boolean"},
            "source": {"type": "string", "enum": ["builtin", "user"]},
        },
        {"sha256": text(64)},
    ),
    "ItemVisibility": closed(
        {
            "kind": {"type": "string", "enum": ["tool", "plugin"]},
            "id": text(128, minimum=1),
            "visible": {"type": "boolean"},
        },
        {"source": text(64)},
    ),
    "SkillVisibility": closed(
        {"name": text(128, minimum=1), "visible": {"type": "boolean"}}, {"source": text(64)}
    ),
    "AgentPrompt": closed(
        {
            "role": text(64, minimum=1),
            "prompt": text(20000),
            "wrapup": text(8000),
            "source": {"type": "string", "enum": ["builtin", "user"]},
        },
        {"sha256": text(64), "layer_path": text(512)},
    ),
    "AgentPromptVersion": closed(
        {
            "version": {"type": "integer", "minimum": 0},
            "sha256": text(64, minimum=1),
            "at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "kind": {"type": "string", "enum": ["set", "reset", "wrapup", "trigger"]},
        },
        {"prompt_preview": text(500)},
    ),
    "PromptVariable": closed({"name": text(64, minimum=1), "description": text(256)}),
    "PromptTrigger": closed({
        "trigger_id": v13_identifier_schema(),
        "role": text(64, minimum=1),
        "kind": {"type": "string", "enum": ["use_when", "do_not_use_when"]},
        "text": text(500, minimum=1),
    }),
}

V13_COLLECTIONS = {'agent_prompt_history': 'owner'}

_PARAMS = {'visibility.agent.get': closed({}, {"key": text(64)}),
 'visibility.agent.set': closed(
     {"key": text(64, minimum=1), "visible": {"type": "boolean"}}, {"expected_sha256": text(64)}
 ),
 'visibility.item.get': closed(
     {"kind": {"type": "string", "enum": ["tool", "plugin"]}},
     {
         "id": text(128),
         "cursor": {"$ref": "#/$defs/Cursor"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
     },
 ),
 'visibility.item.toggle': closed({
     "kind": {"type": "string", "enum": ["tool", "plugin"]},
     "id": text(128, minimum=1),
     "visible": {"type": "boolean"},
 }),
 'visibility.skill.get': closed(
     {},
     {
         "name": text(128),
         "cursor": {"$ref": "#/$defs/Cursor"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
     },
 ),
 'visibility.skill.toggle': closed({"name": text(128, minimum=1), "visible": {"type": "boolean"}}),
 'agent_prompts.get': closed({"role": text(64, minimum=1)}),
 'agent_prompts.set': closed({
     "role": text(64, minimum=1),
     "prompt": text(20000, minimum=1),
     "expected_sha256": text(64, minimum=1),
 }),
 'agent_prompts.reset': closed({"role": text(64, minimum=1), "expected_sha256": text(64, minimum=1)}),
 'agent_prompts.history': closed(
     {"role": text(64, minimum=1)},
     {
         "cursor": {"$ref": "#/$defs/Cursor"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
     },
 ),
 'agent_prompts.variables': closed({}, {"role": text(64)}),
 'agent_prompts.preview': closed({"role": text(64, minimum=1)}, {"prompt": text(20000), "wrapup": text(8000)}),
 'agent_prompts.wrapup.get': closed({"role": text(64, minimum=1)}),
 'agent_prompts.wrapup.set': closed({
     "role": text(64, minimum=1),
     "wrapup": text(8000, minimum=1),
     "expected_sha256": text(64, minimum=1),
 }),
 'agent_prompts.triggers.list': closed({"role": text(64, minimum=1)}),
 'agent_prompts.triggers.create': closed({
     "role": text(64, minimum=1),
     "kind": {"type": "string", "enum": ["use_when", "do_not_use_when"]},
     "text": text(500, minimum=1),
     "expected_sha256": text(64, minimum=1),
 }),
 'agent_prompts.triggers.update': closed({
     "role": text(64, minimum=1),
     "trigger_id": v13_identifier_schema(),
     "text": text(500, minimum=1),
     "expected_sha256": text(64, minimum=1),
 }),
 'agent_prompts.triggers.delete': closed({
     "role": text(64, minimum=1),
     "trigger_id": v13_identifier_schema(),
     "expected_sha256": text(64, minimum=1),
 })}

_RESULTS = {'visibility.agent.get': closed(
    {"items": {"type": "array", "items": {"$ref": "#/$defs/AgentVisibility"}, "maxItems": 100}}
),
 'visibility.agent.set': closed({"item": {"$ref": "#/$defs/AgentVisibility"}}),
 'visibility.item.get': closed(
     {"items": {"type": "array", "items": {"$ref": "#/$defs/ItemVisibility"}, "maxItems": 100}},
     {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
 ),
 'visibility.item.toggle': closed({"item": {"$ref": "#/$defs/ItemVisibility"}}),
 'visibility.skill.get': closed(
     {"items": {"type": "array", "items": {"$ref": "#/$defs/SkillVisibility"}, "maxItems": 100}},
     {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
 ),
 'visibility.skill.toggle': closed({"item": {"$ref": "#/$defs/SkillVisibility"}}),
 'agent_prompts.get': closed({"prompt": {"$ref": "#/$defs/AgentPrompt"}}),
 'agent_prompts.set': closed({"prompt": {"$ref": "#/$defs/AgentPrompt"}}),
 'agent_prompts.reset': closed({"prompt": {"$ref": "#/$defs/AgentPrompt"}}),
 'agent_prompts.history': closed(
     {"items": {"type": "array", "items": {"$ref": "#/$defs/AgentPromptVersion"}, "maxItems": 100}},
     {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
 ),
 'agent_prompts.variables': closed({
     "variables": {"type": "array", "items": {"$ref": "#/$defs/PromptVariable"}, "maxItems": 64},
     "editable_fields": {"type": "array", "items": text(64, minimum=1), "maxItems": 8},
 }),
 'agent_prompts.preview': closed({
     "role": text(64, minimum=1),
     "rendered_detail": text(60000),
     "effective_source": {"type": "string", "enum": ["builtin", "user"]},
     "warnings": {"type": "array", "items": text(256), "maxItems": 16},
 }),
 'agent_prompts.wrapup.get': closed(
     {
         "role": text(64, minimum=1),
         "wrapup": text(8000),
         "source": {"type": "string", "enum": ["builtin", "user"]},
     },
     {"sha256": text(64)},
 ),
 'agent_prompts.wrapup.set': closed(
     {
         "role": text(64, minimum=1),
         "wrapup": text(8000),
         "source": {"type": "string", "enum": ["builtin", "user"]},
     },
     {"sha256": text(64)},
 ),
 'agent_prompts.triggers.list': closed(
     {"items": {"type": "array", "items": {"$ref": "#/$defs/PromptTrigger"}, "maxItems": 64}},
     {"sha256": text(64)},
 ),
 'agent_prompts.triggers.create': closed({"trigger": {"$ref": "#/$defs/PromptTrigger"}, "sha256": text(64, minimum=1)}),
 'agent_prompts.triggers.update': closed({"trigger": {"$ref": "#/$defs/PromptTrigger"}, "sha256": text(64, minimum=1)}),
 'agent_prompts.triggers.delete': closed({"deleted": {"type": "boolean"}, "sha256": text(64, minimum=1)})}

V13_ACTIONS = (
    V13Action('visibility.agent.get', 'read', _PARAMS['visibility.agent.get'], _RESULTS['visibility.agent.get'],
              prompts.visibility_agent_get, idempotency_required=False),
    V13Action('visibility.agent.set', 'config', _PARAMS['visibility.agent.set'], _RESULTS['visibility.agent.set'],
              prompts.visibility_agent_set, idempotency_required=True),
    V13Action('visibility.item.get', 'read', _PARAMS['visibility.item.get'], _RESULTS['visibility.item.get'],
              visibility.visibility_item_get, idempotency_required=False),
    V13Action('visibility.item.toggle', 'config', _PARAMS['visibility.item.toggle'], _RESULTS['visibility.item.toggle'],
              visibility.visibility_item_toggle, idempotency_required=True),
    V13Action('visibility.skill.get', 'read', _PARAMS['visibility.skill.get'], _RESULTS['visibility.skill.get'],
              visibility.visibility_skill_get, idempotency_required=False),
    V13Action('visibility.skill.toggle', 'config', _PARAMS['visibility.skill.toggle'], _RESULTS['visibility.skill.toggle'],
              visibility.visibility_skill_toggle, idempotency_required=True),
    V13Action('agent_prompts.get', 'read', _PARAMS['agent_prompts.get'], _RESULTS['agent_prompts.get'],
              prompts.agent_prompts_get, idempotency_required=False),
    V13Action('agent_prompts.set', 'config', _PARAMS['agent_prompts.set'], _RESULTS['agent_prompts.set'],
              prompts.agent_prompts_set, idempotency_required=True),
    V13Action('agent_prompts.reset', 'config', _PARAMS['agent_prompts.reset'], _RESULTS['agent_prompts.reset'],
              prompts.agent_prompts_reset, idempotency_required=True),
    V13Action('agent_prompts.history', 'read', _PARAMS['agent_prompts.history'], _RESULTS['agent_prompts.history'],
              prompts.agent_prompts_history, idempotency_required=False),
    V13Action('agent_prompts.variables', 'read', _PARAMS['agent_prompts.variables'], _RESULTS['agent_prompts.variables'],
              prompts.agent_prompts_variables, idempotency_required=False),
    V13Action('agent_prompts.preview', 'read', _PARAMS['agent_prompts.preview'], _RESULTS['agent_prompts.preview'],
              prompts.agent_prompts_preview, idempotency_required=False),
    V13Action('agent_prompts.wrapup.get', 'read', _PARAMS['agent_prompts.wrapup.get'], _RESULTS['agent_prompts.wrapup.get'],
              prompts.agent_prompts_wrapup_get, idempotency_required=False),
    V13Action('agent_prompts.wrapup.set', 'config', _PARAMS['agent_prompts.wrapup.set'], _RESULTS['agent_prompts.wrapup.set'],
              prompts.agent_prompts_wrapup_set, idempotency_required=True),
    V13Action('agent_prompts.triggers.list', 'read', _PARAMS['agent_prompts.triggers.list'], _RESULTS['agent_prompts.triggers.list'],
              prompts.agent_prompts_triggers_list, idempotency_required=False),
    V13Action('agent_prompts.triggers.create', 'config', _PARAMS['agent_prompts.triggers.create'], _RESULTS['agent_prompts.triggers.create'],
              prompts.agent_prompts_triggers_create, idempotency_required=True),
    V13Action('agent_prompts.triggers.update', 'config', _PARAMS['agent_prompts.triggers.update'], _RESULTS['agent_prompts.triggers.update'],
              prompts.agent_prompts_triggers_update, idempotency_required=True),
    V13Action('agent_prompts.triggers.delete', 'config', _PARAMS['agent_prompts.triggers.delete'], _RESULTS['agent_prompts.triggers.delete'],
              prompts.agent_prompts_triggers_delete, idempotency_required=True),
)
