"""执行监控工具，保存结构化结果，失败仍由原调度策略处理。"""
from __future__ import annotations

import json
import time


def execute_scheduled_tool(agent, service, claim, signal, kwargs, *, notify=None):

    from ..agent_core.runtime.loop_models import RunParams
    from ..agent_core.tool_only_execution import (
        execute_tool_work,
    )
    from ..conversation.background_execution import _BackgroundRunControl
    from ..conversation.runtime import (
        _background_task_attributes,
        _background_thread_workspace_ref,
        _run_request,
    )
    from .execution_policy import scheduled_business_context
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
                'next_action': '旧计划未继续，请确认是否在普通会话重新建立计划或保持停用。',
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
    thread = agent.conversation_store.threads.require(claim.run['thread_id'])
    params = RunParams(request_id=claim.run_id, run_id=claim.run_id, task_id=claim.run_id,
        source='scheduler_tool', root_user_prompt=claim.run['name'],
        business_context=business_context,
        conversation_task_binding_callback=_BackgroundRunControl(
            claim.run_id, None, workspace_ref=_background_thread_workspace_ref(agent, thread)),
        task_attributes=_background_task_attributes(thread.thread_id, _run_request(kwargs), agent, thread=thread),
        write_boundary={'task_id': claim.run_id})
    execution, output = execute_tool_work(agent, params, tool_name=action['name'], arguments=action['arguments'])
    ok = execution.result.ok
    internal_reason = 'tool_only_internal_result'
    if not ok:
        from ..conversation.required_user_action import (
            freeze_request_notice,
            notice_enabled,
            required_action_from_result,
        )
        action_required = required_action_from_result(execution.result)
        if action_required is not None and notify is not None:
            from ..conversation.host_notification_scope import notification_scope
            request = _run_request(kwargs)
            with notification_scope(agent, request) as turn:
                if turn is not None and freeze_request_notice(agent, request, [action_required]):
                    return notify(kwargs)
        if action_required is not None and not notice_enabled(agent):
            internal_reason = 'required_action_superseded'
    try:
        parsed = json.loads(output)
    except (ValueError, TypeError):
        parsed = None
    parsed = parsed if isinstance(parsed, dict) else None
    code = execution.result.error_code or ''
    effect_outcome = execution.result.effect_outcome or ''
    details = execution.result.metadata.get('handler_details')
    call_id = execution.result.call_id
    needs_repair = (
        action['name'] == 'scripts'
        and isinstance(parsed, dict)
        and (
            parsed.get('needs_repair') is True
            or ('needs_repair' not in parsed and parsed.get('status') == 'paused_for_resume')
        )
    )
    error_message = ''
    if not ok:
        from .execution import tool_failure_detail
        # 未确认副作用的包装保留自己的错误码；底层原因从同次执行的 handler 回执读取。
        message, line = tool_failure_detail(details)
        if not message and effect_outcome != 'unknown':
            message, line = tool_failure_detail(parsed if parsed is not None else output)
        error_message = line or message
    has_prior_structured = active_run.get('structured_result') is not None
    if ok or needs_repair or has_prior_structured:
        recorded_result = parsed if isinstance(parsed, dict) else (
            {'call_id': call_id, 'ok': True}
            if ok
            else {'call_id': call_id, 'ok': False, 'error_code': code, 'error_message': error_message}
        )
        if not ok and isinstance(recorded_result, dict):
            recorded_result = {
                **recorded_result,
                **({'status': 'failed'} if recorded_result.get('status') == 'paused_for_resume' else {}),
                **({'error_code': code} if code and not recorded_result.get('error_code') else {}),
                **({'error_message': error_message} if error_message and not recorded_result.get('error_message') else {}),
            }
        service.repository.record_rule_result(claim.run_id, claim.claim_id, recorded_result)
    now = time.time()
    service.conversation_store.tasks.update_status({'task_id': claim.run_id, 'status': 'completed' if ok else 'abandoned',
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
    _finish_tool_round(agent, service, claim, signal, status='done' if ok else 'failed', response=output,
        delivery_status=commit.delivery_status if commit is not None else 'suppressed',
        delivery_reason='tool_rule_result' if commit is not None else internal_reason,
        error_code=code, error_message=error_message, now=now)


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
