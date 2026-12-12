"""业务范围是原工作流资产的元数据，不是另一份正文或执行器。

actor 与 authorize/context_provider 只由可信宿主注入；JSON 不能指定它们。
W1/W2 尚未接线时，相关入口明确拒绝，不凭构造 DTO 或展示标签取得权限。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from ..assets.workflow_store import (
    BUSINESS_WORKFLOW_METADATA,
)
from ..conversation.business_contracts import WorkflowScope


def workflow_state(definition):
    """旧无范围记录只在读取时解释为全局，不写迁移或延长孤立期限。"""
    state = json.loads(json.dumps(definition.descriptor.metadata.get(BUSINESS_WORKFLOW_METADATA, {})))
    scope = WorkflowScope.from_dict(state.get('scope', {
        'scope_mode': 'owner_global', 'space_ids': [], 'scope_revision': 0}))
    return {'lifecycle': 'active', 'protected': False, 'orphan_since': None,
            'last_content_edit_at': None, 'last_run_at': None, 'last_restore_at': None,
            **state, 'scope': scope.to_dict()}


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


# LLM: 只在任何副作用之前抛出；保留 PermissionError 类型（原调用方与测试不变），业务边界据机器码给出 not_started。
# 类用途: W3 范围/生命周期策略拒绝。
class WorkflowPolicyRefusal(PermissionError):
    def __init__(self, code, *, details=None):
        super().__init__(code)
        self.error_code = self.code = code
        self.details = details or {}
