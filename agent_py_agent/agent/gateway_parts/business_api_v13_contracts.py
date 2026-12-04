"""v13 共用的不可变调用与动作声明；不导入注册器或执行领域逻辑。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from ..plugin_host.schemas import closed, text


@dataclass(frozen=True)
class V13Call:
    action: str
    params: dict
    request_id: str
    owner_id: str
    subject_id: str
    context: object = field(repr=False)
    services: object = field(repr=False)
    owner_home: Path
    idempotency_key: str = ''
    expected_revision: int | None = None
    clock: object = field(default=time.time, repr=False)


@dataclass(frozen=True)
class V13Action:
    name: str
    effect: str
    params_schema: dict
    result_schema: dict
    handler: object = field(repr=False)
    accepted_result_schema: dict | None = None
    ready: object = field(default=None, repr=False)
    admin: bool = False
    idempotency_required: bool = False
    expected_revision_required: bool = False
    aliases: tuple[str, ...] = ()


def closed_with_required(properties: dict, required: list[str]) -> dict:
    # 冻结合同的字段顺序与必填项顺序独立，保留各自的原顺序。
    schema = closed(properties)
    schema['required'] = required
    return schema


def v13_identifier_schema() -> dict:
    return text(128, minimum=1, pattern=r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')


def v13_page_schema(item_definition: str, max_items: int) -> dict:
    """构造带覆盖说明的游标结果，每个动作持有独立的 schema。"""
    return closed({
        'items': {'type': 'array', 'items': {'$ref': f'#/$defs/{item_definition}'}, 'maxItems': max_items},
        'next_cursor': {'anyOf': [{'$ref': '#/$defs/Cursor'}, {'type': 'null'}]},
        'coverage': {'$ref': '#/$defs/Coverage'},
    })


def v13_artifact_ref_schema() -> dict:
    return closed({
        'artifact_id': {'$ref': '#/$defs/Id'},
        'version_ref': {'$ref': '#/$defs/Id'},
        'name': text(256, minimum=1),
        'mime_type': text(128, minimum=1),
        'size_bytes': {'type': 'integer', 'minimum': 0},
        'content_sha256': text(64, minimum=1),
    })


def business_store_ready(call: V13Call) -> bool:
    return bool(getattr(call.services.host.config, 'business_spaces_enabled', False))


def store_jobs_ready(call: V13Call) -> bool:
    return (business_store_ready(call)
            and callable(getattr(call.services.background, 'execute', None))
            and call.services.ready('tasks.get'))
