"""复用 Owner 维护片：到期索引只是投影，回收前重读原资产及关系版本。

没有完整引用覆盖就保留。reference_reader 是宿主的有界只读索引端口，不能调用
模型/网络、创建任务或在资产锁内获取运行执行锁；真实接线由 Owner 维护宿主提供。
"""
from __future__ import annotations

import bisect
import hashlib
import inspect
import json
import logging
import math

from ..common.log_redaction import redact_sensitive_value
from ..common.nofollow_fs import read_text_beneath, write_text_atomic_beneath
from .business_scope import timestamp, workflow_state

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


def recover_local_queue_page(owner_home, *, owner_id=None, workflow_id=None, after=None, cold_recovery=None):
    """从已准入的运行索引翻一页；没有可重建权限时保留票据和 not_started。"""
    from .engine import QueuedWorkflowDeferred, WorkflowEngine
    from .run_store import _RunBusy

    engine = WorkflowEngine(owner_home)
    page = engine.store.status_page(workflow_id, statuses=('queued',), limit=16, after=after)
    dispatched, deferred, refused, busy = 0, 0, 0, 0
    reasons = {}
    for row in page['runs']:
        if owner_id and row.get('owner_id') not in ('', owner_id):
            deferred += 1
            continue
        try:
            receipt = engine.recover_queued_workflow(row['workflow_run_id'], owner_maintenance=True,
                                                     cold_recovery=cold_recovery)
        except QueuedWorkflowDeferred as exc:
            reasons[exc.reason] = reasons.get(exc.reason, 0) + 1
            receipt = None
        except (BlockingIOError, _RunBusy):
            busy += 1
            receipt = None
        except (OSError, ValueError) as exc:
            # 独立运行坏记录留给原索引/规范账核对；不饿死本页其它资产。
            _record_diagnostic(None, _build_diagnostic('WORKFLOW_QUEUE_RECOVERY_UNAVAILABLE', exception=exc,
                recommended_action='inspect_original_run_and_queued_admission'), row['workflow_id'])
            receipt = None
        if receipt is None:
            deferred += 1
        elif not isinstance(receipt, dict):
            refused += 1
        else:
            dispatched += 1
    result = {'examined': page['read_count'], 'eligible_tickets': dispatched, 'deferred': deferred,
              'coverage': page['coverage'], 'next_cursor': page['next_cursor']}
    if deferred:
        result['recommended_action'] = 'inspect_original_queue_and_replay_with_original_authority'
    if reasons:
        result['deferred_reasons'] = reasons
        result['deferred_effect_outcome'] = 'not_started'
    if refused:
        result['settled_unstarted'] = refused
    if busy:
        result['retry_pending'] = busy
    return result


def _maintain_queued(service, *, cold_recovery=None):
    state = _record(service.store)
    cursor = state.get('queued_workflow_cursor')
    if cursor is None and not (service.store.owner_home / 'data' / 'workflow_run_index.sqlite3').is_file():
        return None
    page = recover_local_queue_page(service.store.owner_home, owner_id=service.owner_id, after=cursor,
                                    cold_recovery=cold_recovery)
    if page['next_cursor'] != cursor:
        with service.store._locked():
            latest = _record(service.store)
            if tuple(latest.get('queued_workflow_cursor') or ()) == tuple(cursor or ()):
                latest['queued_workflow_cursor'] = page['next_cursor']
                _save(service.store, latest)
    return page if page['examined'] or page['coverage'] != 'complete' else None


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


def _maintain_effect_cleanup(service):
    from .engine import WorkflowEngine
    from .run_store import _RunBusy

    state = _record(service.store)
    if not state.get('effect_cleanup_pending'):
        return None
    engine = WorkflowEngine(service.store.owner_home, owner_id=service.owner_id)
    page = engine.store.status_page(statuses=('paused_for_resume', 'cancelling', 'failed', 'waiting_for_agent'),
                                    limit=16, after=state.get('effect_cleanup_cursor'))
    count, consumed = 0, set()
    observations = state.get('effect_cleanup_receipts', {})
    for row in page['runs']:
        if row.get('effect_outcome') != 'unknown':
            continue
        try:
            changed, receipts = engine.reconcile_pending_cleanup(row['workflow_run_id'], observations)
            count += changed
            consumed.update(receipts)
        except _RunBusy:
            continue
    if consumed or state.get('effect_cleanup_cursor') != page['next_cursor']:
        with service.store._locked():
            latest = _record(service.store)
            latest['effect_cleanup_cursor'] = page['next_cursor']
            # 不在资产锁内读运行；只消费已在原 reservation 落盘的凭据。
            for key in consumed:
                latest.get('effect_cleanup_receipts', {}).pop(key, None)
            _save(service.store, latest)
    return {'examined': page['read_count'], 'reconciled': count, 'coverage': page['coverage'],
            'next_cursor': page['next_cursor']}


def _key(row):
    return row['orphan_since'], row['workflow_ref']


def update_due_index(store, definition, *, committed=False):
    """原资产锁内先登记候选再发表正文；索引失败不发表，正文失败只留可证伪候选。"""
    state = workflow_state(definition)
    record = _record(store)
    ref = definition.descriptor.id
    # canonical ACK 前不能移除旧候选；原资产事务回滚后，旧孤立义务仍必须能被找到。
    candidates = ([row for row in record['candidates'] if row['workflow_ref'] != ref]
                  if committed else list(record['candidates']))
    if state['scope']['scope_mode'] == 'unassigned' and state['lifecycle'] == 'active' and state['orphan_since'] is not None:
        from ..assets import next_asset_revision
        row = {'workflow_ref': ref, 'scope_revision': state['scope']['scope_revision'],
               'orphan_since': state['orphan_since'], 'definition_revision': (
                   definition.descriptor.revision if committed else next_asset_revision(store._read(ref)))}
        if row not in candidates:
            bisect.insort(candidates, row, key=_key)
    if candidates != record['candidates']:
        record['candidates'] = candidates
        _save(store, record)


def _build_diagnostic(error_code, *, exception=None, summary='', recommended_action='check_reference_sources_and_retry'):
    exc_type = type(exception).__name__ if exception is not None else ''
    if not summary and exception is not None:
        detail = redact_sensitive_value(str(exception))
        summary = f'{exc_type}: {detail}' if detail else exc_type
    else:
        summary = str(redact_sensitive_value(summary))
    return {
        'error_code': error_code,
        'exception_type': exc_type,
        'summary': summary[:240],
        'side_effect': 'not_started',
        'recommended_action': recommended_action,
    }


def _record_diagnostic(target, diag, workflow_ref):
    _LOGGER.warning(
        'workflow cleanup coverage diagnostic workflow_ref=%s error_code=%s exception_type=%s '
        'side_effect=%s recommended_action=%s summary=%s',
        workflow_ref,
        diag['error_code'],
        diag['exception_type'] or 'none',
        diag['side_effect'],
        diag['recommended_action'],
        diag['summary'],
        extra={'cleanup_diagnostics': diag},
    )
    if isinstance(target, dict):
        target.clear()
        target.update(diag)


def _invoke_reference_reader(reader, service, definition):
    try:
        sig = inspect.signature(reader)
        positional = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (ValueError, TypeError):
        positional, has_varargs = [], True
    if not has_varargs and len(positional) >= 3:
        return reader('workflow', definition.descriptor.id, getattr(service, 'owner_id', None))
    try:
        return reader(definition.descriptor.id)
    except TypeError:
        if has_varargs or len(positional) != 1:
            return reader('workflow', definition.descriptor.id, getattr(service, 'owner_id', None))
        raise


def cleanup_status(service, definition, *, diagnostics=None):
    state = workflow_state(definition)
    blockers = []
    workflow_ref = definition.descriptor.id
    if state['protected']:
        blockers.append({'ref': workflow_ref, 'kind': 'protected', 'reason_code': 'PROTECTED'})
    if definition.descriptor.source_scope != 'owner' or definition.descriptor.scope_layer != 'owner':
        blockers.append({'ref': workflow_ref, 'kind': 'read_only', 'reason_code': 'READ_ONLY'})
    references = None
    diag = None
    reader = getattr(service, 'reference_reader', None)
    if not callable(reader):
        diag = _build_diagnostic(
            'REFERENCE_READER_UNAVAILABLE',
            summary='Workflow reference reader is unavailable on workflow scope service.',
            recommended_action='configure_workflow_reference_reader',
        )
    else:
        try:
            references = _invoke_reference_reader(reader, service, definition)
        except Exception as exc:
            diag = _build_diagnostic(
                'REFERENCE_READER_FAILED',
                exception=exc,
                recommended_action='inspect_reference_sources_and_retry',
            )
            references = None
    if diag is not None:
        blockers.append({'ref': workflow_ref, 'kind': 'coverage', 'reason_code': 'REFERENCE_COVERAGE_UNKNOWN'})
        _record_diagnostic(diagnostics, diag, workflow_ref)
    elif (not isinstance(references, dict) or references.get('coverage') != 'complete'
            or not isinstance(references.get('blockers'), list)):
        blockers.append({'ref': workflow_ref, 'kind': 'coverage', 'reason_code': 'REFERENCE_COVERAGE_UNKNOWN'})
        if isinstance(references, dict) and isinstance(references.get('blockers'), list):
            valid_coverage = [
                dict(row) for row in references['blockers'][:100]
                if isinstance(row, dict) and set(row) == {'ref', 'kind', 'reason_code'} and row['kind'] == 'coverage'
            ]
            blockers.extend(valid_coverage)
            codes = ', '.join(row['reason_code'] for row in valid_coverage[:5])
            summary = f'Workflow reference coverage is {references.get("coverage")!r}' + (f': {codes}' if codes else '.')
            diag = _build_diagnostic(
                'REFERENCE_COVERAGE_INCOMPLETE',
                summary=summary,
                recommended_action='wait_for_index_recovery_or_inspect_reference_sources',
            )
        else:
            diag = _build_diagnostic(
                'REFERENCE_RESULT_INVALID',
                summary=f'Invalid reference reader result type {type(references).__name__}.',
                recommended_action='repair_reference_reader_contract_and_retry',
            )
        _record_diagnostic(diagnostics, diag, workflow_ref)
    else:
        for row in references['blockers']:
            if not isinstance(row, dict) or set(row) != {'ref', 'kind', 'reason_code'}:
                blockers.append({'ref': workflow_ref, 'kind': 'coverage', 'reason_code': 'REFERENCE_COVERAGE_UNKNOWN'})
                diag = _build_diagnostic(
                    'REFERENCE_BLOCKER_INVALID',
                    summary='Reference reader emitted a malformed blocker row.',
                    recommended_action='repair_reference_reader_contract_and_retry',
                )
                _record_diagnostic(diagnostics, diag, workflow_ref)
                break
            blockers.append(dict(row))
    policy = _record(service.store)['policy']
    eligible = state['orphan_since'] + policy['orphan_after_days'] * 86400 if state['orphan_since'] is not None else None
    return {'protected': state['protected'], 'orphan_since': timestamp(state['orphan_since']),
        'last_content_edit_at': timestamp(state['last_content_edit_at']), 'last_run_at': timestamp(state['last_run_at']),
        'last_restore_at': timestamp(state['last_restore_at']), 'eligible_at': timestamp(eligible), 'blockers': blockers[:100]}


def cleanup_status_diagnostics(service, definition):
    """返回完整清理状态与覆盖诊断明细，既守公开 Schema 又暴露排障根因。"""
    diagnostics = {}
    status = cleanup_status(service, definition, diagnostics=diagnostics)
    return status, diagnostics


def _operation_identity(action, request, key):
    if not isinstance(key, str) or not 0 < len(key.encode()) <= 256:
        raise ValueError('IDEMPOTENCY_KEY_REQUIRED')
    return hashlib.sha256((action + '\0' + key).encode()).hexdigest(), hashlib.sha256(
        json.dumps(request, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _policy_action(service, action, request, revision, key):
    with service.store._locked():
        record = _record(service.store)
        if action == 'workflows.cleanup.policy.get':
            return {'policy': record['policy'], 'revision': record['revision']}
        identity, fingerprint = _operation_identity(action, request, key)
        if saved := record['operations'].get(identity):
            if saved['fingerprint'] != fingerprint:
                raise ValueError('IDEMPOTENCY_CONFLICT')
            return saved['result']
        if type(revision) is not int or revision != record['revision']:
            raise ValueError('REVISION_CONFLICT')
        policy = request['policy']
        if (set(policy) != {'enabled', 'orphan_after_days', 'mode'} or type(policy['enabled']) is not bool
                or type(policy['orphan_after_days']) is not int or not 1 <= policy['orphan_after_days'] <= 3650
                or policy['mode'] != 'recycle'):
            raise ValueError('INVALID_CLEANUP_POLICY')
        record.update(policy=dict(policy), revision=record['revision'] + 1)
        result = {'policy': record['policy'], 'revision': record['revision']}
        record['operations'][identity] = {'fingerprint': fingerprint, 'result': result, 'completed_at': service.clock()}
        _save(service.store, record)
        return result


def _batch(record, *, now, limit):
    candidates = record['candidates']
    cursor = record['cursor']
    start = bisect.bisect_right(candidates, tuple(cursor), key=_key) if cursor else 0
    selected = candidates[start:start + limit]
    # 索引按孤立起点排序，Owner policy 天数统一；首条未到期后无需读任何正文。
    selected = [row for row in selected if row['orphan_since'] + record['policy']['orphan_after_days'] * 86400 <= now]
    return selected, start + len(selected) < len(candidates)


def cleanup_action(service, action, request, *, actor, expected_revision, idempotency_key):
    if action in ('workflows.cleanup.policy.get', 'workflows.cleanup.policy.set'):
        return _policy_action(service, action, request, expected_revision, idempotency_key)
    if action == 'workflows.cleanup.run':
        return maintain_owner_workflows(service, actor=actor, idempotency_key=idempotency_key)
    if action != 'workflows.cleanup.preview':
        raise ValueError('UNKNOWN_WORKFLOW_ACTION')
    limit = request.get('limit', 50)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('INVALID_CLEANUP_LIMIT')
    with service.store._locked():
        record = _record(service.store)
        if request.get('cursor'):
            try:
                record['cursor'] = json.loads(request['cursor'])
            except (ValueError, TypeError):
                raise ValueError('INVALID_CLEANUP_CURSOR') from None
        rows, more = _batch(record, now=service.clock(), limit=limit)
    eligible, skipped = [], []
    for row in rows:
        definition = service._get(row['workflow_ref'])
        status = cleanup_status(service, definition)
        if status['blockers']:
            skipped.extend(status['blockers'])
        else:
            eligible.append({'workflow_ref': row['workflow_ref'], 'scope_revision': row['scope_revision'],
                'eligible_at': status['eligible_at'], 'reason_code': 'ORPHAN_EXPIRED'})
    return {'eligible': eligible, 'skipped': skipped[:100],
        'next_cursor': json.dumps(_key(rows[-1])) if more and rows else None,
        'coverage': 'partial' if more else 'complete'}


# LLM: 仅可信宿主可采用原inflight身份；行级授权和资产CAS保持，进度/完成回执须在原锁内重读比较，禁止倒退或复活。
# 函数用途: 用原操作键续跑最多128条持久化清理，手动调用仍须提供自己的原幂等键。
def maintain_owner_workflows(service, *, actor, idempotency_key, resume_inflight: bool = False, cold_recovery=None):
    """现有 Owner 节拍和手动动作调用同一片；无自己的线程或轮询器。"""
    from .reference_index import discover

    effects = _maintain_effect_cleanup(service)
    queued = _maintain_queued(service, cold_recovery=cold_recovery)
    maintenance = {**({'effect_cleanup': effects} if effects is not None else {}),
                   **({'queued_workflow': queued} if queued is not None else {})}
    discover(service.store, limit=BUSINESS_MAINTENANCE_MAX_ROWS)
    identity, fingerprint = _operation_identity('workflows.cleanup.run', {}, idempotency_key)
    with service.store._locked():
        record = _record(service.store)
        pending = record['inflight']
        # 定时器的新键可能已有旧回执，仍须先处理尚未完成的原事务。
        if resume_inflight and pending is not None:
            identity = pending['identity']
        if saved := record['operations'].get(identity):
            return {**saved['result'], **maintenance}
        if pending is not None and pending['identity'] != identity:
            raise BlockingIOError('WORKFLOW_MAINTENANCE_PENDING')
        if pending is None:
            rows, more = _batch(record, now=service.clock(), limit=BUSINESS_MAINTENANCE_MAX_ROWS) if record['policy']['enabled'] else ([], False)
            pending = {'identity': identity, 'rows': rows, 'more': more, 'position': 0,
                'counts': {'recycled': 0, 'skipped': 0, 'failed': 0, 'unknown': 0}}
            record['inflight'] = pending
            _save(service.store, record)
    while True:
        with service.store._locked():
            record = _record(service.store)
            if saved := record['operations'].get(identity):
                return {**saved['result'], **maintenance}
            pending = record['inflight']
            if pending is None or pending['identity'] != identity:
                raise BlockingIOError('WORKFLOW_MAINTENANCE_PENDING')
            position = pending['position']
            if position >= len(pending['rows']):
                cursor = list(_key(pending['rows'][-1])) if pending['more'] and pending['rows'] else None
                result = {'operation_id': identity, 'state': 'completed', 'counts': pending['counts'],
                          'next_cursor': json.dumps(cursor) if cursor else None}
                record.update(cursor=cursor, inflight=None)
                record['operations'][identity] = {'fingerprint': fingerprint, 'result': result, 'completed_at': service.clock()}
                _save(service.store, record)
                return {**result, **maintenance}
        row = pending['rows'][position]
        outcome = 'skipped'
        service._authorize(actor, 'workflows.cleanup.run', row['workflow_ref'])
        try:
            definition = service._get(row['workflow_ref'])
            state = workflow_state(definition)
            if (state['scope']['scope_revision'] == row['scope_revision']
                    and state['scope']['scope_mode'] == 'unassigned'
                    and state['orphan_since'] == row['orphan_since']):
                diagnostics = {}
                status = cleanup_status(service, definition, diagnostics=diagnostics)
                if any(item['reason_code'] == 'REFERENCE_COVERAGE_UNKNOWN' for item in status['blockers']):
                    outcome = 'unknown'
                elif not status['blockers']:
                    service.execute('workflows.recycle', {'workflow_ref': row['workflow_ref']}, actor=actor,
                        expected_revision=row['definition_revision'], idempotency_key='cleanup:' + identity + ':' + row['workflow_ref'])
                    outcome = 'recycled'
        except (KeyError, ValueError, PermissionError):
            # 关系/正文 CAS 或权限变化只保留候选；不能回收刚重新关联的资产。
            outcome = 'skipped'
        with service.store._locked():
            record = _record(service.store)
            if saved := record['operations'].get(identity):
                return {**saved['result'], **maintenance}
            current = record['inflight']
            if current is None or current['identity'] != identity:
                raise BlockingIOError('WORKFLOW_MAINTENANCE_PENDING')
            # 同行副作用由原资产幂等键去重；其它续跑者已经提交的计数不能再加。
            if current['position'] != position:
                continue
            current['counts'][outcome] += 1
            current['position'] += 1
            _save(service.store, record)
