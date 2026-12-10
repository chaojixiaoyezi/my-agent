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
    prior_state, prior_run_id, prior_projected = _lookup_prior_workflow_attempt(
        agent, claim, action, active_run=active_run,
    )
    if prior_state == 'unknown':
        _settle_unknown_prior_workflow_round(
            agent, service, claim, signal, workflow_run_id=prior_run_id, active_run=active_run,
        )
        return None
    reconciled_from_store = prior_state in ('resumable_pause', 'settled') and prior_projected is not None
    if reconciled_from_store:
        prior_record, outcome = prior_projected
        ok = outcome.ok
        code = outcome.error_code or ''
        effect_outcome = outcome.effect_outcome or ''
        parsed = outcome.result_envelope if isinstance(outcome.result_envelope, dict) else None
        output = json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, dict) else outcome.output
        details = _prior_record_failure_details(prior_record, parsed)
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
        pin_scope = (
            pinned_workflow_run_id(round_workflow_run_id(claim.run_id, active_run.get('claim_epoch', 1)))
            if _is_workflow_run(action) else nullcontext()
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


def _is_workflow_run(action):
    arguments = action.get('arguments')
    return (action.get('name') == 'workflows' and isinstance(arguments, dict)
            and arguments.get('action') in ('run', 'workflows.run'))


def _lookup_prior_workflow_attempt(
    agent,
    claim,
    action: dict,
    *,
    active_run: dict,
) -> tuple[str, str, tuple[object, object] | None]:
    """工作流重领只认最近早先代次的首条运行记录。"""
    claim_epoch = int(active_run.get('claim_epoch') or 1)
    if claim_epoch < 2 or not _is_workflow_run(action):
        return 'none', '', None
    arguments = action['arguments']
    business_run = arguments['action'] == 'workflows.run'
    # 业务入口用 Owner 和幂等键生成自己的编号。缺少调度 pin 无法证明前次未执行。
    no_pin = 'unknown' if business_run else 'none'
    owner_home = getattr(getattr(agent, 'home_paths', None), 'owner_home_dir', None)
    if owner_home is None:
        return no_pin, '', None
    from ..workflows.run_store import WorkflowRunStore
    from .monitor_attention import round_workflow_run_id

    try:
        store = WorkflowRunStore(owner_home)
    except _WORKFLOW_STORE_READ_ERRORS:
        return 'unknown', round_workflow_run_id(claim.run_id, claim_epoch - 1), None
    expected_workflow_id = str(arguments.get('workflow_ref' if business_run else 'workflow_id') or '').strip()
    for epoch in range(claim_epoch - 1, 0, -1):
        candidate_id = round_workflow_run_id(claim.run_id, epoch)
        try:
            record = store.load_run(candidate_id)
        except FileNotFoundError:
            continue
        except _WORKFLOW_STORE_READ_ERRORS:
            return 'unknown', candidate_id, None
        if expected_workflow_id and getattr(record, 'workflow_id', '') != expected_workflow_id:
            return 'unknown', candidate_id, None
        return _classify_prior_workflow_record(agent, store, record)
    return no_pin, '', None


def _classify_prior_workflow_record(
    agent,
    store,
    record,
) -> tuple[str, str, tuple[object, object] | None]:
    from ..tooling.workflows_tool import WorkflowsTool
    from ..workflows.run_store import _INTERRUPTED_PAUSE_TYPES

    run_id = str(getattr(record, 'workflow_run_id', '') or '')
    status = str(getattr(record, 'status', '') or '')
    bp = record.breakpoint if isinstance(getattr(record, 'breakpoint', None), dict) else {}
    interrupted = (
        bp.get('error_code') == 'WORKFLOW_PAUSED'
        and bp.get('error_type') in _INTERRUPTED_PAUSE_TYPES
    )
    if status == 'paused_for_resume':
        if interrupted:
            return 'unknown', run_id, None
        if record.needs_repair is True:
            unknown_step = any(
                getattr(step, 'escalation_result', {}).get('effect_outcome') == 'unknown'
                for step in getattr(record, 'steps', ())
            )
            if (
                getattr(record, 'effect_outcome', '') == 'unknown'
                or unknown_step
                or bp.get('can_resume') is False
                or bp.get('error_code') in ('WORKFLOW_EXECUTION_FAILED', 'WORKFLOW_COMPLETION_CLOCK_FAILED')
            ):
                return 'unknown', run_id, None
            kind = 'resumable_pause'
        elif record.needs_repair is False:
            kind = 'settled'
        else:
            return 'unknown', run_id, None
    elif status in ('succeeded', 'failed', 'cancelled', 'skipped'):
        kind = 'settled'
    else:
        return 'unknown', run_id, None

    tools_map = getattr(getattr(agent, 'tools', None), 'tools', None)
    wf_tool = tools_map.get('workflows') if isinstance(tools_map, dict) else None
    if not isinstance(wf_tool, WorkflowsTool):
        wf_tool = WorkflowsTool(
            agent.home_paths.owner_home_dir,
            owner_id=getattr(agent.home_paths, 'owner_id', ''),
        )
    try:
        outcome = wf_tool.project_persisted_run_outcome(store, record)
    except _WORKFLOW_STORE_READ_ERRORS:
        return 'unknown', run_id, None
    return kind, run_id, (record, outcome)


def _prior_record_failure_details(record, parsed: dict | None) -> dict | None:
    step_error_raw = next(
        (
            str(step.error_message)
            for step in getattr(record, 'steps', ())
            if getattr(step, 'error_message', '')
            and (not getattr(record, 'failed_step_id', '') or step.step_id == record.failed_step_id)
        ),
        '',
    ) or next((str(step.error_message) for step in getattr(record, 'steps', ()) if getattr(step, 'error_message', '')), '')
    if step_error_raw:
        return {'stderr_preview': step_error_raw}
    bp = record.breakpoint if isinstance(getattr(record, 'breakpoint', None), dict) else {}
    if bp.get('error_message'):
        return {'breakpoint': bp}
    return parsed


def _settle_unknown_prior_workflow_round(
    agent,
    service,
    claim,
    signal,
    *,
    workflow_run_id: str,
    active_run: dict,
) -> None:
    """上一次尝试已启动但无法确认结果时，走既有 SCHEDULER_RUN_OUTCOME_UNKNOWN 终态收口，绝不延后或自动重做。"""
    from .execution import close_scheduled_successor_links
    from .monitor_attention import RUN_OUTCOME_UNKNOWN_CODE

    cause = '本轮工作流的上一次执行已启动，其执行结果无法确认。'
    now = time.time()
    body = {
        'ok': False,
        'status': 'unknown',
        'error_code': RUN_OUTCOME_UNKNOWN_CODE,
        'error_message': cause,
        'effect_outcome': 'unknown',
        **({'workflow_run_id': workflow_run_id} if workflow_run_id else {}),
    }
    if active_run.get('structured_result') is not None:
        service.repository.record_rule_result(claim.run_id, claim.claim_id, body)
    service.conversation_store.tasks.update_status({
        'task_id': claim.run_id,
        'status': 'abandoned',
        'expected_status': 'active',
        'now': now,
    })
    close_scheduled_successor_links(
        service.conversation_store,
        run_id=claim.run_id,
        thread_id=claim.run.get('thread_id'),
        status='abandoned',
        now=now,
    )
    _finish_tool_round(
        agent,
        service,
        claim,
        signal,
        status='unknown',
        response=json.dumps(body, ensure_ascii=False),
        delivery_status='suppressed',
        delivery_reason='tool_only_internal_result',
        error_code=RUN_OUTCOME_UNKNOWN_CODE,
        error_message=cause,
        now=now,
    )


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
