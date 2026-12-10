# LLM: NO业务经原权限/车道与历史；仅workflows/scripts的结构化断点可升级原修复轮，typed认证通知边界不变。
# 模块用途: 执行监控工具并保存JSON对象结果，让断点触发依赖修复或按非空run提示词进入原模型续跑。
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass

_WORKFLOW_STORE_READ_ERRORS = (
    OSError,
    sqlite3.Error,
    ValueError,
    LookupError,
    TypeError,
    OverflowError,
    RuntimeError,
)


@dataclass(frozen=True, slots=True)
class _ProjectedWorkflowToolResult:
    ok: bool
    error_code: str = ''
    effect_outcome: str = ''


# LLM: 原租约/权限不变；断点先入账，run.prompt非空才借原notify修复；否则仅完成监控观察供依赖消费，不改变工具失败事实。
# 函数用途: 运行NO工具并保存对象结果，结构化断点按任务冻结参数升级，普通失败保持零模型与原收口。
def execute_scheduled_tool(agent, service, claim, signal, kwargs, *, notify=None):
    from contextlib import nullcontext

    from ..agent_core.runtime.loop_models import RunParams
    from ..agent_core.tool_only_execution import (
        execute_tool_work,
        is_resumable_pause_breakpoint,
    )
    from ..conversation.background_execution import _BackgroundRunControl
    from ..conversation.runtime import (
        _background_task_attributes,
        _background_thread_workspace_ref,
        _run_request,
    )
    from ..tooling.workflows_tool import pinned_workflow_run_id
    from .execution_policy import scheduled_business_context
    from .monitor_attention import round_workflow_run_id
    from .schedule import ScheduleValidationError

    if _recover_tool_delivery(agent, service, claim, signal, kwargs):
        return
    try:
        business_context = scheduled_business_context(agent, claim.run)
    except ScheduleValidationError as exc:
        now = time.time()
        code = getattr(exc, 'error_code', 'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE')
        reason = getattr(exc, 'reason', '') or str(exc)
        response = json.dumps(
            {
                'error_code': code,
                'reason': reason,
                'effect_outcome': getattr(exc, 'effect_outcome', 'not_started'),
                'error_message': str(exc) or reason,
                'next_action': 'rebind_or_remove_stale_scheduled_business_context',
            },
            ensure_ascii=False,
        )
        service.conversation_store.tasks.update_status({
            'task_id': claim.run_id,
            'status': 'abandoned',
            'expected_status': 'active',
            'now': now,
        })
        _finish_tool_round(
            agent, service, claim, signal,
            status='failed',
            response=response,
            delivery_status='suppressed',
            delivery_reason='tool_only_internal_result',
            error_code=code,
            error_message=str(exc) or reason,
            now=now,
        )
        return
    action = claim.run['tool']
    active_run = service.repository.get_active_run(claim.run_id) or claim.run
    prior_state, prior_record = _lookup_prior_workflow_run(agent, claim, action, active_run=active_run)
    if prior_state == 'defer':
        _defer_scheduled_tool_transiently(service, claim)
        return None
    reconciled_from_store = prior_state == 'found' and prior_record is not None
    if reconciled_from_store:
        ok, code, effect_outcome, details, parsed, output = _project_persisted_workflow_run(
            agent, prior_record,
        )
        result_view = _ProjectedWorkflowToolResult(ok=ok, error_code=code, effect_outcome=effect_outcome)
        call_id = f'host-tool-{claim.run_id}'
    else:
        thread = agent.conversation_store.threads.require(claim.run['thread_id'])
        params = RunParams(request_id=claim.run_id, run_id=claim.run_id, task_id=claim.run_id,
            source='scheduler_tool', root_user_prompt=claim.run['name'],
            business_context=business_context,
            conversation_task_binding_callback=_BackgroundRunControl(
                claim.run_id, None, workspace_ref=_background_thread_workspace_ref(agent, thread)),
            task_attributes=_background_task_attributes(thread.thread_id, _run_request(kwargs), agent, thread=thread),
            write_boundary={'task_id': claim.run_id})
        arguments = action.get('arguments') if isinstance(action.get('arguments'), dict) else {}
        pin_scope = (
            pinned_workflow_run_id(round_workflow_run_id(claim.run_id, active_run.get('claim_epoch', 1)))
            if action['name'] == 'workflows' and arguments.get('action') == 'run'
            else nullcontext()
        )
        with pin_scope:
            execution, output = execute_tool_work(agent, params, tool_name=action['name'], arguments=action['arguments'])
        ok = execution.result.ok
        if not ok and notify is not None:
            from ..conversation.required_user_action import (
                freeze_tool_notice,
                required_action_from_result,
            )
            if required_action_from_result(execution.result) is not None:
                from ..conversation.host_notification_scope import notification_scope
                request = _run_request(kwargs)
                with notification_scope(agent, request):
                    if freeze_tool_notice(agent, request, execution.result):
                        return notify(kwargs)
        try:
            parsed = json.loads(output)
        except (ValueError, TypeError):
            parsed = None
        parsed = parsed if isinstance(parsed, dict) else None
        code = execution.result.error_code or ''
        effect_outcome = execution.result.effect_outcome or ''
        details = execution.result.metadata.get('handler_details')
        result_view = execution.result
        call_id = execution.call.call_id
    if (action['name'] == 'workflows' and isinstance(parsed, dict)
            and parsed.get('error_code') == 'WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING'):
        from .execution import _close_skipped_target_claim, _unsettled_prior_run_response
        if parsed.get('holder_phase') == 'executing':
            _close_skipped_target_claim(service, claim, signal, response=output,
                error_code='WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING')
            from ..conversation.task_run_closeout import settle_terminal_task_run
            settle_terminal_task_run(getattr(getattr(agent, 'subagents', None), 'runtime_db', None),
                service.conversation_store, task_id=claim.run_id)
            return
        output = _unsettled_prior_run_response(parsed)
        parsed = json.loads(output)
        ok, code = False, 'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE'
        result_view = _ProjectedWorkflowToolResult(ok=False, error_code=code, effect_outcome=effect_outcome)
    needs_repair = (
        action['name'] in ('workflows', 'scripts')
        and isinstance(parsed, dict)
        and (
            parsed.get('needs_repair') is True
            or ('needs_repair' not in parsed and parsed.get('status') == 'paused_for_resume')
        )
    )
    # needs_repair 也随已经退出的失败工具返回。它可供下游修复规则观察，不能把本轮改成成功或借同一 claim 再开模型。
    breakpoint = is_resumable_pause_breakpoint(action['name'], result_view, parsed)
    confirmed = ok or breakpoint
    error_message = ''
    if not confirmed:
        from .execution import tool_failure_detail
        # 未确认副作用的包装保留自己的错误码；底层原因从同次执行的 handler 回执读取。
        message, line = tool_failure_detail(details)
        if not message and effect_outcome != 'unknown':
            message, line = tool_failure_detail(parsed if parsed is not None else output)
        error_message = line or message
    has_prior_structured = active_run.get('structured_result') is not None
    if ok or needs_repair or reconciled_from_store or has_prior_structured:
        recorded_result = parsed if isinstance(parsed, dict) else (
            {'call_id': call_id, 'ok': True}
            if ok
            else {'call_id': call_id, 'ok': False, 'error_code': code, 'error_message': error_message}
        )
        if not confirmed and isinstance(recorded_result, dict):
            recorded_result = {
                **recorded_result,
                **({'status': 'failed'} if recorded_result.get('status') == 'paused_for_resume' else {}),
                **({'error_code': code} if code and not recorded_result.get('error_code') else {}),
                **({'error_message': error_message} if error_message and not recorded_result.get('error_message') else {}),
            }
        service.repository.record_rule_result(claim.run_id, claim.claim_id, recorded_result)
    if breakpoint and notify is not None and str(claim.run.get('prompt') or '').strip():
        return notify(_inject_paused_tool_context(kwargs, claim.run, parsed, action['name']))
    now = time.time()
    service.conversation_store.tasks.update_status({'task_id': claim.run_id, 'status': 'completed' if confirmed else 'abandoned',
        'expected_status': 'active', 'now': now})
    try:
        commit = _commit_tool_result(agent, service, claim, kwargs, output) if ok else None
    except Exception:
        from ..conversation.background_delivery import has_recoverable_owner_delivery
        pending = service.conversation_store.wakes.pending_one(signal.wake_signal_id)
        if not has_recoverable_owner_delivery(pending):
            raise
        # 已确认业务结果仍归原 run；释放进程 claim，保留同 wake，仅恢复原 frozen delivery。
        parked = service.park_waiting(claim, response=output, delivery_status='canonical_pending',
            delivery_reason='tool_rule_result', now=now)
        if parked is None:
            raise
        return
    if commit is not None and commit.outbox_frozen:
        service.park_waiting(claim,response=output,delivery_status=commit.delivery_status,delivery_reason='tool_rule_result',now=now)
        return
    if commit is not None and commit.delivery_status == 'failed' and not code:
        from ..conversation.background_receipt_contract import scheduled_explicit_public_receipt
        # 零模型结果没有结构化公开回执，显式回执合同按原设计判为未投递；历史记已登记码而非空失败。
        if scheduled_explicit_public_receipt(agent, _run_request(kwargs)):
            code = 'BACKGROUND_RECEIPT_CONTRACT_INVALID'
    _finish_tool_round(agent, service, claim, signal, status='done' if confirmed else 'failed', response=output,
        delivery_status=commit.delivery_status if commit is not None else 'suppressed',
        delivery_reason='tool_rule_result' if commit is not None else 'tool_only_internal_result',
        error_code=code, error_message=error_message, now=now)


def _defer_scheduled_tool_transiently(service, claim) -> None:
    """运行账本读取失败或运行仍未退出时按瞬态让出，不重跑步骤也不提前收口本轮。"""
    from ..conversation.background_execution import BackgroundCompactSliceYield
    from ..conversation.claim_execution_binding import current_claim_execution

    if current_claim_execution() is not None:
        raise BackgroundCompactSliceYield('workflow run store read deferred')
    service.release(claim, now=time.time())


def _lookup_prior_workflow_run(agent, claim, action: dict, *, active_run: dict) -> tuple[str, object | None]:
    """以 WorkflowRunStore 为唯一真值，按最新早先代次向回取第一条存在记录（structured_result 仅作编号提示）。"""
    if action.get('name') != 'workflows':
        return 'none', None
    owner_home = getattr(getattr(agent, 'home_paths', None), 'owner_home_dir', None)
    if owner_home is None:
        return 'none', None
    arguments = action.get('arguments') if isinstance(action.get('arguments'), dict) else {}
    recorded = active_run.get('structured_result') if isinstance(active_run.get('structured_result'), dict) else None
    hint_run_id = str(recorded.get('workflow_run_id') or '').strip() if recorded is not None else ''
    if arguments.get('action') != 'run' and not hint_run_id:
        return 'none', None
    from ..workflows.run_store import WorkflowRunStore, interrupted_orphan_record
    from .monitor_attention import round_workflow_run_id

    try:
        store = WorkflowRunStore(owner_home)
    except _WORKFLOW_STORE_READ_ERRORS:
        return 'defer', None
    epoch_cap = max(1, int(active_run.get('claim_epoch') or 1))
    candidate_ids = [round_workflow_run_id(claim.run_id, epoch) for epoch in range(epoch_cap - 1, 0, -1)]
    if hint_run_id and hint_run_id not in candidate_ids:
        try:
            store._folder(hint_run_id)
        except ValueError:
            pass
        except _WORKFLOW_STORE_READ_ERRORS:
            return 'defer', None
        else:
            candidate_ids.append(hint_run_id)
    if not candidate_ids:
        return 'none', None
    expected_workflow_id = str(arguments.get('workflow_id') or '').strip()
    for candidate_id in candidate_ids:
        try:
            record = store.load_run(candidate_id)
        except FileNotFoundError:
            continue
        except _WORKFLOW_STORE_READ_ERRORS:
            return 'defer', None
        if expected_workflow_id and record.workflow_id != expected_workflow_id:
            continue
        if record.status in ('running', 'waiting_for_agent', 'cancelling'):
            if record.status == 'running':
                try:
                    exited = store.holder_process_exited(record.workflow_run_id)
                except _WORKFLOW_STORE_READ_ERRORS:
                    return 'defer', None
                if exited:
                    return 'found', interrupted_orphan_record(record, now=time.time()) or record
            return 'defer', None
        return 'found', record
    return 'none', None


def _project_persisted_workflow_run(
    agent,
    record,
) -> tuple[bool, str, str, dict, dict, str]:
    """将 WorkflowRunStore 最新记录按与首轮 WorkflowsTool.execute_scoped 同一口径投影为回执。"""
    from ..tooling.result_display import workflow_result_display
    from ..tooling.workflows_tool import (
        _SETTLE_DECISION_MEANINGS,
        WorkflowsTool,
        _unknown_step_error_tail,
        definite_run_failure_effect,
    )
    from ..workflows.run_store import (
        _INTERRUPTED_PAUSE_TYPES,
        _run_payload,
        prior_settlement,
        steps_awaiting_decision,
    )
    from .monitor_attention import STOP_INTERRUPTED_CODE

    owner_home = agent.home_paths.owner_home_dir
    owner_id = getattr(agent.home_paths, 'owner_id', '')
    data = _run_payload(record)
    settlement = prior_settlement(record)
    awaiting_decision = bool(steps_awaiting_decision(record))
    if settlement is not None and not awaiting_decision and data.get('effect_outcome') == 'unknown':
        data = {
            **data,
            'effect_outcome': 'confirmed' if settlement.get('decision') == 'confirm_done' else 'failed',
        }
    if data.get('status') == 'cancelled':
        data = {
            **data,
            'needs_repair': False,
            'error_code': str(data.get('error_code') or '').strip() or 'WORKFLOW_CANCELLED',
        }
    bp = data.get('breakpoint') if isinstance(data.get('breakpoint'), dict) else {}
    interrupted_pause = (
        bp.get('error_code') == 'WORKFLOW_PAUSED'
        and bp.get('error_type') in _INTERRUPTED_PAUSE_TYPES
    )
    crashed_pause = bp.get('error_code') in ('WORKFLOW_EXECUTION_FAILED', 'WORKFLOW_COMPLETION_CLOCK_FAILED')
    ok = (
        data.get('status') in ('succeeded', 'queued')
        or (data.get('status') == 'paused_for_resume' and not data.get('needs_repair'))
    )
    code = ''
    effect = str(data.get('effect_outcome') or '') if ok else ''
    if not ok:
        if crashed_pause:
            code = 'WORKFLOW_EXECUTION_FAILED'
            effect = str(data.get('effect_outcome') or 'unknown')
            if bp.get('error_message') and not data.get('error'):
                data = {**data, 'error': bp['error_message'], 'error_code': bp['error_code']}
        elif (
            data.get('status') == 'paused_for_resume'
            and not interrupted_pause
            and bp.get('can_resume') is not False
        ):
            code = 'WORKFLOW_PAUSED'
            data = {**data, 'next_action': 'inspect_run'}
        else:
            if interrupted_pause and not data.get('error_code'):
                data = {
                    **data,
                    'error_code': (
                        'WORKFLOW_EXECUTION_FAILED'
                        if bp.get('error_type') == 'HolderProcessExited'
                        else STOP_INTERRUPTED_CODE
                    ),
                }
            tools_map = getattr(getattr(agent, 'tools', None), 'tools', None)
            wf_tool = tools_map.get('workflows') if isinstance(tools_map, dict) else None
            if not isinstance(wf_tool, WorkflowsTool):
                wf_tool = WorkflowsTool(owner_home, owner_id=owner_id)
            code, data, _next_action = wf_tool._build_failure_outcome_fields('run', data, business=False)
            effect = definite_run_failure_effect(owner_home, data)
        steps = data.get('steps', [])
        unknown_step = (
            any(
                isinstance(step, dict)
                and isinstance(step.get('escalation_result'), dict)
                and step['escalation_result'].get('effect_outcome') == 'unknown'
                for step in steps
            )
            if isinstance(steps, list)
            else False
        )
        if awaiting_decision or data.get('effect_outcome') == 'unknown' or unknown_step:
            reported_code = code
            prior_next = str(data.get('next_action') or '').strip() if code != 'WORKFLOW_PAUSED' else ''
            data = {**data, 'effect_outcome': 'unknown', 'reported_error_code': reported_code}
            if not (data.get('error') or data.get('error_message')) and (detail := _unknown_step_error_tail(steps)):
                data['error_message'] = detail
            original_run_id = data.get('workflow_run_id')
            if isinstance(original_run_id, str) and original_run_id:
                instruction = (
                    '本轮已因未知副作用停止，系统不会自动重做，后续轮次照常执行。请另发一条消息，仅用 parameters '
                    '里的完整参数只读查询此原运行；由用户在 settle_options 里选定后调用 workflows(action='
                    f'"settle_run", workflow_run_id="{original_run_id}", decision=...)，或由用户发 /schedule settle。'
                    '不要 resume、重跑或更换幂等键。'
                )
                data['recovery_query'] = {
                    'requires_new_user_message': True,
                    'read_only': True,
                    'tool': 'workflows',
                    'parameters': {'action': 'inspect_run', 'workflow_run_id': original_run_id},
                    'resume_permitted': False,
                    'settle_options': dict(_SETTLE_DECISION_MEANINGS),
                    'instruction': instruction,
                }
                if not prior_next:
                    prior_next = instruction
            if prior_next:
                data['next_action'] = prior_next
            code = 'WORKFLOW_RECONCILIATION_REQUIRED'
            effect = 'unknown'
    step_error_raw = next(
        (
            str(step.error_message)
            for step in getattr(record, 'steps', ())
            if getattr(step, 'error_message', '')
            and (not getattr(record, 'failed_step_id', '') or step.step_id == record.failed_step_id)
        ),
        '',
    ) or next((str(step.error_message) for step in getattr(record, 'steps', ()) if getattr(step, 'error_message', '')), '')
    details = (
        {'stderr_preview': step_error_raw}
        if step_error_raw
        else ({'breakpoint': bp} if bp.get('error_message') else data)
    )
    enriched = {**data, 'display': workflow_result_display('run', data, ok=ok, error_code=code)}
    return ok, code, effect, details, enriched, json.dumps(enriched, ensure_ascii=False)


def _inject_paused_tool_context(kwargs: dict, run: dict, paused: dict, tool_name: str) -> dict:
    """把脱敏有界（<= 4096 字节）断点上下文拼入修复轮调度提示，并预载对应修复工具。"""
    from ..common.log_redaction import redact_sensitive_value
    from ..conversation.runtime import wake_signal_payload

    wake = wake_signal_payload(kwargs.get('wake_signal'))
    if not isinstance(wake, dict):
        return kwargs
    priority = (
        'workflow_id', 'workflow_run_id', 'status', 'needs_repair',
        'failed_step_id', 'error_code', 'error_message', 'next_action', 'breakpoint',
    )
    ordered = {k: paused[k] for k in priority if k in paused}
    for k, v in paused.items():
        if k not in ordered and k != 'display':
            ordered[k] = v
    raw = json.dumps(redact_sensitive_value(ordered), ensure_ascii=False, indent=2)
    encoded = raw.encode('utf-8')
    if len(encoded) > 4096:
        raw = encoded[:4096].decode('utf-8', errors='ignore')
    metadata = dict(wake.get('metadata') or {})
    base_prompt = str(metadata.get('scheduler_prompt') or run.get('prompt') or '').strip()
    block = (
        '\n\n[paused_workflow_context]\n'
        f'{raw}\n'
        '上述确定性运行已停在可恢复断点（paused_for_resume）并升级由你接手修复。'
        '请结合该断点上下文核查失败步骤并完成修复或恢复续跑。'
    )
    metadata['scheduler_prompt'] = f'{base_prompt}{block}'.strip()
    preload = ['workflows', 'scripts'] if tool_name == 'workflows' else [tool_name]
    existing = wake.get('tool_names')
    merged = list(dict.fromkeys([*(existing if isinstance(existing, list) else ()), *preload]))
    return {**kwargs, 'wake_signal': {**wake, 'metadata': metadata, 'tool_names': merged}}


def _finish_tool_round(
    agent,
    service,
    claim,
    signal,
    *,
    status: str,
    response: str,
    delivery_status: str,
    delivery_reason: str,
    error_code: str = '',
    error_message: str = '',
    now: float,
) -> None:
    """工具轮自己确认 wake，须在终态提交后发出本轮产生的提醒。"""
    from ..conversation.background_delivery import flush_attention
    from ..conversation.task_run_closeout import settle_terminal_task_run

    if service.finish(
        claim,
        status=status,
        response=response,
        delivery_status=delivery_status,
        delivery_reason=delivery_reason,
        error_code=error_code,
        error_message=error_message,
        now=now,
    ) is None:
        return
    service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)
    settle_terminal_task_run(getattr(getattr(agent, 'subagents', None), 'runtime_db', None),
                             service.conversation_store, task_id=claim.run_id)
    flush_attention(agent, claim.run['job_id'])


# LLM: 工具结果与 LLM 结果共用原投递、来源校验、canonical 记录和冻结重投；通知失败不重跑业务工具。
# 函数用途: 保存 NO 规则结果，显式 origin 才向原布置会话外发，其它模式只记内部历史。
def _commit_tool_result(agent,service,claim,kwargs,output, *, frozen_retry=None):
    from ..conversation.background_delivery import (
        BackgroundDeliveryDependencies,
        record_background_response,
        resolve_delivery_channels,
    )
    from ..conversation.runtime import _run_request
    from ..delivery import DeliveryContext
    from .execution import (
        resolve_delivery,
        scheduled_direct_public_receipt,
        scheduled_local_delivery,
    )
    request=_run_request(kwargs)
    # 只在业务成功后提交：explicit 下成功轮次没有对外事项，按内部成功收口而不是"投递失败"。
    receipt=scheduled_direct_public_receipt(agent,request,succeeded=True)
    if receipt is not None and frozen_retry is None:
        output=''
    thread=service.conversation_store.threads.require(claim.run['thread_id'])
    target_thread,channel,target=resolve_delivery(agent,thread,request,'','')
    context=DeliveryContext(channel=channel,target=target,thread_id=target_thread.thread_id,task_id=claim.run_id,
        mode='proactive',idempotency_key='scheduler-run:'+claim.run_id)
    dependencies=BackgroundDeliveryDependencies(agent,service.conversation_store,resolve_delivery_channels(agent),
        lambda _request: service.conversation_store.tasks.load(claim.run_id).status)
    return record_background_response(dependencies,request,context,output,deliver=True,public_receipt=receipt,
        delivery_reason='tool_rule_result',local_transcript_only=scheduled_local_delivery(agent,request),
        frozen_retry=frozen_retry,
        delivery_artifacts=frozen_retry.delivery_artifacts if frozen_retry is not None else (),
        assistant_commentaries=frozen_retry.assistant_commentaries if frozen_retry is not None else ())


def _recover_tool_delivery(agent, service, claim, signal, kwargs):
    """重入原工具入口先补同 wake 交付；绝不重新调用已成功的工具或模型。"""
    from ..conversation.background_delivery import cached_owner_delivery, frozen_owner_delivery
    pending = service.conversation_store.wakes.pending_one(signal.wake_signal_id)
    if (pending is None or pending.root_task_id != claim.run_id
            or pending.thread_id != claim.run['thread_id'] or pending.reason != signal.reason):
        return False
    cached = cached_owner_delivery(pending)
    if cached is None:
        return False
    frozen = frozen_owner_delivery(cached)
    now = time.time()
    try:
        commit = _commit_tool_result(agent, service, claim, kwargs, frozen.content, frozen_retry=frozen)
    except Exception:
        if service.park_waiting(claim, response=frozen.content, delivery_status='canonical_pending',
                delivery_reason='tool_rule_result', now=now) is None:
            raise
        return True
    if commit.outbox_frozen or not (commit.persisted or commit.delivery_status == 'sent'):
        service.park_waiting(claim, response=frozen.content, delivery_status=commit.delivery_status,
                             delivery_reason='tool_rule_result', now=now)
        return True
    _finish_tool_round(agent, service, claim, signal, status='done', response=frozen.content,
                       delivery_status=commit.delivery_status, delivery_reason='tool_rule_result',
                       error_code='', error_message='', now=now)
    return True
