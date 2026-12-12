"""飞书云资源操作定义，供授权校验和工具说明共用。"""
from __future__ import annotations

from dataclasses import dataclass


# LLM: 操作元数据是授权、Schema与副作用分类的唯一来源，不包含URL或可由模型覆盖的许可。
# 类用途: 声明一个已实现云动作的资源类型及读写属性。
@dataclass(frozen=True)
class CloudOperation:
    action: str
    resource_type: str
    write: bool


CLOUD_OPERATIONS = {op.action: op for op in (
    CloudOperation('sheet_meta', 'sheet', False),
    CloudOperation('sheet_read', 'sheet', False),
    CloudOperation('sheet_append', 'sheet', True),
    CloudOperation('sheet_update', 'sheet', True),
    CloudOperation('sheet_add', 'sheet', True),
    CloudOperation('sheet_rename', 'sheet', True),
    CloudOperation('document_read', 'docx', False),
    CloudOperation('document_append', 'docx', True),
    CloudOperation('wiki_resolve', 'wiki', False),
    # 以下只读动作只开放本人身份（identity=user），可见性由飞书平台按本人权限裁决。
    CloudOperation('docs_search', 'docs', False),
    CloudOperation('document_text', 'docx', False),
    CloudOperation('bitable_tables', 'bitable', False),
    CloudOperation('bitable_search', 'bitable', False),
)}
USER_ONLY_ACTIONS = frozenset({'docs_search', 'document_text', 'bitable_tables', 'bitable_search'})
# 仅本人可用的读取由平台裁决，不能通过管理员授权代办。
GRANTABLE_OPERATIONS = {
    kind: tuple(op.action for op in CLOUD_OPERATIONS.values()
                if op.resource_type == kind and op.action not in USER_ONLY_ACTIONS)
    for kind in dict.fromkeys(op.resource_type for op in CLOUD_OPERATIONS.values() if op.action not in USER_ONLY_ACTIONS)
}
