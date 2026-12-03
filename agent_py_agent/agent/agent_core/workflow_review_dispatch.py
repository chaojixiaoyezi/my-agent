"""仅原任务在真实审核门前用本轮权限派工。审核、恢复与发布各沿原入口。"""
from __future__ import annotations

import hashlib
import sqlite3

from ..capability.runtime_config_reload import capability_config_for_agent
from ..common.log_redaction import redact_sensitive_text
from ..conversation.business_contracts import BusinessExecutionContext
from ..runtime_db.managed_operation_store import ToolOperationAuthorityRequest
from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
from ..tooling.models import ToolHandlerOutcome
from ..tooling.runtime_contracts import ToolCall
from ..verification.repository import VerificationEvidenceRepository
from ..workflows.governance import pending_review_not_started
from ..workflows.native_governance import (
    current_review_votes,
    review_binding,
    validated_workflow_review_policy,
)
from ..workflows.run_store import WorkflowRunStore, _RunBusy
from .tool_runtime_ledger import write_boundary_with_runtime_ledger

# 每次最多对账这么多批评审；达到单次预算后由原任务持久续扫。
_REVIEW_DISPATCH_MAX_BATCH_COUNT = 32
# 派工准入时只读原 TaskRun 内这一页现役直属运行，超界时保留未覆盖事实。
_REVIEW_DISPATCH_MAX_ACTIVE_CHILD_COUNT = 128


def _receipt(state: str, code: str, next_action: str, *, operation_id: str | None = None,
             child_run_ids: list[str] | None = None, start_status: str | None = None,
             missing_tools: list[str] | None = None, effect_outcome: str | None = None,
             reason: str | None = None, error_type: str | None = None) -> dict[str, object]:
    facts = {key: value for key, value in (
        ('operation_id', operation_id), ('child_run_ids', child_run_ids), ('start_status', start_status),
        ('missing_tools', missing_tools), ('effect_outcome', effect_outcome),
        ('reason', reason), ('error_type', error_type),
    ) if value is not None}
    return {'state': state, 'code': code, 'next_action': next_action, **facts}


def _recorded_dispatch(result, key):
    ids = result.get('recorded_run_ids', [])
    started = result.get('start_status', '')
    if _recorded_children(ids):
        return _receipt('dispatched' if started == 'accepted' else 'recorded',
            'REVIEW_DISPATCH_RECORDED', 'wait_for_original_reviewers_then_resume_same_workflow',
            operation_id=key, child_run_ids=ids[:32], start_status=started)
    return _receipt('unconfirmed', 'REVIEW_DISPATCH_RESULT_UNCONFIRMED',
        'inspect_original_create_operation_before_retry', operation_id=key)


def _recorded_children(ids):
    return isinstance(ids, list) and 0 < len(ids) <= 32 and all(isinstance(item, str) and item for item in ids)


def _review_dispatch_generation(operations, runtime, run, requirement, key):
    """用原派工操作和子运行终态推进；同一原批次永远推导出同一个下一代操作键。"""
    parent = None
    for _ in range(_REVIEW_DISPATCH_MAX_BATCH_COUNT):
        prior = operations.get_tool_operation(owner_id=run.owner_id, run_id=requirement.author_principal_id,
            operation_id=key, tool_name='create_subagents')
        if prior is None:
            return key, None
        old = prior.result or {}
        if old.get('ok') is not True:
            return key, _receipt('unconfirmed' if not old else 'blocked',
                old.get('reported_error_code') or prior.status,
                'inspect_original_create_operation_before_retry', operation_id=key)
        lifecycle = (old.get('result_envelope') or {}).get('schedule_lifecycle', {})
        ids = lifecycle.get('recorded_run_ids')
        if not _recorded_children(ids):
            return key, _recorded_dispatch(lifecycle, key)
        if parent is None:
            parent = runtime.agent_run_for_run_id(requirement.author_principal_id)
        children = [runtime.agent_run_for_run_id(item) for item in ids]
        if parent is None or any(row is None or row['parent_agent_run_id'] != parent['agent_run_id']
                                 or row['status'] == 'unknown' for row in children):
            return key, _receipt('unconfirmed', 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN',
                'inspect_original_create_operation_before_retry', operation_id=key, child_run_ids=ids)
        if any(row['status'] not in AGENT_RUN_TERMINAL_STATUSES for row in children):
            return key, _recorded_dispatch(lifecycle, key)
        key = 'workflow-review-dispatch-' + hashlib.sha256(
            (key + '\0' + '\0'.join(sorted(ids))).encode()).hexdigest()
    return key, _receipt('pending', 'WORKFLOW_REVIEW_REQUIRED',
        'retry_auto_dispatch_in_original_task', operation_id=key, effect_outcome='not_started',
        reason='已核实本片终态批次。请由原任务再次恢复同一工作流运行，补派将从已保存的下一批继续核对。')


def _review_dispatch_start_key(cursor, identity):
    if not isinstance(cursor, dict) or any(cursor.get(name) != value for name, value in identity.items()):
        return identity['root_operation_id']
    key = cursor.get('next_operation_id')
    prefix = 'workflow-review-dispatch-'
    if (not isinstance(key, str) or not key.startswith(prefix) or len(key) != len(prefix) + 64
            or any(char not in '0123456789abcdef' for char in key[len(prefix):])):
        raise ValueError('原候选的评审派工游标 operation_id 无效')
    return key


def _dispatch_revision_conflict(key):
    return _receipt('not_started', 'WORKFLOW_RUN_REVISION_CONFLICT',
        'inspect_current_candidate_then_retry_auto_dispatch', operation_id=key, effect_outcome='not_started',
        reason='扫描期间工作流修订或评审游标已变化。请读取同一工作流运行的当前待审候选后再恢复。')


def _active_candidate_review(manager, runtime, run, requirement):
    """补查原父任务的现役评审，已核过终态的评审可能由原宿主恢复为现役。"""
    parent = runtime.agent_run_for_run_id(requirement.author_principal_id)
    if parent is None:
        return _receipt('unconfirmed', 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN',
            'inspect_original_create_operation_before_retry', effect_outcome='not_started',
            reason='原评审父运行在 RuntimeDB 中不可核实，本次未补派。')
    with runtime._runtime_connection() as conn:
        # LIMIT 约束索引实际读取的父级现役行；候选绑定仍由原子任务明示。
        rows = conn.execute('''
            SELECT run_id, role, status FROM agent_runs INDEXED BY idx_agent_runs_parent_task_status
            WHERE parent_agent_run_id=? AND task_run_id=? AND status IN ('', 'created', 'running', 'unknown')
            LIMIT ?
        ''', (parent['agent_run_id'], parent['task_run_id'], _REVIEW_DISPATCH_MAX_ACTIVE_CHILD_COUNT + 1)).fetchall()
    for row in rows[:_REVIEW_DISPATCH_MAX_ACTIVE_CHILD_COUNT]:
        if row['role'] != 'reviewer':
            continue
        child_id = row['run_id']
        try:
            child = manager.load(child_id)
        except (OSError, ValueError) as exc:
            return _receipt('unconfirmed', 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN',
                'inspect_original_create_operation_before_retry', child_run_ids=[child_id],
                effect_outcome='not_started', error_type=type(exc).__name__,
                reason='原父运行存在候选绑定暂不可读的现役评审，本次未补派。')
        if child.id != child_id or child.owner != run.owner_id:
            return _receipt('unconfirmed', 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN',
                'inspect_original_create_operation_before_retry', child_run_ids=[child_id],
                effect_outcome='not_started', reason='现役评审的原子任务编号或 owner 不匹配，本次未补派。')
        if child.attributes.get('review_requirement_id') != requirement.requirement_id:
            continue
        if row['status'] == 'unknown':
            return _receipt('unconfirmed', 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN',
                'inspect_original_create_operation_before_retry', child_run_ids=[child_id],
                effect_outcome='not_started', reason='同一候选现役评审的执行状态未知，本次未补派。')
        return _receipt('recorded', 'REVIEW_DISPATCH_RECORDED',
            'wait_for_original_reviewers_then_resume_same_workflow', child_run_ids=[child_id],
            effect_outcome='not_started', reason='同一候选已有现役评审，本次未补派。')
    if len(rows) > _REVIEW_DISPATCH_MAX_ACTIVE_CHILD_COUNT:
        return _receipt('unconfirmed', 'REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN',
            'inspect_original_create_operation_before_retry', effect_outcome='not_started',
            reason='原父任务的现役子运行超过本次核对上限。请核对原评审运行，待现役子运行减少后再恢复。')
    return None


def dispatch_pending_review(agent, workflow_run_id, invocation):
    params = getattr(agent, '_current_run_params', None)
    frozen = getattr(params, 'business_context', None)
    if frozen is not None and not isinstance(frozen, BusinessExecutionContext):
        return None
    home = agent.home_paths.owner_home_dir
    store = WorkflowRunStore(home)
    try:
        run = store.load_run(workflow_run_id)
        step = next((item for item in run.steps if item.step_id == run.failed_step_id), None)
        if (run.status != 'failed' or step is None or step.error_code != 'WORKFLOW_REVIEW_REQUIRED'
                or not pending_review_not_started(run, step)):
            return None
        expected_context = frozen.to_dict() if frozen is not None else {}
        if (run.owner_id != agent.home_paths.owner_id or run.business_context != expected_context
                or frozen is None and run.scope_snapshot):
            return _receipt('not_started', 'REVIEW_TASK_SCOPE_MISMATCH', 'ask_original_task_to_dispatch')
        snapshot = store.load_workflow_snapshot(workflow_run_id)
        binding = step.escalation_result['pending_review']
        if binding != review_binding(run, step, snapshot):
            return _receipt('not_started', 'REVIEW_PENDING_BINDING_STALE', 'inspect_current_candidate')
        policy = validated_workflow_review_policy(snapshot['descriptor']['metadata'])
        if policy is None:
            return _receipt('not_started', 'REVIEW_PENDING_BINDING_STALE', 'inspect_current_candidate')
        if (policy.get('auto_dispatch', True) is not True or
                getattr(capability_config_for_agent(agent), 'workflow_auto_dispatch_reviewers', False) is not True):
            return _receipt('manual', 'REVIEW_DISPATCH_MANUAL', 'arrange_independent_review_in_original_task')
        review_repository = VerificationEvidenceRepository(home)
        requirement = review_repository.get_requirement(run.owner_id, binding['requirement_id'])
        if (requirement is None or requirement.task_id != workflow_run_id or requirement.root != str(home)
                or requirement.input_version != binding['input_version']):
            return _receipt('not_started', 'REVIEW_PENDING_BINDING_STALE', 'inspect_current_candidate')
        runtime = agent.subagents.runtime_db
        tools = invocation.runtime_snapshot
        if (tools.run_id != params.run_id or runtime is None or
                runtime.business_context_for_execution(owner_id=run.owner_id, run_id=params.run_id,
                    attempt_id=params.attempt_id) != frozen):
            return _receipt('not_started', 'REVIEW_TASK_SCOPE_MISMATCH', 'ask_original_task_to_dispatch')
        root_key = 'workflow-review-dispatch-' + binding['input_version']
        operations = agent.tools.operation_store
        authority = ToolOperationAuthorityRequest(owner_id=run.owner_id, run_id=params.run_id,
            attempt_id=params.attempt_id, task_id=params.task_id, operation_id=root_key, tool_name='workflows')
        operations.require_authority(authority)
        votes, needs_changes = current_review_votes(review_repository, run, step, binding, requirement, policy)
        if needs_changes:
            return _receipt('manual', 'WORKFLOW_REVIEW_CHANGES_REQUESTED', 'repair_against_acceptance_findings')
        count = policy.get('minimum_reviews', 1) - len({vote['reviewer_id'] for vote in votes.values()})
        if count <= 0:
            return _receipt('ready', 'REVIEW_DISPATCH_VOTES_READY', 'resume_same_workflow')
        identity = {'owner_id': run.owner_id, 'workflow_run_id': run.workflow_run_id,
                    'author_run_id': requirement.author_principal_id, 'root_operation_id': root_key}
        cursor = run._review_dispatch_cursor
        start_key = _review_dispatch_start_key(cursor, identity)
        key, prior_receipt = _review_dispatch_generation(operations, runtime, run, requirement, start_key)
        if prior_receipt is not None and key == start_key:
            return prior_receipt
        if prior_receipt is None and key != root_key:
            # 子任务结束之前可能刚落票；确认终态后再读原票据，按实际缺口补派。
            votes, needs_changes = current_review_votes(review_repository, run, step, binding, requirement, policy)
            if needs_changes:
                return _receipt('manual', 'WORKFLOW_REVIEW_CHANGES_REQUESTED', 'repair_against_acceptance_findings')
            count = policy.get('minimum_reviews', 1) - len({vote['reviewer_id'] for vote in votes.values()})
            if count <= 0:
                return _receipt('ready', 'REVIEW_DISPATCH_VOTES_READY', 'resume_same_workflow')
        if params.run_id != requirement.author_principal_id:
            if prior_receipt is not None and prior_receipt['state'] != 'pending':
                return prior_receipt
            return _receipt('not_started', 'REVIEW_TASK_SCOPE_MISMATCH', 'ask_original_task_to_dispatch')
        required = {'create_subagents', 'manage_requirement_provenance'}
        missing = sorted(required - tools.available_tool_names)
        if prior_receipt is None and missing:
            return _receipt('not_started', 'REVIEW_DISPATCH_TOOLS_UNAVAILABLE', 'request_missing_parent_capabilities',
                            missing_tools=missing)
        next_cursor = {**identity, 'next_operation_id': key}
        if prior_receipt is not None:
            operations.require_authority(authority)
            if not store.compare_review_dispatch_cursor(run, next_cursor=next_cursor):
                return _dispatch_revision_conflict(key)
            return prior_receipt
        goal = (f"请独立审核候选 {requirement.requirement_id}。先通过 manage_requirement_provenance 的 "
                "query_provenance 提交原 requirement_id，省略 root。若返回材料分页，照 read_example 继续查询，"
                "后续用 next_cursor 作为同一查询的 material_cursor。核对冻结步骤、版本、上游输入输出和目标。"
                "review_gate 是当前正在征求你意见的独立审核，工具执行时宿主还会另行检查执行权限。"
                "如需核实可变资源版本，依据 binding.tool_precondition 中的摘要。再用 record_independent_review "
                "登记真实结论（review_scope=workflow_effect.v1，reviewed_input_version 取原绑定）。"
                "证据不足或需要修改时说明原因；不要执行候选。向原父任务返回审核编号和结论。")
        # 审核材料来自原候选的冻结读口。即使管理员定制 reviewer 模板，自动派工也只授本次核验所需工具。
        review_tools = sorted(tools.available_tool_names & {'tool_search', 'manage_requirement_provenance'})
        items = [{'role': 'reviewer', 'review_requirement_id': requirement.requirement_id,
                  'delegation_constraints': {'permitted_tools': review_tools, 'allow_descendants': False},
                  'agent_name': f'reviewer-{index + 1}-{key.removeprefix("workflow-review-dispatch-")[:10]}', 'goal': goal,
                  **({'model': policy['reviewer_model']} if 'reviewer_model' in policy else {})}
                 for index in range(count)]
        call = ToolCall(key, 'create_subagents', {'items': items}, 'text',
            tools.runtime('create_subagents').model_spec.schema_hash, params.run_id,
            params.request_id or params.run_id, params.attempt_id, operation_id=key, idempotency_key=key)
        admission_refusal = None

        def admit_dispatch(authorized_call):
            # 原执行器完成工具权限检查后、领取前，给该版本和操作键留下耐久准入证据。
            # 原运行锁只保护比较和提交；启动及幂等继续由 create_subagents 的操作账负责。
            nonlocal admission_refusal
            operations.require_authority(authority)
            admission_refusal = _active_candidate_review(agent.subagents, runtime, run, requirement)
            if admission_refusal is None and store.compare_review_dispatch_cursor(
                    run, next_cursor={**next_cursor, 'admitted_revision': run.revision}):
                return None
            if admission_refusal is None:
                admission_refusal = _dispatch_revision_conflict(key)
            return ToolHandlerOutcome(authorized_call.tool_name, False, admission_refusal['reason'],
                error_code=admission_refusal['code'], effect_outcome='not_started', failure_stage='runtime_gate',
                next_action=admission_refusal['next_action'])

        result = agent.tools.execute_tool(call, write_boundary=write_boundary_with_runtime_ledger(agent, params),
            runtime_snapshot=tools, cancellation_token=invocation.cancellation_token,
            pre_handler_gate=admit_dispatch,
            trusted_run_context={'run_scope': {'run_id': params.run_id, 'task_id': params.task_id,
                'attempt_id': params.attempt_id}, 'task_attributes': dict(params.task_attributes or {})}).result
        if admission_refusal is not None:
            return admission_refusal
        if not result.ok:
            return _receipt('blocked', result.reported_error_code, 'inspect_original_create_operation_before_retry',
                operation_id=key, effect_outcome=result.effect_outcome, reason=result.recovery_hint)
        return _recorded_dispatch(result.metadata['handler_details'].get('schedule_lifecycle', {}), key)
    except _RunBusy as exc:
        return _receipt('not_started', exc.code, 'wait_for_existing_operation',
                        effect_outcome='not_started', reason=str(exc))
    except (OSError, sqlite3.Error, ValueError, KeyError, RuntimeError) as exc:
        from ..common.cancellation import ToolCancelled
        if isinstance(exc, (InterruptedError, ToolCancelled)):
            raise
        return _receipt('unconfirmed', 'REVIEW_DISPATCH_EVIDENCE_UNAVAILABLE',
            'inspect_original_create_operation_before_retry', error_type=type(exc).__name__,
            reason=redact_sensitive_text(str(exc))[:250])
