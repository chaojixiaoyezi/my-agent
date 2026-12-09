# 模块用途: 失败/结果未确认运行的收口：后续轮次需要同一工作流时关闭"因出错而暂停"的旧运行，以及用户/agent 的显式裁决。
#   只改原运行记录上的结构化事实；关闭与裁决都不重放原步骤，重做一律另起新运行。
from __future__ import annotations

from dataclasses import replace

from .run_store import replace_run_record

SETTLE_DECISIONS = ('confirm_done', 'confirm_not_done', 'redo')
# 关闭/裁决后写成 base 版本也认作已结清的效果值；真实的"未确认"保留在 effect_settlement.original_effect_outcome。
_SETTLED_EFFECT = {'confirm_done': 'confirmed', 'confirm_not_done': 'failed', 'redo': 'failed',
                   'closed_unknown': 'failed'}


def _unsettled_effect(facts) -> bool:
    # 已启动却没有效果结论（如执行器异常）同样是未确认：原准入一直占着，后续轮次不能被它卡住。
    return (facts.get('effect_outcome') == 'unknown' or facts.get('effect_state') in ('unknown', 'reserved')
            or bool(facts.get('effect_started')) and facts.get('effect_outcome') not in ('confirmed', 'failed', 'not_started'))


def _awaiting_decision(facts) -> bool:
    settlement = facts.get('effect_settlement')
    return _unsettled_effect(facts) or (isinstance(settlement, dict) and settlement.get('decision') == 'closed_unknown')


# 只关"出错后升级而暂停"或"终态仍留未确认效果"的运行；有意暂停（_pause_for_resume 等人工输入、待审）、
#   进程组未回收、仍有外部义务或部分完成的运行不关。
# 函数用途: 判断旧运行能否被下一次运行关闭。
def closable_for_next_occurrence(record) -> bool:
    from .run_store import agent_step_settled

    if record.status not in ('paused_for_resume', 'failed') or record.effect_outcome == 'partial':
        return False
    if getattr(record, 'outstanding_refs', ()):
        return False
    paused = [step for step in record.steps if step.status == 'paused_for_resume']
    if record.status == 'paused_for_resume':
        # 执行异常收口的暂停（breakpoint WORKFLOW_EXECUTION_FAILED）步骤上没有错误码，也算出错暂停。
        crashed = (record.breakpoint or {}).get('error_code') == 'WORKFLOW_EXECUTION_FAILED'
        if not paused or any((not step.error_code and not crashed)
                             or isinstance(step.escalation_result.get('pending_review'), dict) for step in paused):
            return False
    elif not any(_unsettled_effect(step.escalation_result) for step in record.steps):
        return False
    for step in record.steps:
        facts = step.escalation_result
        if facts.get('cleanup_error') or facts.get('outstanding_refs'):
            return False
        if step.mode == 'agent_task' and (facts.get('task_id') or 'session_task_dispatch' in facts) \
                and not agent_step_settled(step):
            return False
    return True


# 函数用途: 运行是否已被后续运行关闭（关闭后的运行不能再续跑）。
def closed_by_newer_run(record) -> bool:
    return any(isinstance(step.escalation_result.get('closure'), dict) for step in record.steps)


# 函数用途: 运行上仍等用户裁决的步骤（未确认，或被后续运行关闭时仍未确认）。
def steps_awaiting_decision(record) -> list:
    return [step for step in record.steps if _awaiting_decision(step.escalation_result)]


# 函数用途: 把可关闭的旧运行改成终态 failed，未确认步骤写清"未确认、未重做"；返回新记录，不可关闭时返回 None。
def close_for_next_occurrence(record, superseding_run_id: str, *, now: float):
    if not closable_for_next_occurrence(record):
        return None
    steps = []
    run_unknown = getattr(record, 'effect_outcome', '') == 'unknown'
    for step in record.steps:
        facts = dict(step.escalation_result)
        # 运行级回执为未确认（执行异常时）而步骤上没有效果事实：把当时暂停的步骤记为待裁决。
        unknown = _unsettled_effect(facts) or (run_unknown and step.status == 'paused_for_resume')
        if step.status == 'paused_for_resume' or unknown:
            facts['closure'] = {'reason': 'superseded_by_next_occurrence', 'superseding_run_id': superseding_run_id,
                                'at': now, 'by': 'system',
                                'outcome': 'unknown_not_redone' if unknown else 'failed_not_resumed'}
            if unknown:
                facts['effect_settlement'] = {
                    'decision': 'closed_unknown', 'by': 'system', 'at': now,
                    'reason': 'superseded_by_next_occurrence', 'superseding_run_id': superseding_run_id,
                    'original_effect_outcome': facts.get('effect_outcome') or 'unknown',
                    'original_effect_state': facts.get('effect_state') or ''}
                facts.update(effect_outcome=_SETTLED_EFFECT['closed_unknown'], effect_state='admitted', effect_started=True)
            step = replace(step, status='failed' if step.status == 'paused_for_resume' else step.status,
                           needs_repair=False, ended_at=step.ended_at or now, escalation_result=facts)
        steps.append(step)
    return replace_run_record(record, dict(steps=tuple(steps), status='failed', needs_repair=False,
                                           breakpoint=None, ended_at=record.ended_at or now))


# 裁决只改等用户决定的步骤；仍暂停的运行一并关闭（不就地续跑），redo 的新运行由调用方另起并回填 redo_run_id。
# 函数用途: 记录一次显式裁决，返回 (新记录, 被裁决步骤 ID 列表)；没有可裁决步骤时返回 (None, [])。
def settle_run_record(record, decision: str, *, actor: dict, now: float, reason: str = ''):
    if decision not in SETTLE_DECISIONS:
        raise ValueError('WORKFLOW_SETTLE_DECISION_INVALID')
    targets = {step.step_id for step in steps_awaiting_decision(record)}
    if not targets:
        return None, []
    steps = []
    for step in record.steps:
        if step.step_id in targets:
            facts = dict(step.escalation_result)
            previous = facts.get('effect_settlement') if isinstance(facts.get('effect_settlement'), dict) else {}
            facts['effect_settlement'] = {
                'decision': decision, 'at': now, 'reason': reason[:500], **actor,
                'original_effect_outcome': previous.get('original_effect_outcome') or facts.get('effect_outcome') or 'unknown',
                'effect_basis': (facts.get('script_execution') or {}).get('effect_basis', ''),
                **({'closed_at': previous.get('at')} if previous.get('decision') == 'closed_unknown' else {})}
            facts.update(effect_outcome=_SETTLED_EFFECT[decision], effect_state='admitted', effect_started=True)
            facts.setdefault('closure', {'reason': 'settled_by_decision', 'at': now, 'by': actor.get('actor_kind', ''),
                                         'outcome': decision})
            step = replace(step, status='failed' if step.status == 'paused_for_resume' else step.status,
                           needs_repair=False, ended_at=step.ended_at or now, escalation_result=facts)
        elif step.status == 'paused_for_resume':
            step = replace(step, status='failed', needs_repair=False, ended_at=step.ended_at or now)
        steps.append(step)
    status = record.status if record.status in ('failed', 'succeeded', 'cancelled') else 'failed'
    return replace_run_record(record, dict(steps=tuple(steps), status=status, needs_repair=False, breakpoint=None,
                                           ended_at=record.ended_at or now)), sorted(targets)


# 函数用途: 给出已裁决步骤上的原裁决（用于同一运行重复裁决时回放）。
def prior_settlement(record) -> dict | None:
    for step in record.steps:
        settlement = step.escalation_result.get('effect_settlement')
        if isinstance(settlement, dict) and settlement.get('decision') in SETTLE_DECISIONS:
            return {'step_id': step.step_id, **settlement}
    return None
