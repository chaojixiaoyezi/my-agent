# LLM: 加急只在消息已经落成"已发"之后开始，结果单独记在同一条已发回执的 urgent 里，不参与"消息是否送达、能否重发"的判断。
#   加急没有提供方幂等键：先在回执里占下这一种方式并落盘，占到的一方才调用一次；崩溃、超时和读不懂的答复停在 unknown，不再调用。
# 模块用途: 给已送达的消息逐种加急（应用内、短信、电话），并说清楚每一种的结果。
from __future__ import annotations

import logging

from ..conversation.channels import (
    URGENT_KINDS,
    DeliveryContext,
    DeliveryReceipt,
    ReplyEnvelope,
    UrgentOutcome,
    urgent_reason_text,
)

_LOGGER = logging.getLogger(__name__)


# LLM: 顺序固定为 URGENT_KINDS，与调用方给出的顺序无关；不认识的方式保留在最后，由能力检查如实报告不支持。
# 函数用途: 列出这封信要求的加急方式，去掉重复。
def urgent_kinds(envelope: ReplyEnvelope) -> tuple[str, ...]:
    wanted = tuple(dict.fromkeys(envelope.urgent))
    return (*(kind for kind in URGENT_KINDS if kind in wanted), *(kind for kind in wanted if kind not in URGENT_KINDS))


# LLM: 只在有加急时放进内容摘要；没有加急的摘要必须与旧版本逐字节相同，旧记录才对得上。方式和人的先后不影响结果。
# 函数用途: 给内容摘要用的加急方式和人；要加急的消息和不加急的同一段文字不是同一件事。
def urgent_identity(envelope: ReplyEnvelope) -> list:
    return [urgent_kinds(envelope), sorted(set(envelope.urgent_people))]


# 函数用途: 从落盘记录还原一种加急的结果，不认识的新字段忽略。
def stored_outcome(fact: dict) -> UrgentOutcome:
    return UrgentOutcome(fact['kind'], fact['status'], fact['provider_code'], fact['reason'], tuple(fact['invalid_people']))


# 函数用途: 说明一次没有打出任何加急的投递：消息没送达时每种都是 not_sent，送达了就是通道不支持。
def outcomes_without_ring(envelope: ReplyEnvelope, receipt: DeliveryReceipt) -> tuple[UrgentOutcome, ...]:
    status, reason = (('unsupported', '这个聊天通道不支持加急') if receipt.delivery_status == 'sent'
                      else ('not_sent', '消息没有确认送达，所以没有加急'))
    return tuple(UrgentOutcome(kind, status, reason=reason) for kind in urgent_kinds(envelope))


# LLM: 只凭已发回执行动：消息编号取自回执里已确认的组件，已有记录的方式直接返回原结果。每种方式各自失败，互不影响，也不改消息状态。
#   同一键再次投递时，崩溃前还没来得及调用的方式在这里补上第一次，调用过的绝不再调用。
# 函数用途: 对一条已送达的消息按顺序逐种加急，返回每种方式的结果。
def ring_sent_message(registry, store, context: DeliveryContext, envelope: ReplyEnvelope,
                      receipt: DeliveryReceipt) -> tuple[UrgentOutcome, ...]:
    if receipt.delivery_status != 'sent':
        return outcomes_without_ring(envelope, receipt)
    supported, adapter = registry.capabilities_for(context.channel).urgent, registry.adapter_for(context.channel)
    group = registry.validate_target(context.channel, context.target).target_kind == 'chat_id'
    people = tuple(dict.fromkeys(envelope.urgent_people)) if group else (context.target,)
    stable_id = 'host-delivery:' + context.idempotency_key
    record = store.terminal_receipt(stable_id)
    facts = record.get('urgent', {}) if record is not None else {}
    message_id = _urgent_message_id(record)
    outcomes = []
    for kind in urgent_kinds(envelope):
        if kind in facts:
            outcomes.append(stored_outcome(facts[kind]))
        elif kind not in supported:
            outcomes.append(UrgentOutcome(kind, 'unsupported', reason='这个聊天通道不支持这种加急方式'))
        elif adapter is None:
            outcomes.append(UrgentOutcome(kind, 'rejected', reason='机器人的凭据现在读不到，所以没有加急'))
        elif not people:
            outcomes.append(UrgentOutcome(kind, 'rejected', reason='群消息要说明加急谁；这次没有指定人，所以没有加急'))
        elif not message_id:
            outcomes.append(UrgentOutcome(kind, 'rejected', reason='没有这条消息的编号或本机发送记录，所以没有加急'))
        else:
            outcomes.append(_ring_once(adapter, store, stable_id, message_id, kind, people))
            _LOGGER.warning('NATIVE_CHANNEL_URGENT channel=%s kind=%s status=%s provider_code=%s people=%d invalid=%d',
                            context.channel, kind, outcomes[-1].status, outcomes[-1].provider_code, len(people),
                            len(outcomes[-1].invalid_people))
    return tuple(outcomes)


# 函数用途: 取承载正文的第一条消息的编号；只有文件时取第一个文件。
def _urgent_message_id(record: dict | None) -> str:
    rows = record['component_receipts'] if record is not None else []
    first = next((row for row in rows if row['component_id'].startswith('text:')), rows[0] if rows else {})
    return first.get('provider_message_id') or ''


def _ring_once(adapter, store, stable_id: str, message_id: str, kind: str, people: tuple[str, ...]) -> UrgentOutcome:
    try:
        stored = store.begin_urgent(stable_id, UrgentOutcome(kind, 'unknown', reason=urgent_reason_text(None)))
    except (OSError, ValueError) as exc:
        _LOGGER.error('urgent call not started, record not writable kind=%s error_type=%s', kind, type(exc).__name__)
        return UrgentOutcome(kind, 'rejected', reason='本机没能先记下这次加急；为了不重复打扰，没有打出去')
    if stored is not None:
        return stored_outcome(stored)
    outcome = adapter.make_urgent(message_id, kind, people)
    try:
        store.finish_urgent(stable_id, outcome)
    except (OSError, ValueError) as exc:  # keep: the call was made; the record stays at unknown, so nobody calls again, and this receipt still tells the real answer
        _LOGGER.error('urgent answer not recorded kind=%s error_type=%s', kind, type(exc).__name__)
    return outcome


__all__ = ['outcomes_without_ring', 'ring_sent_message', 'stored_outcome', 'urgent_identity', 'urgent_kinds']
