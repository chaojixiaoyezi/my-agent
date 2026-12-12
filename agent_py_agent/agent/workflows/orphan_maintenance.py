"""复用 Owner 维护片：到期索引只是投影，回收前重读原资产及关系版本。

没有完整引用覆盖就保留。reference_reader 是宿主的有界只读索引端口，不能调用
模型/网络、创建任务或在资产锁内获取运行执行锁；真实接线由 Owner 维护宿主提供。
"""
from __future__ import annotations

import json
import logging
import math

from ..common.nofollow_fs import read_text_beneath, write_text_atomic_beneath

_LOGGER = logging.getLogger(__name__)

BUSINESS_ORPHAN_AFTER_DAYS = 30
BUSINESS_MAINTENANCE_MAX_ROWS = 128
# 保留最近已完成的工作流维护幂等回执数量上限。
_COMPLETED_OPERATION_LIMIT_COUNT = 128
_PARTS = ('data', 'workflow_maintenance.json')


def _record(store):
    raw = read_text_beneath(store.owner_home, _PARTS)
    if raw is not None:
        value = json.loads(raw)
        if value.get('schema_version') != 'workflow-maintenance.v1':
            raise ValueError('WORKFLOW_MAINTENANCE_INVALID')
        return value
    return {'schema_version': 'workflow-maintenance.v1',
        'policy': {'enabled': True, 'orphan_after_days': BUSINESS_ORPHAN_AFTER_DAYS, 'mode': 'recycle'},
        'revision': 0, 'candidates': [], 'cursor': None, 'operations': {}, 'inflight': None}


def _receipt_completion_time(receipt):
    completed_at = receipt.get('completed_at')
    if type(completed_at) is int or (type(completed_at) is float and math.isfinite(completed_at)):
        return completed_at
    return -math.inf


def _save(store, value):
    operations = value['operations']
    if len(operations) > _COMPLETED_OPERATION_LIMIT_COUNT:
        active_identity = (value['inflight'] or {}).get('identity')
        completed = [identity for identity in operations if identity != active_identity]
        if len(completed) > _COMPLETED_OPERATION_LIMIT_COUNT:
            # 旧回执与同一时刻完成的回执沿账本原有写入顺序排名。
            completed.sort(key=lambda identity: _receipt_completion_time(operations[identity]))
            keep = set(completed[-_COMPLETED_OPERATION_LIMIT_COUNT:])
            keep.add(active_identity)
            value['operations'] = {identity: receipt for identity, receipt in operations.items() if identity in keep}
    write_text_atomic_beneath(store.owner_home, _PARTS,
        json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n', file_mode=0o600)


def mark_effect_cleanup_pending(owner_home):
    """激活现有 Owner 维护节拍；原运行步骤仍是未决责任的权威。"""
    from ..assets.workflow_store import WorkflowStore

    store = WorkflowStore(owner_home)
    with store._locked():
        state = _record(store)
        if not state.get('effect_cleanup_pending'):
            state['effect_cleanup_pending'] = True
            _save(store, state)


def stage_effect_cleanup_receipt(owner_home, obligation, step):
    """仅存原执行体退出后的操作凭据，完成状态仍由原工具账核验。"""
    from ..assets.workflow_store import WorkflowStore
    from .governance import tool_operation_receipt_matches

    facts = step.escalation_result
    binding = facts.get('tool_operation_binding')
    receipt = facts.get('tool_receipt')
    keys = ('workflow_run_id', 'step_id')
    if (not isinstance(binding, dict)
            or any(binding.get(key) != obligation[key] for key in keys)
            or binding.get('effect_attempt_id') != obligation['attempt_id']
            or facts.get('effect_reservation_id') != obligation['effect_reservation_id']
            or not tool_operation_receipt_matches(binding, receipt)):
        return
    store = WorkflowStore(owner_home)
    with store._locked():
        state = _record(store)
        observations = state.setdefault('effect_cleanup_receipts', {})
        key = obligation['effect_reservation_id']
        if key not in observations and len(observations) >= BUSINESS_MAINTENANCE_MAX_ROWS:
            raise RuntimeError('WORKFLOW_EFFECT_CLEANUP_EVIDENCE_CAPACITY')
        observations[key] = {**{key: obligation[key] for key in (*keys, 'attempt_id', 'effect_reservation_id')},
                             'binding': binding, 'receipt': {
                                 field: receipt[field] for field in (
                                     'schema', 'effect_id', 'operation_id', 'tool_name', 'operation_reference',
                                     'effect_outcome', 'handler_executed', 'status', 'error_code') if field in receipt}}
        state['effect_cleanup_pending'] = True
        _save(store, state)


def read_effect_cleanup_receipt(observations, obligation):
    from .governance import tool_operation_receipt_matches

    evidence = observations.get(obligation['effect_reservation_id'])
    keys = ('workflow_run_id', 'step_id', 'attempt_id', 'effect_reservation_id')
    if not isinstance(evidence, dict) or any(evidence.get(key) != obligation[key] for key in keys):
        return None
    binding = evidence.get('binding')
    receipt = evidence.get('receipt')
    if (not isinstance(binding, dict) or any(binding.get(key) != obligation[key] for key in keys[:2])
            or binding.get('effect_attempt_id') != obligation['attempt_id']
            or not tool_operation_receipt_matches(binding, receipt)):
        return None
    return binding, receipt
