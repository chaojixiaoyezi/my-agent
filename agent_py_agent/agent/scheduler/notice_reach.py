# LLM: 三条不变量。一，先落账再打扰：每条转告是一项持久待办（attention.notices 里的 people_notice），投递键由运行和人推出，重入只
#   续完没做的，不会重发；加急至多一次由投递层记在同一键的已发回执里。二，不占轮次：发给别人的消息在独立工位发送，失败、卡住都不
#   影响本轮收口和下一轮。三，不沉默：每个人、每种加急的结果写进这一轮的记录，没做到的在原提醒渠道里每轮告诉创建人一次。
# 模块用途: 决定监控的哪条通知要加急，把同一条通知经通知机器人发给名单里的人，并记录、说明结果。
from __future__ import annotations

import hashlib
import logging
import time
from contextvars import Context
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace

from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..conversation.channels import (
    DeliveryContext,
    DeliveryReceipt,
    ReplyEnvelope,
    UrgentOutcome,
    supports_transcript_delivery,
    urgent_outcome_text,
    urgent_reason_text,
)
from ..delivery.registry import NOTIFY_CHANNEL
from .delivery_extras import ref_text
from .monitor_attention import (
    _NON_BUSINESS_TRIGGERS,
    NOTICE_ATTEMPTS_MAX_COUNT,
    PENDING_NOTICES_MAX_COUNT,
    PEOPLE_NOTICE,
    UNREACHED_NOTICE,
    _bounded_notices,
    _notice,
    _retry_state,
    clock_text,
    monitor_name,
    notice_outcomes,
    pending_people_notices,
)

_LOGGER = logging.getLogger(__name__)
# 发给别人的消息不占会话车道、监控工位和看门狗；待办都在账上，进程退出后由下一次扫描接着发。
_SENDERS = DurableDaemonThreadPoolExecutor(max_workers=4, thread_name_prefix='monitor-people-notice')
# 正在发送的监控和它此刻在发的那条；同一监控同时只由一个工位处理，它收尾前会再读一次账，把途中新排的一起发完。
_SENDING: dict[str, list[str]] = {}
# 回复落账元数据里的一项：第一次发送时判定的“这是不是结果通知”，重投沿用，不按那时的任务状态重判。
RESULT_NOTICE_KEY = 'monitor_result_notice'
# 多个目标各有结果时，留下最确定发生过的一个。
_RING_RANK = ('not_sent', 'unsupported', 'rejected', 'unknown', 'confirmed')


# LLM: 只有任务已经完成的那条最终回复才是结果通知；过程回复、等待续跑、请用户处理的通知，任务都还没完成，不满足这里；失败排查、
#   整理脚本这类宿主轮次说的不是监控发现的事。静默轮次没有正文，调用方在到这里之前已经返回。严重程度没有命中任何目标时，
#   这条结果本来就不发，也不转告别人。判定写进 metadata 随整封冻结：没送达的过程回复在任务完成后重投，不能变成会响的结果。
# 函数用途: 这条后台回复如果是监控的结果通知，返回本轮运行；否则返回 None。
def result_run(delivery, request, metadata):
    from .delivery_policy import delivery_specs, normalize_delivery
    from .execution import execution_run
    from .service import scheduler_terminal_status_for_task

    run = execution_run(delivery.agent, request)
    if run is None or not run.get('delivery_extras') or run.get('trigger') in _NON_BUSINESS_TRIGGERS:
        return None
    if RESULT_NOTICE_KEY not in metadata:
        metadata[RESULT_NOTICE_KEY] = scheduler_terminal_status_for_task(delivery.task_status(request)) == 'done'
    if not metadata[RESULT_NOTICE_KEY]:
        return None
    policy = normalize_delivery(run.get('delivery'))
    return None if policy['mode'] == 'severity_routed' and not delivery_specs(policy, request) else run


def result_ring_fields(agent, run, context, *, local) -> dict:
    """结果通知的信封要带的加急；只留档的结果没有消息可以加急。"""
    return {} if local else ring_fields(agent, run, context, run['delivery_extras'].get('urgent'))


# LLM: 只有一个目标而它是本机会话时，设置的加急永远打不出去，必须如实记成不支持并告诉创建人；多目标时由能加急的目标负责。
#   转告在这时才交给工位：创建人先看到结果，再看到“谁没通知到”；主通知没发成也照样转告。
#   已外发的回复重投时不再经过投递层，回执里没有加急结果，用冻结里记着的那份（known）。
# 函数用途: 结果通知发完之后，记下它的加急结果，并开始转告名单里的人；返回加急结果和它有没有写进监控账。
def finish_result_notice(agent, run, context, receipt, *, only_route, channels, known) -> tuple[list[dict], bool]:
    facts = ring_facts(receipt) or known
    if only_route and supports_transcript_delivery(context.channel):
        facts = [_ring_fact(UrgentOutcome(kind, 'unsupported')) for kind in run['delivery_extras'].get('urgent', ())]
    recorded = record_rings(agent, run['run_id'], run['job_id'], 'result', facts)
    if run['delivery_extras'].get('notify'):
        submit_people_notices(agent, run['job_id'], channels)
    return facts, recorded


def monitor_debt(run, attachments, facts, *, local) -> dict:
    """监控账写不进去时，随回复冻结的欠账：转告谁、加急结果是什么；正文就是冻结的那份。"""
    return {'run': {key: run[key] for key in ('run_id', 'job_id', 'delivery_extras')}, 'attachments': attachments,
            'rings': facts, 'local': local}


# LLM: 补写只认冻结里的欠账，不看原轮还在不在：进程重启后原轮会按中断结清。两件事都按轮次编号幂等，已写过的不会再写出第二份。
# 函数用途: 补上回复发出时没写进监控账的转告和加急结果；没有欠账或都补上了为真。
def pay_frozen_debt(agent, frozen, channels) -> bool:
    if frozen is None or not frozen.monitor_owed:
        return True
    run = frozen.monitor_owed['run']
    paid = (queue_people(agent, run, frozen.content, attachments=frozen.monitor_owed['attachments'])
            and record_rings(agent, run['run_id'], run['job_id'], 'result', frozen.monitor_owed['rings']))
    submit_people_notices(agent, run['job_id'], channels)
    return paid


# LLM: 加急只跟着真的发往 IM 的目标走。群里只打给创建人；监控被接管后通知发到管理员私聊，打给收件人本人。
# 函数用途: 返回一条通知信封要带的加急方式，以及群里要加急的人。
def ring_fields(agent, record, context, kinds) -> dict:
    if not kinds or supports_transcript_delivery(context.channel):
        return {}
    group = agent.home_paths.owner_kind == 'group' and record.get('notification_binding') is None
    return {'urgent': tuple(kinds), 'urgent_people': (record['creator']['actor_id'],) if group else ()}


def ring_facts(receipt) -> list[dict]:
    """把投递回执里每种加急的结果写成可以落盘的事实；没有走到投递服务的回执没有加急结果。"""
    return [_ring_fact(outcome) for outcome in (receipt.urgent if isinstance(receipt, DeliveryReceipt) else ())]


def _ring_fact(outcome) -> dict:
    return {'kind': outcome.kind, 'status': outcome.status, 'text': urgent_outcome_text(outcome)}


def _merged_rings(before, after) -> list[dict]:
    best = {row['kind']: row for row in before}
    for row in after:
        known = best.get(row['kind'])
        if known is None or _RING_RANK.index(row['status']) > _RING_RANK.index(known['status']):
            best[row['kind']] = row
    return list(best.values())


# LLM: 每轮一项，只留最近 PENDING_NOTICES_MAX_COUNT 轮；轮次收口时已有的部分随终态进历史，之后到的由 history() 叠加显示。
# 函数用途: 在监控账上改写某一轮的通知结果，返回新的 attention。
def _with_outcome(attention, run_id, change) -> dict:
    outcomes = dict(attention.get('notice_outcomes') or {})
    entry = change(deepcopy(outcomes.pop(run_id, {'rings': {}, 'people': {}, 'told': []})))
    outcomes[run_id] = entry
    return {**attention, 'notice_outcomes': dict(list(outcomes.items())[-PENDING_NOTICES_MAX_COUNT:])}


# LLM: 创建人每轮最多各听到一次：自己的通知加急没打出去，和有人没通知到。提醒走监控原来的提醒渠道，它自己从不加急。
# 函数用途: 把没做到的事排成一条提醒；这一轮已经说过同一类就不再说。
def _tell_creator(job, attention, run_id, topic, text, now) -> dict:
    if not text or topic in attention['notice_outcomes'][run_id]['told']:
        return attention
    notice = {**_notice(UNREACHED_NOTICE, run_id, text, now), 'notice_id': f'unreached-{topic}-{run_id}'}
    attention = _with_outcome(attention, run_id, lambda entry: {**entry, 'told': [*entry['told'], topic]})
    return {**attention, 'notices': _bounded_notices(job, [*attention.get('notices', ()), notice], now)}


def record_rings(agent, run_id, job_id, notice, facts, *, now=None) -> bool:
    """记下一条通知的加急结果，返回有没有写进监控账。notice 说明是哪条：result 结果、failure 失败提醒、script:键 脚本自己发的。"""
    if not facts:
        return True
    clock = time.time() if now is None else now

    def update(job):
        attention = _with_outcome(dict(job.get('attention') or {}), run_id, lambda entry: {
            **entry, 'rings': {**entry['rings'], notice: _merged_rings(entry['rings'].get(notice, ()), facts)}})
        # 消息还没送达时原投递会继续重投，送达后再加急，这时谈不上加急失败。
        failed = '；'.join(row['text'] for row in facts if row['status'] not in ('confirmed', 'not_sent'))
        text = failed and f'监控「{monitor_name(job)}」{clock_text(clock)} 的通知已经发出，但{failed}。'
        return {**job, 'attention': _tell_creator(job, attention, run_id, 'rings', text, clock)}

    return _save(agent, job_id, update, clock)


# LLM: 账忙、配额不足或磁盘出错时，加急与转告的记录不能拖垮本轮或引起重发；没写成由调用方留着欠账，等原有的重投补写。
#   监控已经不在时没有账可写，也没有人要转告，算写完。日志只记类型，不含正文和收件人。
# 函数用途: 把一次改写提交到监控账，返回写成没有；done 为真的监控已经写过，不再写第二次。
def _save(agent, job_id, update, now, *, done=None) -> bool:
    from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
    from .repository import SchedulerNotFoundError, SchedulerRepositoryError

    repository = agent.scheduler_repository
    try:
        if done is None or not done(repository.get_job(job_id, include_deleted=True)):
            repository.update_job_attention(job_id, update, now=now)
        saved = True
    except (OSError, SchedulerRepositoryError, OwnerQuotaExceeded, OwnerQuotaUnavailable) as exc:
        _LOGGER.warning('MONITOR_NOTICE_REACH_NOT_SAVED job=%s error_type=%s', job_id, type(exc).__name__)
        saved = isinstance(exc, SchedulerNotFoundError)
    return saved


# LLM: 待办编号只由运行和脚本消息键推出：同一条通知发给几个目标、重投、崩溃后重来都是同一项；已经有结果的一轮不再排第二次。
#   text 只给没有这个功能的旧版本看：它会把这一项当普通提醒发给创建人，正好说明还有谁没通知到。
#   一个监控最多排 PENDING_NOTICES_MAX_COUNT 的一半，再多就放弃最早的一条并记下来，告诉创建人一共有多少轮没通知到，不会被合并掉而没有下文。
# 函数用途: 发主通知之前，为名单里的人排一条待办，返回有没有写进监控账；notify 不给时用监控自己的名单，没有名单就不做事。
def queue_people(agent, run, content, *, notify=None, attachments=(), key='', refused=(), now=None) -> bool:
    notify = run['delivery_extras'].get('notify') if notify is None else notify
    if not notify:
        return True
    clock = time.time() if now is None else now
    run_id = run['run_id']
    notice_id = f'people-{run_id}' + (f':{key}' if key else '')
    if attachments:
        content = f"{content}\n\n（附件 {'、'.join(attachments)} 没有随通知机器人发出，请向发起人索取。）".strip()
    people = [*({**person, 'status': 'pending'} for person in notify['people']), *refused]

    def queued(job):
        return (key in (notice_outcomes(job).get(run_id) or {}).get('people', {})
                or any(item['notice_id'] == notice_id for item in (job.get('attention') or {}).get('notices', ())))

    def update(job):
        if queued(job):
            return job
        attention = dict(job.get('attention') or {})
        waiting = [item for item in attention.get('notices', ()) if item['event'] == PEOPLE_NOTICE]
        if len(waiting) * 2 >= PENDING_NOTICES_MAX_COUNT:
            # 正在发的那条可能马上就送到，不能算作放弃。
            oldest = next(item for item in waiting if item['notice_id'] not in _SENDING.get(run['job_id'], ()))
            job = _settle_people(job, oldest, {}, clock, give_up='积压的通知太多，不再重试')
            attention = job['attention']
        text = (f"监控「{monitor_name(job)}」{clock_text(clock)} 的结果还没有通知到 "
                f"{'、'.join(person['label'] for person in people)}，请自己转告。")
        notice = {**_notice(PEOPLE_NOTICE, run_id, text, clock), 'notice_id': notice_id, 'run_id': run_id, 'key': key,
                  'content': content, 'urgent': list(notify.get('urgent', ())), 'people': people}
        return {**job, 'attention': {**attention, 'notices': _bounded_notices(
            job, [*attention.get('notices', ()), notice], clock)}}

    return _save(agent, run['job_id'], update, clock, done=queued)


def _digest(value) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


# LLM: 只提交、不等待。起不了线程或工位里抛出错误都只记类型：待办仍在账上，由后台扫描再交过来。
# 函数用途: 把一个监控到期的转告待办交给独立工位；已经有工位在处理时不重复交。
def submit_people_notices(agent, job_id, channels=None) -> None:
    from ..conversation.background_delivery import resolve_delivery_channels

    service, sending = resolve_delivery_channels(agent, channels), []
    if _SENDING.setdefault(job_id, sending) is not sending:
        return

    def done(future):
        _SENDING.pop(job_id, None)
        if future.exception() is not None:
            _LOGGER.warning('MONITOR_PEOPLE_NOTICE_DEFERRED job=%s error_type=%s', job_id, type(future.exception()).__name__)

    try:
        _SENDERS.submit(Context().run, send_people_notices, agent, job_id, service).add_done_callback(done)
    except RuntimeError as exc:
        _SENDING.pop(job_id, None)
        _LOGGER.warning('MONITOR_PEOPLE_NOTICE_DEFERRED job=%s error_type=%s', job_id, type(exc).__name__)


def send_people_notices(agent, job_id, service, *, now=None) -> None:
    """发完这个监控眼下到期的全部转告；每发完一条就记账，途中新排的也一起发，最后把没做到的告诉创建人。"""
    from ..conversation.background_delivery import flush_attention

    repository = agent.scheduler_repository
    while True:
        clock = time.time() if now is None else now
        job = repository.get_job(job_id, include_deleted=True)
        due = pending_people_notices(job, now=clock)
        if not due:
            break
        item = due[0]
        _SENDING.get(job_id, [])[:] = [item['notice_id']]
        sent = _send_notice(agent, service, job, item)
        repository.update_job_attention(
            job_id, lambda current, item=item, sent=sent, clock=clock: _settle_people(current, item, sent, clock), now=clock)
    flush_attention(agent, job_id, now=now, channels=service)


# LLM: 使用权每次发送前都重新核对，被收回时一个都不发。群监控没有正在说话的人，按创建人核对。
# 函数用途: 把一条待办发给还没有结果的每个人，返回各人的结果。
def _send_notice(agent, service, job, notice) -> dict[str, dict]:
    from ..adapter import feishu_people

    waiting = [person for person in notice['people'] if person['status'] == 'pending']
    allowed, reason = feishu_people.notify_access(_CreatorView(agent, job))
    if not allowed:
        return {person['union_id']: {'status': 'refused', 'reason': reason} for person in waiting}
    return {person['union_id']: _send_person(service, notice, person) for person in waiting}


class _CreatorView:
    """轮次之外没有正在说话的人；核对使用权时以监控创建人的身份看同一个 agent。"""

    def __init__(self, agent, job):
        from ..conversation.host_actor import HostChannelActor

        creator = job.get('creator') or {}
        actor = HostChannelActor(
            owner_id=agent.home_paths.owner_id, source_thread_id=job.get('source_thread_id') or job['thread_id'],
            entry_request_id=job['job_id'], channel=creator['channel'], conversation_id='', actor_id=creator['actor_id'],
        ) if creator.get('actor_id') else None
        self._agent, self._current_run_params = agent, SimpleNamespace(host_channel_actor=actor)

    def __getattr__(self, name):
        return getattr(self._agent, name)


# LLM: 投递键只由待办编号和人推出，重试、重启、并发工位都落到同一条宿主投递记录：已发的不再发，加急过的不再加急。
# 函数用途: 发给一个人并返回结果：sent 已发出，refused 不能发，pending 待重试。
def _send_person(service, notice, person) -> dict:
    context = DeliveryContext(channel=NOTIFY_CHANNEL, target=person['union_id'], mode='proactive', task_id=notice['run_id'],
                              idempotency_key=f"{notice['notice_id']}:{_digest(person['union_id'])}", hold_recipient_rejection=True)
    try:
        receipt = service.deliver(context, ReplyEnvelope(content=notice['content'], urgent=tuple(notice['urgent'])))
    except (OSError, RuntimeError, ValueError) as exc:
        return {'status': 'pending', 'reason': f'发送出错（{type(exc).__name__}）'}
    if receipt.delivery_status == 'sent':
        return {'status': 'sent', 'reason': '', **({'rings': ring_facts(receipt)} if notice['urgent'] else {})}
    if receipt.error_code == 'CHANNEL_RECIPIENT_REJECTED':
        return {'status': 'refused', 'reason': '通知机器人发不到这个人（不在它的可用范围内，或已离职）'
                if receipt.provider_code is None else urgent_reason_text(receipt.provider_code)}
    if receipt.delivery_status in ('rejected', 'not_applicable', 'suppressed'):
        return {'status': 'refused', 'reason': f'通知机器人发不了这条消息（{receipt.error_code or receipt.delivery_status}）'}
    return {'status': 'pending', 'reason': '飞书没有确认收到' if receipt.delivery_status == 'unknown'
            else f'通知机器人暂时发不出去（{receipt.error_code}）'}


# LLM: 没发出去的沿原提醒的退避重试，到 NOTICE_ATTEMPTS_MAX_COUNT 次（约两小时）为止；已有结果的人不再发。
#   记结果和撤待办在同一次写账里：崩溃后要么还是待办，要么已有结果，不会两头落空。
# 函数用途: 把这次的结果并进一条待办和这一轮的记录；全部有结果后撤下待办，有人没通知到就告诉创建人。
def _settle_people(job, item, sent, now, *, give_up='') -> dict:
    attention = dict(job.get('attention') or {})
    notices = list(attention.get('notices', ()))
    current = next((row for row in notices if row['notice_id'] == item['notice_id']), None)
    if current is None:
        # 刚读出来就被别处当作积压放弃了：以真的送达为准，把记录改回来。
        return {**job, 'attention': _delivered_after_all(attention, item, sent)}
    rows = [{**person, **sent.get(person.get('union_id'), {})} for person in current['people']]
    state = _retry_state(current, 'failed', now)
    final = (bool(give_up) or state['attempts'] >= NOTICE_ATTEMPTS_MAX_COUNT
             or all(row['status'] != 'pending' for row in rows))
    if final:
        rows = [{**row, 'status': 'failed', 'reason': give_up or row['reason']} if row['status'] == 'pending' else row for row in rows]
    public = [{key: row[key] for key in ('label', 'status', 'reason', 'rings') if row.get(key)} for row in rows]
    attention = _with_outcome(attention, current['run_id'], lambda entry: {
        **entry, 'people': {**entry['people'], current['key']: public}})
    attention['notices'] = [{**row, **state, 'people': rows} if row is current else row
                            for row in notices if row is not current or not final]
    if final:
        attention = _tell_unreached(job, attention, current, rows, now)
    return {**job, 'attention': attention}


# 函数用途: 把一条已被放弃、其实送到了的转告改记为送达，并从没通知到的轮数里减去。
def _delivered_after_all(attention, item, sent) -> dict:
    reached = {person['label']: result for person in item['people']
               if (result := sent.get(person.get('union_id'), {})).get('status') == 'sent'}
    rows = notice_outcomes({'attention': attention}).get(item['run_id'], {'people': {}})['people'].get(item['key'])
    if not reached or not rows:
        return attention
    fixed = [{'label': row['label'], **{key: value for key, value in reached[row['label']].items() if value}}
             if row['label'] in reached else row for row in rows]
    attention = _with_outcome(attention, item['run_id'], lambda entry: {**entry, 'people': {**entry['people'], item['key']: fixed}})
    missed = attention.get('people_missed')
    if missed and all(row['status'] == 'sent' for row in fixed):
        attention['people_missed'] = {**missed, 'rounds': missed['rounds'] - 1}
    return attention


# LLM: 通知机器人停几个小时，每轮说一次就是刷屏。同样的人因同样的原因连续没通知到，第 1 轮马上说并说明以后不逐轮说，
#   满 16、256… 轮各补一次已有多少轮，恢复时说总数。发不出去和因积压放弃算同一个原因；被拒绝的按原因分，人或原因变了马上再说。
# 函数用途: 一条转告有了最终结果后，决定这时要不要告诉创建人、说哪几轮。
def _tell_unreached(job, attention, item, rows, now) -> dict:
    run_id = item['run_id']
    if 'people' in attention['notice_outcomes'][run_id]['told']:
        return attention
    missed = [row for row in rows if row['status'] != 'sent']
    rings = [(row, ring) for row in rows if row['status'] == 'sent' for ring in row.get('rings', ()) if ring['status'] != 'confirmed']
    known = attention.get('people_missed') or {}
    if not missed and not rings:
        attention = {key: value for key, value in attention.items() if key != 'people_missed'}
        text = known.get('rounds', 0) > known.get('said', 0) and (
            f"监控「{monitor_name(job)}」从 {clock_text(known['since'])} 起共有 {known['rounds']} 轮的结果没有通知到 {known['names']}，"
            '现在通知机器人恢复了。需要的话请转告。')
        return _tell_creator(job, attention, run_id, 'people', text, now)
    cause = [*([row['label'], row['reason'] if row['status'] == 'refused' else ''] for row in missed),
             *([row['label'], ring['kind'], ring['status']] for row, ring in rings)]
    if known.get('cause') != cause:
        known = {'cause': cause, 'since': item['created_at'], 'rounds': 0, 'said': 0,
                 'names': '、'.join(dict.fromkeys(row['label'] for row in [*missed, *(row for row, _ring in rings)]))}
    rounds = known['rounds'] + 1
    said = rounds if rounds in (1, 16, 256, 4096) else known['said']
    attention = {**attention, 'people_missed': {**known, 'rounds': rounds, 'said': said}}
    when = f"{clock_text(item['created_at'])} 的结果" if rounds == 1 else f"从 {clock_text(known['since'])} 起已有 {rounds} 轮的结果"
    lines = [f"没有通知到 {'、'.join(row['label'] for row in missed if row['reason'] == reason)}：{reason}"
             for reason in dict.fromkeys(row['reason'] for row in missed)]
    lines.extend(f"{row['label']} 已通知，但{ring['text']}" for row, ring in rings)
    text = said == rounds and (f"监控「{monitor_name(job)}」{when}，通知机器人{'；'.join(lines)}。"
                               '你自己的通知和后续轮次不受影响，需要的话请转告；一直这样时不逐轮提醒，恢复后告诉你一共几轮。')
    return _tell_creator(job, attention, run_id, 'people', text, now)


# LLM: 只认带有本轮编号的失败提醒：监控没有要求失败也加急时，排提醒的一方不会写上编号。
# 函数用途: 返回一条监控提醒要带的加急；不是要加急的失败提醒时为空。
def failure_ring_fields(agent, job, item, context) -> dict:
    return ring_fields(agent, job, context, (job.get('delivery_extras') or {}).get('urgent')) if item.get('run_id') else {}


def outcome_text(outcome) -> str:
    """一轮的加急和转告结果，写成历史里的一句话；没有这些结果时为空。"""
    if not outcome:
        return ''
    parts = []
    for notice, rows in outcome['rings'].items():
        name = {'result': '', 'failure': '失败提醒的'}.get(notice, '脚本消息的')
        parts.extend(name + row['text'] for row in rows)
    for rows in outcome['people'].values():
        for row in rows:
            state = {'sent': '已通知', 'pending': '这一轮结束时还没有发到'}.get(row['status'], '没有通知到')
            detail = '，'.join([*([row['reason']] if row.get('reason') else []), *(ring['text'] for ring in row.get('rings', ()))])
            parts.append(f"通知机器人：{row['label']} {state}" + (f'（{detail}）' if detail else ''))
    return '；'.join(parts)


# LLM: 名单只由监控定义决定。脚本写了名单外的人时，消息照发给名单里的人，多写的人记为没通知并告诉创建人，绝不去查找或联系；
#   脚本可能写手机号或邮箱，记录里只留第几个和尾号。
# 函数用途: 按脚本消息里的 notify 挑出监控名单里的人，返回要发的名单和没有通知的人。
def _script_people(run, wanted) -> tuple[dict, list[dict]]:
    listed = ((run.get('delivery_extras') or {}).get('notify') or {}).get('people', [])
    names = wanted.get('people', [person['label'] for person in listed])
    refused = [{'label': ref_text(names, name), 'status': 'refused', 'reason': '不在这个监控的通知名单里，脚本不能加新的人'}
               for name in names if name not in {person['label'] for person in listed}]
    if not names:
        refused = [{'label': '其他人', 'status': 'refused', 'reason': '这个监控没有设置通知名单，脚本不能自己加人'}]
    return {'people': [person for person in listed if person['label'] in names], 'urgent': wanted.get('urgent', [])}, refused


@dataclass(frozen=True)
class ScriptReach:
    """固定脚本自己发的一条消息要的加急和转告；run 为空表示脚本不是在监控里跑。"""

    agent: object
    run: dict | None
    key: str

    @classmethod
    def of(cls, agent, task_id, request_key):
        from .effect_scope import _canonical_scheduled_root

        return cls(agent, agent.scheduler_repository.get_active_run(_canonical_scheduled_root(task_id)), _digest(request_key))

    def ring_fields(self, kinds) -> dict:
        """群里只提醒这次运行的发起人，监控里就是创建人；单聊提醒收件人本人。"""
        actor = self.agent._current_run_params.host_channel_actor
        group = self.agent.home_paths.owner_kind == 'group' and actor is not None
        return {'urgent': tuple(kinds), 'urgent_people': (actor.actor_id,) if group else ()} if kinds else {}

    # LLM: 脚本的消息在本轮中间发出，没有冻结重投可以补账。账写不进去时不留暗账：直接在这条消息和脚本回执里说谁没通知到。
    # 函数用途: 把同一条消息转告监控名单里的人；返回要发的正文和放进脚本回执的一句说明。
    def queue_people(self, wanted, message, attachments) -> tuple[str, dict]:
        if self.run is None:
            return message, {'notify': '没有转告别人：notify 只在监控里有效，名单由监控设置。'}
        people, refused = _script_people(self.run, wanted)
        names = '、'.join(person['label'] for person in people['people'])
        if not queue_people(self.agent, self.run, message, notify=people, attachments=[item.name for item in attachments],
                            key=self.key, refused=refused):
            missed = f"没有通知到 {names or '其他人'}：监控账暂时写不进去"
            return f'{message}\n\n（{missed}，请自己转告。）'.strip(), {'notify': missed}
        parts = [f'已交给通知机器人：{names}'] if names else []
        return message, {'notify': '；'.join([*parts, *(f"没有转告 {row['label']}：{row['reason']}" for row in refused)])}

    def finish(self, facts) -> None:
        """主消息发完之后，记下它的加急结果，并开始转告。"""
        if self.run is not None:
            record_rings(self.agent, self.run['run_id'], self.run['job_id'], f'script:{self.key}', facts)
            submit_people_notices(self.agent, self.run['job_id'])


__all__ = [
    'RESULT_NOTICE_KEY',
    'failure_ring_fields',
    'outcome_text',
    'ScriptReach',
    'finish_result_notice',
    'monitor_debt',
    'pay_frozen_debt',
    'queue_people',
    'record_rings',
    'result_ring_fields',
    'result_run',
    'ring_facts',
    'ring_fields',
    'send_people_notices',
    'submit_people_notices',
]
