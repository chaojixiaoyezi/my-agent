# 模块用途: 监控的"需处理事项"（attention）：结果未确认的轮次、同因失败合并提醒、同因退避与可选暂停（P0-3）。
#   只在原终态事务里改 job 的结构化字段；通知正文在事务外经原投递服务发送，失败只计次，永远在 /status 可见。
from __future__ import annotations

import time
import uuid
from copy import deepcopy

from .schedule import ScheduleValidationError

# 平台默认：首次失败/首次未确认按原因各提醒一次，恢复提醒一次；同因第 3 次起退避（翻倍，封顶 1800 秒）；默认不自动暂停。
NOTICE_POLICY_DEFAULTS = {'notify_on_failure': True, 'notify_on_uncertain': True, 'notify_on_recovery': True,
                          'same_cause_backoff_after': 3, 'same_cause_backoff_cap_seconds': 1800,
                          'same_cause_pause_after': 0}
# 每个监控最多保留的未裁决"结果未确认"轮次；更早的只计数，完整记录仍在 history。
UNCERTAIN_ITEMS_LIMIT = 16
# 每个监控最多排队的待发提醒；发送最多尝试的次数（之后只在 /status 显示）。
PENDING_NOTICES_LIMIT = 8
NOTICE_ATTEMPTS_LIMIT = 5
# 业务部分成功（foreach 部分条目失败）的结构化标记；集成时接 PB 的准确字段名。
# foreach 部分失败（PB：运行 failed，失败项单列）是业务结果，不计入同因退避，也不记为未确认轮次。
PARTIAL_RESULT_CODE = 'WORKFLOW_BATCH_PARTIAL_FAILURE'
_NON_BUSINESS_TRIGGERS = frozenset({'failure_investigation', 'workflow_adoption'})


# 函数用途: 校验 notice_policy；未知字段、类型或越界都拒绝，并说明允许的字段与范围。
def normalize_notice_policy(value) -> dict:
    if value is None:
        return dict(NOTICE_POLICY_DEFAULTS)
    if not isinstance(value, dict) or set(value) - set(NOTICE_POLICY_DEFAULTS):
        raise ScheduleValidationError(f'notice_policy 只支持字段 {sorted(NOTICE_POLICY_DEFAULTS)}')
    result = {**NOTICE_POLICY_DEFAULTS, **value}
    for key in ('notify_on_failure', 'notify_on_uncertain', 'notify_on_recovery'):
        if type(result[key]) is not bool:
            raise ScheduleValidationError(f'notice_policy.{key} 必须是 true 或 false')
    limits = {'same_cause_backoff_after': (0, 100), 'same_cause_backoff_cap_seconds': (60, 86400),
              'same_cause_pause_after': (0, 100)}
    for key, (low, high) in limits.items():
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ScheduleValidationError(f'notice_policy.{key} 必须是 {low} 到 {high} 的整数（0 表示关闭）'
                                          if low == 0 else f'notice_policy.{key} 必须是 {low} 到 {high} 的整数')
    return result


def _effective_policy(job) -> dict:
    try:
        return normalize_notice_policy(job.get('notice_policy'))
    except ScheduleValidationError:
        return dict(NOTICE_POLICY_DEFAULTS)


# 函数用途: 业务部分成功不计入失败退避（PB 把 foreach 部分失败标成显式状态后在集成时接入同一标记）。
def is_partial_result(run) -> bool:
    outcome = run.get('target_outcome') if isinstance(run.get('target_outcome'), dict) else {}
    facts = _response_facts(run)
    return PARTIAL_RESULT_CODE in (run.get('error_code'), outcome.get('error_code'), facts.get('error_code'),
                                   facts.get('reported_error_code'))


def _outcome(run) -> dict:
    return run.get('target_outcome') if isinstance(run.get('target_outcome'), dict) else {}


# 函数用途: 本轮是否以"结果未确认"结束（直接执行的目标回执或 LLM 轮的未确认收口码）。
def run_is_uncertain(run) -> bool:
    outcome = _outcome(run)
    if run.get('error_code') in ('SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN', 'TOOL_OPERATION_OUTCOME_UNKNOWN',
                                 'WORKFLOW_RECONCILIATION_REQUIRED'):
        return True
    return outcome.get('effect_outcome') == 'unknown' and outcome.get('reason_code') != 'prior_run_unsettled'


def _response_facts(run) -> dict:
    import json

    for raw in (_outcome(run).get('response'), run.get('response')):
        if isinstance(raw, str) and raw.startswith('{'):
            try:
                value = json.loads(raw)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return {}


# 函数用途: 同因键：错误码 + 失败步骤/规则；被前置运行挡住时按那次运行区分。
def failure_cause_key(run) -> str:
    outcome = _outcome(run)
    if outcome.get('reason_code') == 'prior_run_unsettled':
        return f"prior_run_unsettled:{outcome.get('running_run_id') or ''}"
    facts = _response_facts(run)
    step = str(facts.get('failed_step_id') or (facts.get('failed_step') or {}).get('step_id') or run.get('rule_id') or '')
    code = str(facts.get('reported_error_code') or run.get('error_code') or 'UNKNOWN')
    return f"{'effect_unknown' if run_is_uncertain(run) else 'failed'}:{code}:{step}"


def _interval_seconds(schedule) -> int:
    if isinstance(schedule, dict) and schedule.get('kind') == 'every' and type(schedule.get('every_seconds')) is int:
        return max(60, schedule['every_seconds'])
    return 300


def _notice(event, cause_key, text, now) -> dict:
    return {'notice_id': uuid.uuid4().hex[:12], 'event': event, 'cause_key': cause_key, 'text': text,
            'created_at': now, 'attempts': 0, 'status': 'pending'}


def _name(job) -> str:
    return str(job.get('name') or job.get('alias') or job.get('job_id') or '')[:60]


def _ref(job) -> str:
    return str(job.get('alias') or job.get('job_id') or '')


def _clock(now) -> str:
    return time.strftime('%m-%d %H:%M', time.localtime(now))


def _uncertain_text(job, item, facts) -> str:
    target = item.get('workflow_run_id') or item.get('scheduler_run_id')
    text = (f"监控「{_name(job)}」{_clock(item['at'])} 这一轮结果未确认（运行 {target}）：可能已经产生外部效果，"
            f"系统不会自动重做，后续轮次照常执行。请决定：/schedule settle {_ref(job)} done（已发生）| not_done（未发生）"
            f"| redo（重做一次）。")
    script_id = str(facts.get('script_id') or '')
    if facts.get('script_effects') in ('', 'undeclared') and script_id:
        text += f" 脚本 {script_id} 还没声明副作用，请让助手补声明：scripts update script_id={script_id} effects=...。"
    return text


# 函数用途: 在原终态事务内更新 job 的 attention、同因计数、退避与可选暂停；纯函数，返回新 job。
def apply_attention(job: dict, run: dict, *, now: float) -> dict:
    status = str(run.get('status') or '')
    if str(run.get('trigger') or '') in _NON_BUSINESS_TRIGGERS or status not in ('done', 'failed', 'unknown'):
        return job
    policy = _effective_policy(job)
    updated = dict(job)
    attention = deepcopy(job.get('attention')) if isinstance(job.get('attention'), dict) else {}
    episode = attention.get('episode') if isinstance(attention.get('episode'), dict) else {}
    notices = [item for item in attention.get('notices', []) if isinstance(item, dict)]
    if status == 'done':
        if episode and policy['notify_on_recovery']:
            notices.append(_notice('recovered', episode.get('cause_key', ''),
                f"监控「{_name(job)}」已恢复正常（此前同一原因失败 {episode.get('count', 0)} 次，自 {_clock(episode.get('since', now))} 起）。", now))
        attention.pop('episode', None)
    else:
        if is_partial_result(run):
            return job
        cause = failure_cause_key(run)
        if episode.get('cause_key') == cause:
            episode = {**episode, 'count': int(episode.get('count') or 0) + 1, 'last_at': now}
        else:
            episode = {'cause_key': cause, 'count': 1, 'since': now, 'last_at': now,
                       'error_code': str(run.get('error_code') or '')}
        attention['episode'] = episode
        uncertain = run_is_uncertain(run)
        facts = _response_facts(run)
        if uncertain:
            items = [item for item in attention.get('uncertain', []) if isinstance(item, dict)]
            item = {'scheduler_run_id': str(run.get('run_id') or ''), 'rule_id': str(run.get('rule_id') or ''),
                    'workflow_run_id': str(facts.get('workflow_run_id') or ''), 'cause_key': cause, 'at': now,
                    'script_effects': str(facts.get('script_effects') or ''), 'decision': None}
            items.append(item)
            if len(items) > UNCERTAIN_ITEMS_LIMIT:
                attention['uncertain_overflow'] = int(attention.get('uncertain_overflow') or 0) + len(items) - UNCERTAIN_ITEMS_LIMIT
                items = items[-UNCERTAIN_ITEMS_LIMIT:]
            attention['uncertain'] = items
        if episode['count'] == 1:
            if uncertain and policy['notify_on_uncertain']:
                notices.append(_notice('uncertain', cause, _uncertain_text(job, item, facts), now))
            elif not uncertain and policy['notify_on_failure']:
                blocked = cause.startswith('prior_run_unsettled:')
                notices.append(_notice('blocked' if blocked else 'first_failure', cause, (
                    f"监控「{_name(job)}」本轮被跳过：工作流的上一次运行 {cause.partition(':')[2]} 还在等人工输入或审核，"
                    "处理前每一轮都会被跳过（同一原因不再重复提醒）。" if blocked else
                    f"监控「{_name(job)}」执行失败（{run.get('error_code') or '未知原因'}）："
                    f"{str(run.get('error_message') or '')[:160]}。后续轮次照常执行，同一原因再失败不重复提醒，连续 3 次起自动拉长间隔。"), now))
        _apply_backoff(updated, run, policy, episode['count'], now)
        pause_after = policy['same_cause_pause_after']
        if pause_after and episode['count'] >= pause_after and updated.get('status') == 'active':
            updated.update(status='paused', paused_at=now, paused_reason='same_cause_failures')
            notices.append(_notice('paused', cause, f"监控「{_name(job)}」同一原因连续失败 {episode['count']} 次，已按设置暂停。"
                                   f"恢复：/schedule resume {_ref(job)}", now))
    attention['notices'] = notices[-PENDING_NOTICES_LIMIT:]
    attention['updated_at'] = now
    updated['attention'] = attention
    return updated


def _apply_backoff(job, run, policy, count, now) -> None:
    start = policy['same_cause_backoff_after']
    if not start or count < start:
        return
    explicit = (job.get('policy') or {}).get('failure_backoff_seconds') if isinstance(job.get('policy'), dict) else 0
    if explicit:
        return  # 用户显式配置的失败退避优先
    rules = job.get('rules')
    rule = next((item for item in rules if item.get('id') == run.get('rule_id')), None) if isinstance(rules, list) else None
    schedule = (rule or job).get('schedule')
    delay = min(policy['same_cause_backoff_cap_seconds'], _interval_seconds(schedule) * 2 ** (count - start + 1))
    until = now + delay
    if rule is not None:
        job['rules'] = [{**item, 'backoff_until': max(float(item.get('backoff_until') or 0), until)}
                        if item is rule else item for item in rules]
    else:
        job['backoff_until'] = max(float(job.get('backoff_until') or 0), until)


# 函数用途: 给 /status 的有界摘要：只读 job 字段，不扫运行。
def monitor_attention_facts(jobs) -> list[dict]:
    facts = []
    for job in jobs:
        attention = job.get('attention') if isinstance(job.get('attention'), dict) else {}
        open_items = [item for item in attention.get('uncertain', []) if isinstance(item, dict) and item.get('decision') is None]
        episode = attention.get('episode') if isinstance(attention.get('episode'), dict) else {}
        undelivered = [item for item in attention.get('notices', []) if isinstance(item, dict)]
        if not (open_items or episode or job.get('paused_reason') == 'same_cause_failures'):
            continue
        facts.append({'job_ref': _ref(job), 'name': _name(job), 'uncertain_open': len(open_items),
                      'oldest_uncertain_at': min((item['at'] for item in open_items), default=0),
                      'failure_count': int(episode.get('count') or 0), 'since': episode.get('since', 0),
                      'cause_key': episode.get('cause_key', ''), 'paused': job.get('status') == 'paused',
                      'pending_notices': len(undelivered)})
    return facts


# 函数用途: 在原投递服务上发送待发提醒（事务外，不持锁）；返回 {notice_id: 投递状态}。
def send_attention_notices(agent, job) -> dict[str, str]:
    from ..conversation.background_routing import (
        BackgroundRouteDependencies,
        resolve_background_route,
    )
    from ..conversation.channels import DeliveryContext, ReplyEnvelope

    attention = job.get('attention') if isinstance(job.get('attention'), dict) else {}
    pending = [item for item in attention.get('notices', []) if isinstance(item, dict) and item.get('status') == 'pending']
    service = getattr(agent, 'delivery_service', None)
    if not pending or service is None:
        return {}
    thread = agent.conversation_store.threads.load(str(job.get('thread_id') or ''))
    if thread is None:
        return {item['notice_id']: 'no_route' for item in pending}
    channel, target = resolve_background_route(BackgroundRouteDependencies(
        load_thread=lambda _key: thread, owner_paths=lambda: (), owner_identity=lambda: ('', '')), thread.thread_id)
    results = {}
    for item in pending:
        context = DeliveryContext(channel=channel, target=target, thread_id=thread.thread_id, task_id=str(job['job_id']),
                                  mode='proactive', idempotency_key=f"monitor-attention:{job['job_id']}:{item['notice_id']}")
        try:
            receipt = service.deliver(context, ReplyEnvelope(content=item['text']))
            results[item['notice_id']] = str(getattr(receipt, 'delivery_status', '') or 'failed')
        except (OSError, RuntimeError, ValueError) as exc:
            results[item['notice_id']] = f'failed:{type(exc).__name__}'
    return results


# 函数用途: 把发送结果写回同一 job：已送达的移出待发；失败计次，超过上限标 undelivered（仍在 /status 显示）。
def record_notice_results(job: dict, results: dict[str, str], *, now: float) -> dict:
    attention = deepcopy(job.get('attention')) if isinstance(job.get('attention'), dict) else {}
    kept, sent = [], []
    for item in attention.get('notices', []):
        status = results.get(item.get('notice_id'))
        if status is None:
            kept.append(item)
        elif status == 'sent':
            sent.append({'event': item['event'], 'cause_key': item['cause_key'], 'at': now})
        else:
            attempts = int(item.get('attempts') or 0) + 1
            kept.append({**item, 'attempts': attempts, 'last_status': status,
                         'status': 'undelivered' if attempts >= NOTICE_ATTEMPTS_LIMIT else 'pending'})
    attention['notices'] = kept
    if sent:
        attention['last_sent'] = sent[-1]
    return {**job, 'attention': attention}


# 函数用途: 记录用户/agent 对某个未确认轮次的裁决（只改 attention，原运行由 workflows settle 收口）。
def record_uncertain_decision(job: dict, index: int, decision: str, *, now: float) -> dict:
    attention = deepcopy(job.get('attention')) if isinstance(job.get('attention'), dict) else {}
    items = attention.get('uncertain', [])
    items[index] = {**items[index], 'decision': decision, 'decided_at': now}
    return {**job, 'attention': attention}


# 函数用途: 事务外发送某监控的待发提醒并写回结果；任何失败只记日志，提醒仍留在 attention 供 /status 展示与下次重试。
def flush_attention(agent, job_id: str) -> None:
    import logging

    repository = getattr(agent, 'scheduler_repository', None)
    if repository is None or not job_id:
        return
    try:
        job = repository.get_job(job_id, include_deleted=True)
        results = send_attention_notices(agent, job)
        if results:
            repository.update_job_attention(job_id, lambda current: record_notice_results(current, results, now=time.time()))
    except Exception as exc:  # noqa: BLE001 - 提醒是附加能力，失败不能影响原轮次收口
        logging.getLogger(__name__).warning('MONITOR_ATTENTION_NOTICE_DEFERRED job=%s error_type=%s', job_id, type(exc).__name__)


# 用户可读的裁决词与 workflows settle_run 的 decision 一一对应。
SETTLE_WORDS = {'done': 'confirm_done', 'not_done': 'confirm_not_done', 'redo': 'redo'}


# 斜杠命令来自用户本人（TUI/飞书），redo 视为用户前台发起；多个待裁决轮次必须带序号，不替用户挑选。
# 函数用途: 处理 /schedule settle：对监控的一个未确认轮次记录裁决，工作流运行经 workflows settle_run 收口。
def settle_monitor_occurrence(agent, repository, job, word: str, number: int | None, *, channel: str = '') -> dict:
    from pathlib import Path

    from ..tooling.workflows_tool import WorkflowsTool
    from ..workflows.business_scope import WorkflowPolicyRefusal

    attention = job.get('attention') if isinstance(job.get('attention'), dict) else {}
    open_items = [item for item in attention.get('uncertain', []) if isinstance(item, dict) and item.get('decision') is None]
    if not open_items:
        return {'ok': False, 'error_code': 'SCHEDULE_NO_UNSETTLED_OCCURRENCE',
                'text': '这个监控没有待裁决的未确认轮次；用 /schedule history 查看最近执行。'}
    listing = '；'.join(f"{index}. {_clock(item['at'])} 运行 {item.get('workflow_run_id') or item.get('scheduler_run_id')}"
                       for index, item in enumerate(open_items, 1))
    if number is None and len(open_items) > 1 or number is not None and not 1 <= number <= len(open_items):
        return {'ok': False, 'error_code': 'SCHEDULER_ARGUMENTS_INVALID',
                'text': f"有 {len(open_items)} 个待裁决轮次：{listing}。请带序号，例如 /schedule settle {_ref(job)} {word} 1。"}
    item = open_items[(number or 1) - 1]
    decision = SETTLE_WORDS[word]
    redo, already = None, False
    if item.get('workflow_run_id'):
        home = agent.home_paths
        tool = WorkflowsTool(Path(home.owner_home_dir), owner_id=getattr(home, 'owner_id', ''))
        try:
            receipt = tool._settle_run({'workflow_run_id': item['workflow_run_id'], 'decision': decision},
                                       foreground_user=True, channel=channel or 'slash_command')
            redo = receipt.get('redo')
        except WorkflowPolicyRefusal as exc:
            if exc.code != 'WORKFLOW_RUN_NOT_UNSETTLED':
                return {'ok': False, 'error_code': exc.code, 'text': str((exc.details or {}).get('next_action') or exc.code)}
            already = True
    elif decision == 'redo':
        return {'ok': False, 'error_code': 'WORKFLOW_SETTLE_DECISION_INVALID',
                'text': f"这一轮不是工作流运行，不能按原输入重做；需要再跑一轮请用 /schedule run {_ref(job)}。"}
    run_id = item.get('scheduler_run_id')

    def mark(current):
        changed = deepcopy(current.get('attention') or {})
        changed['uncertain'] = [{**entry, 'decision': 'settled_elsewhere' if already else decision, 'decided_at': time.time(), 'decided_via': channel or 'slash_command'}
                                if isinstance(entry, dict) and entry.get('scheduler_run_id') == run_id and entry.get('decision') is None
                                else entry for entry in changed.get('uncertain', [])]
        return {**current, 'attention': changed}

    repository.update_job_attention(job['job_id'], mark)
    words = {'confirm_done': '已记录为"已发生"', 'confirm_not_done': '已记录为"未发生/接受不确定"', 'redo': '已按原输入另起一次新运行'}
    text = f"监控「{_name(job)}」{_clock(item['at'])} 那一轮：{words[decision]}。"
    if already:
        text = f"监控「{_name(job)}」{_clock(item['at'])} 那一轮已经裁决过，本次未改动、未重做；已从待处理列表移除。"
    if redo:
        text += f"新运行 {redo.get('workflow_run_id') or '未启动'}（{redo.get('status') or '已受理'}）。"
    return {'ok': True, 'decision': decision, 'workflow_run_id': item.get('workflow_run_id', ''), 'redo': redo, 'text': text}
