"""W1 的冻结 DTO 与原生动作；真实执行、授权与状态仍归原领域。"""
from __future__ import annotations

import threading
from contextlib import ExitStack

from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import closed, integer, text
from .business_api_v13_contracts import V13Action, closed_with_required, v13_identifier_schema

_INSTALL_LOCK = threading.Lock()

V13_DEFS = {
    "ChatMessage": closed(
        {
            "role": {"type": "string", "enum": ["system", "user", "assistant", "tool"]},
            "content": {
                "oneOf": [
                    {"type": "string", "maxLength": 1048576},
                    {
                        "type": "array",
                        "maxItems": 64,
                        "items": closed({
                            "type": {"type": "string", "enum": ["text"]},
                            "text": {"type": "string", "maxLength": 1048576},
                        }),
                    },
                ]
            },
        },
        {"name": text(64)},
    ),
    "ChatChoice": closed({
        "index": {"type": "integer", "minimum": 0},
        "message": {"$ref": "#/$defs/ChatMessage"},
        "finish_reason": {
            "type": "string",
            "enum": ["stop", "length", "content_filter", "error"],
        },
    }),
    "ChatUsage": closed(
        {
            "prompt_tokens": {"type": "integer", "minimum": 0},
            "completion_tokens": {"type": "integer", "minimum": 0},
            "total_tokens": {"type": "integer", "minimum": 0},
        },
        {"cached_tokens": {"type": "integer", "minimum": 0}},
    ),
    "TimeWindow": closed({
        "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
        "until": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
    }),
    "LlmCallRecord": closed_with_required(
        {
            "record_id": v13_identifier_schema(),
            "call_id": text(128, minimum=1),
            "request_id": text(128),
            "run_id": text(128),
            "task_id": text(128),
            "role": text(64),
            "thread_id": text(128),
            "model": text(128),
            "backend": text(64),
            "profile_id": text(128),
            "purpose": text(64),
            "status": {"type": "string", "enum": ["completed", "failed", "cancelled"]},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "cached_tokens": {"type": "integer", "minimum": 0},
            "latency_ms": {"type": "integer", "minimum": 0},
            "error_code": text(64),
            "started_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "finished_at": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            "metadata": {"type": "object"},
        },
        [
            "record_id",
            "call_id",
            "status",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "latency_ms",
            "started_at",
        ],
    ),
    "LlmTotals": closed({
        "calls": {"type": "integer", "minimum": 0},
        "failed": {"type": "integer", "minimum": 0},
        "input_tokens": {"type": "integer", "minimum": 0},
        "output_tokens": {"type": "integer", "minimum": 0},
        "cached_tokens": {"type": "integer", "minimum": 0},
    }),
    "LlmModelAggregate": closed({
        "model": text(128, minimum=1),
        "calls": {"type": "integer", "minimum": 0},
        "failed": {"type": "integer", "minimum": 0},
        "input_tokens": {"type": "integer", "minimum": 0},
        "output_tokens": {"type": "integer", "minimum": 0},
        "avg_latency_ms": {"type": "integer", "minimum": 0},
    }),
}

CHAT_PARAMS = closed(
    {
        "model": text(128, minimum=1),
        "messages": {"type": "array", "items": {"$ref": "#/$defs/ChatMessage"}, "maxItems": 512},
    },
    {
        "temperature": {"type": "number", "minimum": 0.0, "maximum": 2.0},
        "top_p": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "max_tokens": integer(1048576, minimum=1),
        "stop": {"type": "array", "items": text(256), "maxItems": 4},
        "thread_affinity": text(128),
        "user": text(128),
    },
)

def _ready(call):
    return bool(getattr(call.services.host.config, 'openai_compat_gateway_enabled', False))


def _gateway(call):
    from ..business_spaces import gap158_w1_openai_compat as gateway
    from .business_api_v13 import v13_require_access

    v13_require_access(call)
    with ExitStack() as stack:
        provider = getattr(call.context, 'host_provider', None)
        host = provider(stack) if callable(provider) else call.context.host
        if host.home_paths.owner_id != call.owner_id:
            raise HostAPIError('RESOURCE_NOT_FOUND', 404)
        v13_require_access(call)
        options = {'request_id': call.request_id, 'admission_key': call.subject_id,
                   'quota_config': call.services.host.config}
        if call.action == 'llm.gateway.test':
            return gateway.test_gateway(host, call.params, **options)
        return gateway.execute(host, call.params, **options)


def _records(call):
    from ..business_spaces.gap158_w1_llm_records import execute

    return execute(call)


V13_ACTIONS = (
    V13Action('llm.gateway.chat_completions', 'execute',
        closed(
            {
                "model": text(128, minimum=1),
                "messages": {"type": "array", "items": {"$ref": "#/$defs/ChatMessage"}, "maxItems": 512},
            },
            {
                "temperature": {"type": "number", "minimum": 0.0, "maximum": 2.0},
                "top_p": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "max_tokens": integer(1048576, minimum=1),
                "stop": {"type": "array", "items": text(256), "maxItems": 4},
                "thread_affinity": text(128),
                "user": text(128),
            },
        ),
        closed({
            "id": text(128, minimum=1),
            "object": {"type": "string", "enum": ["chat.completion"]},
            "created": {"type": "integer", "minimum": 0},
            "model": text(128, minimum=1),
            "model_profile_id": text(128, minimum=1),
            "choices": {"type": "array", "items": {"$ref": "#/$defs/ChatChoice"}, "maxItems": 1},
            "usage": {"$ref": "#/$defs/ChatUsage"},
        }),
        _gateway, ready=_ready),
    V13Action('llm.gateway.test', 'execute',
        closed({}, {"model_profile_id": text(128)}),
        closed(
            {
                "ok": {"type": "boolean"},
                "model": text(128, minimum=1),
                "model_profile_id": text(128, minimum=1),
                "latency_ms": {"type": "integer", "minimum": 0},
            },
            {"error_code": text(64), "output_preview": text(500)},
        ),
        _gateway, ready=_ready),
    V13Action('llm_records.list', 'read',
        closed(
            {},
            {
                "task_id": text(128),
                "role": text(64),
                "model": text(128),
                "status": {"type": "string", "enum": ["completed", "failed", "cancelled"]},
                "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
                "until": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "enabled": {"type": "boolean"},
                "items": {"type": "array", "items": {"$ref": "#/$defs/LlmCallRecord"}, "maxItems": 100},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        _records),
    V13Action('llm_records.get', 'read',
        closed({"record_id": v13_identifier_schema()}),
        closed({"record": {"$ref": "#/$defs/LlmCallRecord"}}),
        _records),
    V13Action('llm_records.delete', 'config',
        closed({"record_id": v13_identifier_schema()}),
        closed({"deleted": {"type": "boolean"}, "record_id": v13_identifier_schema()}),
        _records),
    V13Action('llm_records.by_task', 'read',
        closed(
            {"task_id": v13_identifier_schema()},
            {
                "cursor": {"$ref": "#/$defs/Cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        ),
        closed(
            {
                "task_id": v13_identifier_schema(),
                "items": {"type": "array", "items": {"$ref": "#/$defs/LlmCallRecord"}, "maxItems": 100},
                "totals": {"$ref": "#/$defs/LlmTotals"},
            },
            {"next_cursor": text(2048), "coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        _records),
    V13Action('llm_records.by_model', 'read',
        closed(
            {},
            {
                "since": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
                "until": {"type": "number", "minimum": 0, "description": "unix epoch seconds"},
            },
        ),
        closed(
            {
                "window": {"$ref": "#/$defs/TimeWindow"},
                "items": {"type": "array", "items": {"$ref": "#/$defs/LlmModelAggregate"}, "maxItems": 200},
            },
            {"coverage": {"$ref": "#/$defs/Coverage"}},
        ),
        _records),
)


def install_actions():
    """W0 未预注册时在 HTTP 组合根接入同一注册器；不维护第二目录，也不接受 JSON 注册。"""
    from . import business_api_v13 as registry

    name = __name__
    with _INSTALL_LOCK:
        if name in registry.V13_SLICE_MODULES:
            return
        registry.V13_SLICE_MODULES = (*registry.V13_SLICE_MODULES, name)
        (registry._ACTIONS, registry.ALIASES, registry.V13_DEFS,
         registry.JOB_KINDS, registry.COLLECTIONS) = registry._load_registry()
