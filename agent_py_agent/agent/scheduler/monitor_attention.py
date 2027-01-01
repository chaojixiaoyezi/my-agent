# 模块用途: 监控的"需处理事项"（attention）：结果未确认的轮次、同因失败合并提醒、同因退避与可选暂停（P0-3）。
#   只在原终态事务里改 job 的结构化字段；通知正文在事务外经原投递服务发送，失败按目的地退避，恢复时沿用原投递键。
from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass

from .watchdog import (
    ESCALATION_COUNT,
    PICKUP_COOLDOWN_SECONDS,
    RUN_BUDGET_CODE,
    STALL_CODE,
    STALL_DECISIONS,
    current_pickup_notice,
    next_notice_time,
    pickup_streak,
)


# 本模块是调度记账的叶子模块（不反向依赖 scheduler 其它模块，避免进入运行时导入环）；ValueError 子类，调用方按 ValueError 拒绝。
class NoticePolicyError(ValueError):
    pass

# 平台默认：首次失败/首次未确认按原因各提醒一次，恢复提醒一次；同因第 3 次起退避（翻倍，封顶 1800 秒）；默认不自动暂停。
NOTICE_POLICY_DEFAULTS = {'notify_on_failure': True, 'notify_on_uncertain': True, 'notify_on_recovery': True,
                          'same_cause_backoff_after': 3, 'same_cause_backoff_cap_seconds': 1800,
                          'same_cause_pause_after': 0}
NOTICE_SWITCHES = ('notify_on_failure', 'notify_on_recovery')
# 每个监控最多保留的未裁决"结果未确认"轮次；更早的只计数，完整记录仍在 history。
UNCERTAIN_MAX_ENTRIES = 16
# 每个监控最多排队的待发提醒条数。
PENDING_NOTICES_MAX_COUNT = 32
# 只封顶退避计数，达到上限后仍按最长间隔重试。
NOTICE_ATTEMPTS_MAX_COUNT = 9
# 持续失败时最多等两小时；重连和本人新消息可以提前唤起。
NOTICE_RETRY_CAP_SECONDS = 7200
# 升级时仅逐条恢复最近一周耗尽重试的旧提醒；新版持续重试不受此限。
LEGACY_NOTICE_REPLAY_SECONDS = 7 * 86400
# foreach 部分失败（PB：运行 failed，失败项单列）是业务结果，不计入同因退避，也不记为未确认轮次。
PARTIAL_RESULT_CODE = 'WORKFLOW_BATCH_PARTIAL_FAILURE'
# 调度恢复给"执行者进程已死亡"的轮次记的收口码（recovery.settle_dead_run）：这一轮被打断，结果未确认。
RUNNER_DIED_CODE = 'SCHEDULER_RUNNER_DIED'
WAKE_QUARANTINED_CODE = 'SCHEDULER_WAKE_QUARANTINED'
THREAD_UNAVAILABLE_CODE = 'SCHEDULER_THREAD_UNAVAILABLE'
ORIGIN_UNAVAILABLE_TEXT = '无法核实原聊天，本轮未执行，请在原聊天中重新设置监控。'
# 重启打断的轮次按已做完的部分结束时的收口原因：正文已写清做了什么，只告诉创建人一句，不计失败、不改后续轮次。
ROUND_CUT_OFF_REASON = 'round_cut_off_by_restart'
# 网关正常停止（SIGTERM、重启、部署）时本轮目标已开工被中断、回到队列；重新领取时不重跑，按此码收口：结果未确认。
STOP_INTERRUPTED_CODE = 'SCHEDULED_TASK_INTERRUPTED'
# 已请求停止、但执行进程/工具的退出在停止重试退避到上限后仍无法确认的轮次：调度自行结清（dispatch.settle_unconfirmed_cancellation），
#   结果未确认、不自动重做，后续轮次照常派发。
CANCEL_UNCONFIRMED_CODE = 'SCHEDULER_CANCEL_CLEANUP_UNCONFIRMED'
# 调度恢复归档无 error_code 的旧活动 status="unknown" 行时赋予的收口码（recovery.settle_dead_run）：结果未确认。
RUN_OUTCOME_UNKNOWN_CODE = 'SCHEDULER_RUN_OUTCOME_UNKNOWN'
DISK_FULL_CODE = "SCHEDULER_DISK_FULL"
DISK_FULL_MESSAGE = "磁盘空间不足，无法保存本轮记录。请释放本机磁盘空间"
ATTENTION_DELIVERY_WAKE_FIELD = 'scheduler_attention_delivery'
# 未确认轮次提醒里如实说明的打断原因：(放在"这一轮"之前, 之后)。
_INTERRUPTION_CAUSES = {RUNNER_DIED_CODE: ('', '执行中网关进程退出（崩溃、被强制结束或断电），这一轮被打断，'),
                        STOP_INTERRUPTED_CODE: ('网关正常停止时', '被中断，'),
                        CANCEL_UNCONFIRMED_CODE: ('', '已停止，但执行进程或工具是否已退出一直无法确认；系统已自动结清这一轮，'
                                                      '后台会限次核验残留进程，仍无法确认时可在对话中由管理员结清清理记录，')}
_NON_BUSINESS_TRIGGERS = frozenset({'failure_investigation', 'workflow_adoption'})
# 把一条结果经通知机器人发给名单里的人的待办：由 notice_reach 发送，不走创建人的提醒渠道，也不发给创建人。
PEOPLE_NOTICE = 'people_notice'
# 加急没打出去、或有人没通知到时，告诉创建人的提醒。
UNREACHED_NOTICE = 'notice_unreached'
# 监控自己失败的首次提醒；只有监控设置了 urgent_on_failure 才加急。未确认、停滞裁决、恢复、修改、暂停人和一天后的重复提醒从不加急。
FAILURE_NOTICES = frozenset({'first_failure', 'run_budget', 'paused', 'model_paused', 'space_paused', 'script_repair'})


# 函数用途: 校验 notice_policy；未知字段、类型或越界都拒绝，并说明允许的字段与范围。
def normalize_notice_policy(value) -> dict:
    if value is None:
        return dict(NOTICE_POLICY_DEFAULTS)
    if not isinstance(value, dict) or set(value) - set(NOTICE_POLICY_DEFAULTS):
        raise NoticePolicyError(f'notice_policy 只支持字段 {sorted(NOTICE_POLICY_DEFAULTS)}')
    result = {**NOTICE_POLICY_DEFAULTS, **value}
    for key in ('notify_on_failure', 'notify_on_uncertain', 'notify_on_recovery'):
        if type(result[key]) is not bool:
            raise NoticePolicyError(f'notice_policy.{key} 必须是 true 或 false')
    limits = {'same_cause_backoff_after': (0, 100), 'same_cause_backoff_cap_seconds': (60, 86400),
              'same_cause_pause_after': (0, 100)}
    for key, (low, high) in limits.items():
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise NoticePolicyError(f'notice_policy.{key} 必须是 {low} 到 {high} 的整数（0 表示关闭）'
                                          if low == 0 else f'notice_policy.{key} 必须是 {low} 到 {high} 的整数')
    return result


def _effective_policy(job) -> dict:
    try:
        return normalize_notice_policy(job.get('notice_policy'))
    except NoticePolicyError:
        return dict(NOTICE_POLICY_DEFAULTS)


def notice_switch_patch(value) -> dict:
    if not isinstance(value, dict) or set(value).difference(NOTICE_SWITCHES):
        raise NoticePolicyError('notice_policy 只接受 notify_on_failure 和 notify_on_recovery 两个布尔开关')
    policy = normalize_notice_policy(value)
    return {key: policy[key] for key in value}


def notice_switch_settings(job) -> dict:
    policy = _effective_policy(job)
    return {key: policy[key] for key in NOTICE_SWITCHES}


# 函数用途: 业务部分成功不计入失败退避。工作流目标以轮次结束时从运行账本记下的事实为准（失败步骤报
#   WORKFLOW_BATCH_PARTIAL_FAILURE 且带逐项清单；运行级错误码只是 WORKFLOW_FAILED），其它目标沿原错误码。
def is_partial_result(run) -> bool:
    outcome = run.get('target_outcome') if isinstance(run.get('target_outcome'), dict) else {}
    recorded = outcome.get('workflow_run') if isinstance(outcome.get('workflow_run'), dict) else {}
    if recorded.get('partial_failure') is True:
        return True
    facts = _response_facts(run)
    return PARTIAL_RESULT_CODE in (run.get('error_code'), outcome.get('error_code'), facts.get('error_code'),
                                   facts.get('reported_error_code'))


def _outcome(run) -> dict:
    return run.get('target_outcome') if isinstance(run.get('target_outcome'), dict) else {}


# 函数用途: 本轮是否以"结果未确认"结束（直接执行的目标回执或 LLM 轮的未确认收口码）。
def run_is_uncertain(run) -> bool:
    outcome = _outcome(run)
    # SCHEDULER_RUNNER_DIED：执行本轮的网关进程在执行中退出（崩溃、kill -9、断电），已开工操作的结果未知。
    if run.get('error_code') in ('SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN', 'TOOL_OPERATION_OUTCOME_UNKNOWN',
                                 'WORKFLOW_RECONCILIATION_REQUIRED', RUNNER_DIED_CODE, STOP_INTERRUPTED_CODE,
                                 CANCEL_UNCONFIRMED_CODE, RUN_OUTCOME_UNKNOWN_CODE):
        return True
    if run.get('status') == 'unknown' and 'recovered_claim_id' in run:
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


# 定时工作流目标的运行编号由本轮调度编号确定性派生（execution 绑定给工具）：本轮与它的工作流运行一一对应，
#   不靠回执正文，进程死亡后只剩调度记录时也能指到同一运行。
# 函数用途: 返回某一轮调度运行对应的工作流运行编号（32 位十六进制，与随机编号同形）。
#   每次领取（claim_epoch）各有一个编号：首次领取沿用原派生式；被停止交回队列后再次领取用新编号，永不撞号。
def round_workflow_run_id(scheduler_run_id: str, claim_epoch=1) -> str:
    import hashlib

    epoch = int(claim_epoch or 1)
    seed = scheduler_run_id if epoch <= 1 else f'{scheduler_run_id}:{epoch}'
    return hashlib.sha256(f'scheduler-round-workflow-run.v1:{seed}'.encode()).hexdigest()[:32]


# 函数用途: 本轮事实：回执 JSON 顶层字段，再由轮次结束时从工作流运行账本取得的事实（target_outcome.workflow_run）覆盖；
#   工作流目标的运行编号、失败步骤、脚本及其副作用声明只认账本事实，不解析回执里的预览文字。
def _round_facts(run) -> dict:
    facts = dict(_response_facts(run))
    script = _outcome(run).get('script')
    if isinstance(script, dict):
        # 脚本目标：轮次结束时从脚本库正式记录取得的编号与副作用声明（回执里只有预览文字）。
        facts.update(script)
    recorded = _outcome(run).get('workflow_run')
    if isinstance(recorded, dict):
        facts.update(recorded)
    elif run.get('error_code') == RUNNER_DIED_CODE and (run.get('execution_target') or {}).get('kind') == 'workflow':
        # 进程死在本轮执行中，没有目标回执：按派生编号指向本轮的工作流运行（可能还没创建，裁决时再核对）。
        facts['workflow_run_id'] = round_workflow_run_id(str(run.get('run_id') or ''), run.get('claim_epoch'))
    return facts


# 函数用途: 只认回到原聊天的策略，另有通知绑定和指定目标沿各自的认证入口处理。
def reports_to_chat(row):
    return (row.get('delivery') or {}).get('mode') == 'origin' and row.get('notification_binding') is None


# 函数用途: 列表和详情共用本次结算的原因，后续轮次恢复后不再显示。
def origin_problem(job):
    if reports_to_chat(job) and any(row.get('last_error_code') == THREAD_UNAVAILABLE_CODE
                                    for row in job.get('rules') or (job,)):
        return ORIGIN_UNAVAILABLE_TEXT
    return ''


# 函数用途: 同因键：错误码 + 失败步骤/规则；被前置运行挡住时按那次运行区分。
def failure_cause_key(run) -> str:
    outcome = _outcome(run)
    if outcome.get('reason_code') == 'prior_run_unsettled':
        return f"prior_run_unsettled:{outcome.get('running_run_id') or ''}"
    facts = _round_facts(run)
    code = str(facts.get('reported_error_code') or run.get('error_code') or 'UNKNOWN')
    # 原唤醒隔离是监控的派发故障，同一监控的旧轮次共用一次提醒。
    step = ('' if code == WAKE_QUARANTINED_CODE or code == THREAD_UNAVAILABLE_CODE and reports_to_chat(run) else
            str(facts.get('failed_step_id') or (facts.get('failed_step') or {}).get('step_id') or run.get('rule_id') or ''))
    return f"{'effect_unknown' if run_is_uncertain(run) else 'failed'}:{code}:{step}"


def _interval_seconds(schedule) -> int:
    if isinstance(schedule, dict) and schedule.get('kind') == 'every' and type(schedule.get('every_seconds')) is int:
        return max(60, schedule['every_seconds'])
    return 300


def _notice(event, cause_key, text, now) -> dict:
    return {'notice_id': uuid.uuid4().hex[:12], 'event': event, 'cause_key': cause_key, 'text': text,
            'created_at': now, 'attempts': 0, 'status': 'pending'}


def missing_monitor_model(run):
    # 只认宿主或工具的终态码。未确认的副作用仍走原裁决，不能按缺模型暂停后续轮次。
    return (run.get('status') == 'failed' and run.get('error_code') == 'MODEL_NOT_CONFIGURED'
            and attention_tracks(run) and not run.get('cancel_initiated_by')
            and not run_is_uncertain(run) and not is_partial_result(run))


def pause_for_missing_model(job, run, now):
    reason = '原模型不可用，也没有可用的默认模型'
    notice = _notice('model_paused', run['error_code'],
        f"监控「{monitor_name(job)}」已暂停。{reason}，本轮未完成。"
        "请回复想改用哪个模型，或等模型可用后告诉我恢复监控。", now)
    return _pause_with_notice(job, run, now, reason, notice)


def retired_space_monitor(run):
    # 只认执行前写下的退役码（schedule.RETIRED_SPACE_CODE）：绑定已移除业务空间的监控每轮都会被拒，首拒即暂停。
    return (run.get('status') == 'failed' and run.get('error_code') == 'SCHEDULER_SPACE_RETIRED'
            and attention_tracks(run) and not run.get('cancel_initiated_by'))


def pause_for_retired_space(job, run, now):
    reason = '原监控绑定的业务空间已移除'
    notice = _notice('space_paused', run['error_code'],
        f"监控「{monitor_name(job)}」已暂停。{reason}，本轮没有执行。"
        "如果还需要，告诉我要监控什么，我会重新安排。", now)
    return _pause_with_notice(job, run, now, reason, notice)


# LLM: 失败提醒上的 run_id 就是“要加急、结果记到这一轮”的凭据，只在这里写；一轮只标一条，已经排队的旧提醒不补写。
# 函数用途: 监控要求失败也加急时，给本轮新排的失败提醒标上轮次；其它监控原样返回。
def _ringing_failure(job, run, notices):
    if not (job.get('delivery_extras') or {}).get('urgent_on_failure'):
        return notices
    queued = {row['notice_id'] for row in (job.get('attention') or {}).get('notices', ())}
    first = next((row for row in notices if row['event'] in FAILURE_NOTICES and row['notice_id'] not in queued), None)
    return [{**row, 'run_id': run['run_id']} if row is first else row for row in notices]


def _pause_with_notice(job, run, now, reason, notice):
    attention = dict(job.get('attention') or {})
    attention['notices'] = _bounded_notices(job, _ringing_failure(job, run, [*attention.get('notices', ()), notice]), now)
    result = {'last_run_status': run['status'], 'last_error_code': run['error_code']}
    if job.get('rules'):
        # 保留规则的启用状态，整项监控恢复时仍按原规则运行。
        job = {**job, 'rules': [{**r, **result} if r['id'] == run['rule_id'] else r for r in job['rules']]}
    return {**job, 'status': 'paused', 'paused_at': now, 'paused_reason': reason,
            **result, 'last_run_at': now,
            'updated_at': now, 'version': job['version'] + 1, 'attention': attention}


def record_model_choice(job, run, now):
    """按规则保留当前一次替代，恢复原模型后允许下一次独立故障再次提醒。"""
    if (not attention_tracks(run) or run_is_uncertain(run) or run.get('delivery_reason') == 'pre_script_quiet'
            or direct_round(run) and not run.get('model_call_count')):
        return job
    key = str(run.get('rule_id') or '')
    attention = dict(job.get('attention') or {})
    choices = dict(attention.get('model_fallbacks') or {})
    profile = run.get('model_fallback_profile_id')
    if profile:
        choice = {'profile_id': profile, 'generation': run.get('definition_generation', 1)}
        if choices.get(key) == choice:
            return job
        live = {rule['id'] for rule in job.get('rules') or ()} or {''}
        choices = {k: v for k, v in choices.items() if k in live}
        choices[key] = choice
        notice = _notice('model_fallback', key,
            f"监控「{monitor_name(job)}」原来的模型不可用，本轮已改用你的默认模型。", now)
        attention['notices'] = _bounded_notices(job, [*attention.get('notices', ()), notice], now)
    elif run.get('status') == 'done' and key in choices:
        del choices[key]
    else:
        return job
    attention['model_fallbacks'] = choices
    return {**job, 'attention': attention}


def _bounded_notices(job, notices, now, *, merged=0):
    """优先保留待裁决项和已有回执，不修改已用投递键所对应的正文。"""
    # 为独立的延迟提醒预留一个位置。
    limit = PENDING_NOTICES_MAX_COUNT - int(not any(row['event'] == 'pickup_delay' for row in notices))
    if not merged and len(notices) <= limit:
        return notices
    ranked = sorted(((i, row) for i, row in enumerate(notices) if row['event'] != 'notice_overflow'), key=lambda pair: (
        pair[1]['event'] in ('pickup_delay', 'model_paused', 'space_paused', 'script_repair', PEOPLE_NOTICE),
        pair[1]['event'] in STALL_DECISIONS or pair[1]['event'] == 'uncertain',
        bool(pair[1].get('route_receipts') or pair[1].get('attempts')), pair[0]))
    keep = {i for i, _ in ranked[-(limit - 1):]}
    dropped = merged + sum(int(n.get('merged_count', 1)) for i, n in enumerate(notices) if i not in keep)
    summary = _notice('notice_overflow', 'backlog',
        f"监控「{monitor_name(job)}」有 {dropped} 条积压提醒已合并。请回复「查看详情」或「暂停监控」。", now)
    summary['merged_count'] = dropped
    return [n for i, n in enumerate(notices) if i in keep] + [summary]


def queue_delivery_failure(job, run_id, reason, now):
    """原结果永远不改投。单独排队的原因不含结果、地址或原文。"""
    attention = dict(job.get('attention') or {})
    text = f"监控「{monitor_name(job)}」{reason}请回复「查看结果」或「更改通知会话」。"
    notice = _notice('delivery_failed', run_id, text, now)
    notice['notice_id'] = 'delivery-' + run_id
    attention['notices'] = _bounded_notices(job, [*attention.get('notices', ()), notice], now)
    return {**job, 'attention': attention}


def record_manual_pause(job, paused_by, now):
    """同一次状态转换记录操作者并排队，重复暂停不会覆盖首个操作者。"""
    job = {**job, 'paused_by': dict(paused_by)}
    creator = job.get('creator')
    if not creator or creator == paused_by:
        return job
    if job['owner']['kind'] == 'group':
        # 创建人已离群，私信不带群名、任务内容或成员身份。
        text = (f"你创建的群监控（{monitor_ref(job)}）已被群成员暂停。可以保持暂停，"
                "也可以回到原群后说「恢复监控」。")
    else:
        who = '本机管理员' if paused_by.get('local') else '另一位操作者'
        text = (f"你创建的监控「{monitor_name(job)}」（{monitor_ref(job)}）已被{who}暂停。"
                "可以保持暂停，也可以回复「恢复监控」。")
    notice = _notice('creator_pause', 'manual_pause', text, now)
    attention = dict(job.get('attention') or {})
    attention['notices'] = _bounded_notices(job, [*attention.get('notices', ()), notice], now)
    return {**job, 'attention': attention}


def queue_monitor_change(job, revision, summary, preview, now):
    attention = dict(job.get('attention') or {})
    if revision <= attention.get('change_revision', 0):
        return job
    text = (f"监控 {monitor_name(job)}（{monitor_ref(job)}）已修改：{summary}。"
            f"现在：{preview.rstrip('。')}。不对就回复「改回去」。")
    notice = _notice('monitor_changed', str(revision), text, now)
    # 投递层已经按 job_id + notice_id 持久去重，进程重启仍指向这一版。
    notice['notice_id'] = f'change-{revision}'
    attention.update(change_revision=revision, notices=_bounded_notices(job, [*attention.get('notices', ()), notice], now))
    return {**job, 'attention': attention}


# 外部投递失败后延后一分再用原幂等键重试。
NOTICE_RETRY_SECONDS = 60


def record_pickup(job, scheduled_for, now, *, skipped=False, replacement=None, queue_stalled=False, eligible_at=None):
    """漏跑和开工延迟共用同一段计数，与业务失败、结果未确认分别记账。"""
    schedule = job.get('schedule') or {}
    if schedule.get('kind') != 'every' or job.get('rule_id') or job.get('rules'):
        return job
    period = schedule['every_seconds']
    late = max(0, now - (scheduled_for if eligible_at is None else eligible_at))
    episode = pickup_streak(job)
    attention = dict(job.get('attention') or {})
    # 同一次合并只记一次。本轮开工既不再累加，也不提前宣告恢复。
    if not skipped and not queue_stalled and episode.get('replacement') == scheduled_for:
        return job
    # 零宽限只约束预留。开工还需经过派发、车道领取，健康观察至少允许一拍。
    tolerance = min(period / 2, max(1.0, job['misfire_grace_seconds']))
    if not skipped and not queue_stalled and late <= tolerance:
        if not episode:
            return job
        attention.pop('pickup_delay', None)
    else:
        previous = episode.get('count', 0)
        # 漏跑、排队或迟开只证明调度迟到，不足以让人修改监控。
        count = ESCALATION_COUNT if queue_stalled else min(ESCALATION_COUNT, previous + 1)
        attention['pickup_delay'] = {'generation': job.get('definition_generation', 1), 'count': count,
                                     'replacement': replacement}
        # 仅迟开的轮次需跨重启与终态核对；跨期合并已有 replacement，排队尚未开工。
        if not skipped and not queue_stalled:
            attention['pickup_delay']['scheduled_for'] = scheduled_for
    return {**job, 'attention': attention}


# measured: 01-01 停六小时再开，错过的任务在一分钟内全部排上；等满这一分钟再说，同一个聊天只收到一条。
MISSED_NOTICE_DELAY_SECONDS = 60
# measured: 线上一个人约 20 个监控，全列出来手机上要翻好几屏；最多点名十个，其余只报总数。
MISSED_NAMES_MAX_COUNT = 10


def record_missed(job, scheduled_for, back_at, now, *, later, made_up):
    """网关没开时错过的时点要让布置的人知道。同一个聊天里的多个任务在发送时合成一条。"""
    attention, cause = dict(job.get('attention') or {}), f'{back_at:.0f}'
    told = any((row['event'], row['cause_key']) == ('gateway_away', cause) for row in attention.get('notices', ()))
    if told or not _effective_policy(job)['notify_on_failure']:
        return job
    when = (f"{clock_text(scheduled_for)} 起一直没跑" if later is not None and later <= back_at
            else f"原定 {clock_text(scheduled_for)}")
    row = {'missed': f"「{monitor_name(job)}」（{when}）", 'made_up': made_up, 'back_at': back_at}
    notice = _notice('gateway_away', cause, missed_text([row]), now)
    notice.update(row, retry_at=back_at + MISSED_NOTICE_DELAY_SECONDS)
    attention['notices'] = _bounded_notices(job, [*attention.get('notices', ()), notice], now)
    return {**job, 'attention': attention}


def missed_text(rows):
    """补跑了的和按宽限没补的分开说。"""
    text = f"网关停过一段时间，{clock_text(max(row['back_at'] for row in rows))} 才恢复。"
    for made_up, head in ((True, '这期间到点的任务没能按时跑，恢复后已各补跑一次'), (False, '这些任务错过了，按定好的宽限没有补跑')):
        names = [row['missed'] for row in rows if row['made_up'] is made_up]
        if names:
            more = f"等共 {len(names)} 个任务" if len(names) > MISSED_NAMES_MAX_COUNT else ''
            text += f"{head}：{'、'.join(names[:MISSED_NAMES_MAX_COUNT])}{more}。"
    return text


def record_interval_overrun(job, run, *, next_due, now, shared_delay):
    """只数同代定期轮次实际占住下一时点的成功执行；排队、等待、手动和失败另有自己的处理。"""
    schedule = job.get('schedule') or {}
    if run.get('trigger') != 'due' or schedule.get('kind') != 'every' or run.get('rule_id') or job.get('rules'):
        return job
    generation = job.get('definition_generation', 1)
    attention = dict(job.get('attention') or {})
    episode = attention.get('pickup_overrun') or {}
    if (not isinstance(episode, Mapping) or episode.get('generation') != generation
            or type(episode.get('count')) is not int or not 0 <= episode['count'] <= ESCALATION_COUNT
            or any(type(episode.get(key)) not in (int, float) for key in ('since', 'at', 'started_at'))):
        episode = {}
    started = run.get('started_at') or 0
    late = pickup_streak(job)
    # backlog 模式下，只有同代上一轮确实占住本次到期时点，且释放后一秒内开工，
    # 才可把「迟开」计作连续超时；不能仅凭替换或丢弃过时点推断上一轮在运行。
    occupied = (episode and 0 < episode['started_at'] <= run['scheduled_for'] <= episode['at']
                and 0 <= started - episode['at'] <= 1)
    overran = (run.get('status') == 'done' and not run.get('waiting_since')
               and 0 < started <= next_due < now and now - started > schedule['every_seconds']
               and (run['scheduled_for'] not in (late.get('scheduled_for'), late.get('replacement')) or occupied))
    if not overran:
        if not episode:
            return job
        attention.pop('pickup_overrun', None)
        attention['notices'] = [n for n in attention.get('notices', ()) if n.get('event') != 'pickup_delay']
    else:
        previous = episode.get('count', 0)
        count = min(ESCALATION_COUNT, previous + 1)
        since = episode['since'] if previous else started
        attention['pickup_overrun'] = {'generation': generation, 'count': count, 'at': now, 'started_at': started,
                                       'since': since}
        last = attention.get('pickup_prompt_at')
        if (previous < ESCALATION_COUNT == count and
                (type(last) not in (int, float) or now - last >= PICKUP_COOLDOWN_SECONDS)):
            if shared_delay(since, now):
                # 同期多方迟到时不归因，待下一组完整的独立观测；保留本轮占道起止。
                attention['pickup_overrun']['count'] = 0
                return {**job, 'attention': attention}
            notices = attention.get('notices', ())
            if not any(n['event'] == 'pickup_delay' and n['status'] in ('pending', 'held') for n in notices):
                notice = _notice('pickup_delay', 'interval_overrun',
                    f"监控「{monitor_name(job)}」最近 {count} 轮用时都超过了 {schedule['every_seconds']} 秒的检查间隔。"
                    "到了下一轮的时间，上一轮还没结束。系统会继续调度。"
                    "你可以继续等待，或回复「调长间隔」或「暂停监控」。", now)
                notice['generation'] = generation
                attention['notices'] = _bounded_notices(job, [*notices, notice], now)
                attention['pickup_prompt_at'] = now
    return {**job, 'attention': attention}


def queue_wake_read_decision(job, run, now):
    if job.get('status') == 'deleted':
        return job
    attention = dict(job.get('attention') or {})
    notice = _notice('wake_read_unavailable', 'wake_evidence_unavailable',
        f"监控「{monitor_name(job)}」第 {run['run_id']} 轮多次无法读取唤醒记录，尚未确认这轮是否仍在工作。"
        "系统会继续检查。你也可以回复「暂停监控」或「停掉重跑」。", now)
    return {**job, 'attention': {**attention, 'notices': _bounded_notices(job, [*attention.get('notices', ()), notice], now)}}


def queue_shared_decision(job, now):
    attention = dict(job.get('attention') or {})
    if ((attention.get('episode') or {}).get('error_code') != STALL_CODE
            or (attention.get('self_heal') or {}).get('consecutive', 0) >= ESCALATION_COUNT):
        return job
    notice = _notice('stall_escalation', 'shared', stall_decision_text([], [], [monitor_name(job)]), now)
    return {**job, 'attention': {**attention, 'notices': _bounded_notices(job, [*attention.get('notices', ()), notice], now)}}


def stall_decision_text(escalations, uncertain, shared=()):
    parts = []
    if escalations:
        parts.append('、'.join(escalations) + f'连续 {ESCALATION_COUNT} 轮停滞，自动恢复未能解决。')
    if shared:
        parts.append('、'.join(shared) + f'本轮也受影响，同一批监控已连续 {ESCALATION_COUNT} 次共同停滞。')
    if escalations or shared:
        parts.append('后续仍按计划执行。请回复「停掉重跑」（停止当前轮，马上开始新一轮）、「交给我排查」'
                     '（我会检查原因，尝试其他办法）或「暂停这个监控」。')
    if uncertain:
        parts.append('、'.join(uncertain) + '的这一轮停滞，系统已停止这一轮。部分操作可能已经发生，例如消息可能已经发出。'
                     '为避免重复，系统没有自动重跑。你不用回复；想再跑一轮可以说「补跑一次」。')
    return '\n'.join(parts)


def one_shot_run(job, run) -> bool:
    rule_id = run.get("rule_id")
    if rule_id:
        return any(rule["id"] == rule_id and rule["schedule"]["kind"] == "at" for rule in job.get("rules") or ())
    return (job.get("schedule") or {}).get("kind") == "at"


def monitor_name(job) -> str:
    return str(job.get('name') or job.get('alias') or job.get('job_id') or '')[:60]


def monitor_ref(job) -> str:
    return str(job.get('alias') or job.get('job_id') or '')


def clock_text(now) -> str:
    return time.strftime('%m-%d %H:%M', time.localtime(now))


# 函数用途: 提醒里的简短原因：优先失败步骤或底层错误码（未确认包装里的 reported_error_code），再接一行压缩后的说明。
#   未确认的工具规则可取 handler 回执原因；固定目标的运行级说明可能只是宿主的未确认包装。
def _short_cause(run, facts, limit, *, uncertain=False) -> str:
    code = str(facts.get('step_error_code') or facts.get('reported_error_code') or run.get('error_code') or '未知原因')
    if code == DISK_FULL_CODE or (code == RUN_OUTCOME_UNKNOWN_CODE and run.get("failure_kind") == "disk_full"):
        return DISK_FULL_MESSAGE
    raw = (facts.get('step_error_message') or _outcome(run).get('error_line')
           or (run.get('error_message') if not uncertain or run.get('tool') else ''))
    message = ' '.join(str(raw or '').split())[:limit].rstrip('。. ')
    if message and run.get("failure_stage") == "dispatch" and not run.get("started_at"):
        return message  # 原因码留在历史，未开工的通知只展示宿主写入的说明。
    return f"{code}：{message}" if message else code


# 函数用途: 有界裁剪结果未确认列表（不超过 limit 条）：优先按时间顺序淘汰已裁决项；仅当全部为未裁决项仍超上限时才淘汰最老未裁决项并返回溢出数。
def _trim_uncertain_entries(items: list[dict], limit: int) -> tuple[list[dict], int]:
    excess = len(items) - limit
    if excess <= 0:
        return items, 0
    kept: list[dict] = []
    for entry in items:
        if excess > 0 and entry.get('decision') is not None:
            excess -= 1
            continue
        kept.append(entry)
    if len(kept) <= limit:
        return kept, 0
    undecided_dropped = len(kept) - limit
    return kept[-limit:], undecided_dropped


# 函数用途: 当待裁决列表已被未裁决轮次占满并发生溢出时，给提醒与 /schedule history 输出明确的更早未裁决说明。
def uncertain_overflow_text(job) -> str:
    attention = job.get('attention') if isinstance(job.get('attention'), dict) else {}
    overflow = int(attention.get('uncertain_overflow') or 0)
    if overflow <= 0:
        return ''
    return (f"另有 {overflow} 轮更早的结果未确认记录未裁决"
            f"（待裁决列表最多保留最近 {UNCERTAIN_MAX_ENTRIES} 轮，更早记录保存在执行历史中）。")


# 结果未确认时只说清发生了什么、想做什么可以说；没人回复也照常往下走。
_REDO_IF_WANTED = '。你不用回复；想再做一次可以说「重做一次」。'


def notice_display_text(item):
    """旧 outbox 保存了完整文案。仅替换旧版固定操作提示，保留原轮事实和投递身份。"""
    import re

    text = item['text']
    if item['event'] == 'uncertain':
        text = re.sub(r'。请决定：/schedule settle [^ ]+ done（已发生）\| not_done（未发生）\| redo（重做一次）。',
                      _REDO_IF_WANTED, text).replace('。请回复「已发生」「未发生」或「重做一次」。', _REDO_IF_WANTED)
        text = re.sub(r'请让助手补声明：scripts update script_id=[^ ]+ effects=\.\.\.', '可以让我核对并补充声明', text)
    elif item['event'] == 'first_failure' and '。查看详情：/schedule history ' in text:
        text = text.partition('。查看详情：/schedule history ')[0].replace('（次数见 /status）', '')
        text += '。你可以回复「查看详情」或「暂停监控」。'
    elif item['event'] == 'paused' and '恢复：/schedule resume ' in text:
        text = text.partition('恢复：/schedule resume ')[0] + '需要恢复时请回复「恢复监控」。'
    return text


def _uncertain_text(job, item, facts, run, *, overflow: int = 0) -> str:
    target = item.get('workflow_run_id') or item.get('scheduler_run_id')
    before, after = _INTERRUPTION_CAUSES.get(str(run.get('error_code') or ''), ('', ''))
    text = (f"监控「{monitor_name(job)}」{clock_text(item['at'])} {before}这一轮{after}结果未确认（运行 {target}）。"
            f"原因：{_short_cause(run, facts, 120, uncertain=True)}。可能已经产生外部效果，系统不会自动重做"
            f"{'' if one_shot_run(job, run) else '，后续轮次照常执行'}{_REDO_IF_WANTED}"
            f"（监控编号 {job['job_id']}，助手调用 schedule 的 settle）")
    script_id = str(facts.get('script_id') or '')
    if facts.get('script_effects') in ('', 'undeclared') and script_id:
        text += f" 脚本 {script_id} 还没声明副作用，可以让我核对并补充声明。"
    if overflow > 0:
        text += (f" 另有 {overflow} 轮更早的结果未确认记录未裁决"
                 f"（待裁决列表最多保留最近 {UNCERTAIN_MAX_ENTRIES} 轮，更早记录保存在执行历史中）。")
    return text


# 函数用途: 本轮是否计入监控需处理事项（业务轮次的终态）；调查、采纳等宿主轮次不计。
def attention_tracks(run) -> bool:
    return (str(run.get('trigger') or '') not in _NON_BUSINESS_TRIGGERS
            and str(run.get('status') or '') in ('done', 'failed', 'unknown'))


# 函数用途: 零模型轮次（直接执行目标或未升级模型的工具规则）：结果是资产原始输出，不由模型写给用户的话。
def direct_round(run) -> bool:
    if run.get('execution_target'):
        return True
    if run.get('use_llm', True) is not False:
        return False
    return str(run.get('delivery_reason') or '') in ('', 'tool_rule_result', 'tool_only_internal_result')


# 函数用途: 在原终态事务内更新 job 的 attention、同因计数、退避与可选暂停；纯函数，返回新 job。
def apply_attention(job: dict, run: dict, *, now: float, frozen_notice_ids=(), repair_question="") -> dict:
    status = str(run.get('status') or '')
    # 已删除的监控没有后续轮次，也没有可提醒、可裁决的监控：不记需处理事项、不排提醒，事实只留在终态历史。
    if not attention_tracks(run) or job.get('status') == 'deleted':
        return job
    policy = _effective_policy(job)
    updated = dict(job)
    attention = deepcopy(job.get('attention')) if isinstance(job.get('attention'), dict) else {}
    episode = attention.get('episode') if isinstance(attention.get('episode'), dict) else {}
    notices = [item for item in attention.get('notices', []) if isinstance(item, dict)]
    # 本轮结果已经（或正冻结待重投）发往来源路由时，失败/跳过/恢复由这条结果告知，不再另发一条提醒（只记账）。
    #   仅当本轮答复已作为 canonical 记录真实写入本地来源会话（transcript_delivered=True、origin 模式且无另绑通知目标）
    #   时，not_applicable 才与渠道 sent 同等视为已送达；投影为空的内部标签回复或外发目标不支持主动推送均不能吞掉提醒。
    #   零模型轮次的结果只是资产原始输出，讲不清失败、跳过或恢复：这些事件一律由提醒告知，每个事件一条。
    delivery_status = str(run.get('delivery_status') or '')
    delivery_reason = str(run.get('delivery_reason') or '')
    raw_delivery = run.get('delivery')
    delivery_mode = (
        raw_delivery.get('mode', 'origin')
        if isinstance(raw_delivery, dict)
        else ('origin' if raw_delivery is None else '')
    )
    local_delivered = (
        delivery_status == 'not_applicable'
        and run.get('transcript_delivered') is True
        and run.get('notification_binding') is None
        and delivery_mode == 'origin'
    )
    delivered = ((delivery_status in ('sent', 'pending') or local_delivered) and not direct_round(run)
                 and not (job.get('delivery') or {}).get('targets'))
    # 认证需处理通知（required_user_action）在凭据已换代/撤销、通知关闭、来源绑定变更或表达取消时已按治理规则显式抑制外发，不再绕过它另发常规失败提醒。
    notice_suppressed = (
        delivery_status == 'suppressed'
        and delivery_reason in ('required_user_action', 'required_action_superseded', 'required_action_cancelled')
    )

    # 要求失败也加急时，失败由提醒单独告知并加急：已发出的那条回复没有加急，不能算作告知。
    told_by_result = {'blocked', 'recovered'} if (job.get('delivery_extras') or {}).get('urgent_on_failure') else {
        'first_failure', 'blocked', 'recovered'}

    def tell(event, cause_key, text):
        if notice_suppressed:
            return
        if delivered and event in told_by_result:
            attention['last_sent'] = {'event': event, 'cause_key': cause_key, 'at': now, 'via': 'round_result'}
        else:
            notices.append(_notice(event, cause_key, text, now))

    owner_restarted = (run.get('cancel_cleanup_settlement') or {}).get('source') == 'owner_requested_new_round'
    budget = run.get('cancel_reason') == RUN_BUDGET_CODE
    stall = run.get('cancel_initiated_by') == 'system' and not owner_restarted and not budget
    healed = dict(attention.get('self_heal') or {})
    prior_stall = bool(healed.get('consecutive'))
    if stall:
        previous_cause = healed.get('cause')
        cause = run.get('cancel_reason')
        healed.update(count=int(healed.get('count') or 0) + 1, last_at=now, cause=cause,
                      consecutive=1 + (int(healed.get('consecutive') or 0) if cause == previous_cause else 0))
        attention['self_heal'] = healed
    elif healed:
        if status == 'done' and run.get('makeup_for'):
            healed['last_makeup'] = {'run_id': run['run_id'], 'for': run['makeup_for'], 'status': status, 'at': now}
        attention['self_heal'] = {**healed, 'consecutive': 0}
    if delivery_reason == ROUND_CUT_OFF_REASON:
        notices.append(_notice('cut_off', run['run_id'],
            f"监控「{monitor_name(job)}」{clock_text(run['started_at'])} 这一轮：{run['response']}。", now))
    elif status == 'done':
        if episode and policy['notify_on_recovery'] and not prior_stall and not run.get('makeup_for'):
            tell('recovered', episode.get('cause_key', ''),
                 f"监控「{monitor_name(job)}」已恢复正常（此前同一原因失败 {episode.get('count', 0)} 次，自 {clock_text(episode.get('since', now))} 起）。")
        attention.pop('episode', None)
    else:
        partial = is_partial_result(run)
        uncertain = run_is_uncertain(run) and not partial
        if notice_suppressed and not uncertain:
            return job
        # 部分失败是业务结果；未确认轮次按 Q1 绝不延后或暂停后续轮次；额度用完按额度结算约定「job 周期不动、不自动暂停（节奏交给供应侧的车道暂停）」
        #   （runtime._finish_quota_scheduler_run）：三者都照常按原因提醒一次，但不退避、不暂停，下一个到期照常执行。
        escalate = not (budget or stall or partial or uncertain or run.get('error_code') == 'PROVIDER_QUOTA_EXHAUSTED')
        cause = failure_cause_key(run)
        if episode.get('cause_key') == cause:
            episode = {**episode, 'count': int(episode.get('count') or 0) + 1, 'last_at': now}
        else:
            episode = {'cause_key': cause, 'count': 1, 'since': now, 'last_at': now,
                       'error_code': str(run.get('error_code') or '')}
        attention['episode'] = episode
        facts = _round_facts(run)
        previous_overflow = int(attention.get('uncertain_overflow') or 0)
        overflow = previous_overflow
        undecided_dropped = 0
        if uncertain:
            items = [entry for entry in attention.get('uncertain', []) if isinstance(entry, dict)]
            item = {'scheduler_run_id': str(run.get('run_id') or ''), 'rule_id': str(run.get('rule_id') or ''),
                    # 轮次时间取本轮开工时刻（崩溃/中断在下一次领取或恢复时才收口，不能写成发现时刻）。
                    'workflow_run_id': str(facts.get('workflow_run_id') or ''), 'cause_key': cause,
                    'at': float(run.get('started_at') or now),
                    'script_effects': str(facts.get('script_effects') or ''), 'decision': None}
            if owner_restarted:
                item.update(decision='redo', decided_at=now)
            items.append(item)
            items, undecided_dropped = _trim_uncertain_entries(items, UNCERTAIN_MAX_ENTRIES)
            if undecided_dropped:
                overflow = previous_overflow + undecided_dropped
                attention['uncertain_overflow'] = overflow
            attention['uncertain'] = items
        if budget:
            # 时限按轮提醒，不创建停滞升级、补跑或下一轮恢复提醒。
            attention.pop('episode', None)
            if policy['notify_on_uncertain' if uncertain else 'notify_on_failure']:
                saved = '，部分结果已保留在本轮记录中' if run.get('response') else ''
                pending = '，合并漏检的时段仍待核对' if (updated.get('pending_rounds') or {}).get(run.get('rule_id') or '') else ''
                unknown = '，尚未确认的操作不会自动重做' if uncertain else ''
                tell('run_budget', str(run['run_id']), f"监控「{monitor_name(job)}」本轮达到执行时限，"
                     f"已请求停止未完成的工作{saved}{pending}{unknown}。")
        elif repair_question:
            escalate = False
            notices.append(_notice('script_repair', cause, repair_question, now))
        elif stall:
            ref = f"「{monitor_name(job)}」（{monitor_ref(job)}）"
            if uncertain and not owner_restarted and policy['notify_on_uncertain']:
                text = stall_decision_text([], [ref])
                pending = next((n for n in notices if n['event'] == 'stall_uncertain' and n['status'] == 'pending'
                                and not n['attempts'] and not n.get('route_receipts') and n['notice_id'] not in frozen_notice_ids), None)
                if pending is None:
                    pending = _notice('stall_uncertain', cause, text, now)
                    notices.append(pending)
                ids = [*pending.get('run_ids', ()), item['scheduler_run_id']]
                pending.update(run_ids=ids[-UNCERTAIN_MAX_ENTRIES:], count=int(pending.get('count', 0)) + 1)
            elif not uncertain and healed['consecutive'] == ESCALATION_COUNT:
                notices.append(_notice('stall_escalation', cause, stall_decision_text([ref], []), now))
        elif run.get('error_code') == THREAD_UNAVAILABLE_CODE and reports_to_chat(run):
            if episode['count'] == 1:
                tell('delivery_failed', cause, f"监控「{monitor_name(job)}」{ORIGIN_UNAVAILABLE_TEXT}")
        elif episode['count'] == 1:
            if uncertain and not owner_restarted and policy['notify_on_uncertain']:
                notices.append(_notice('uncertain', cause, _uncertain_text(
                    job, item, facts, run, overflow=overflow), now))
            elif not uncertain and policy['notify_on_failure']:
                blocked = cause.startswith('prior_run_unsettled:')
                tell('blocked' if blocked else 'first_failure', cause, (
                    f"监控「{monitor_name(job)}」本轮被跳过：工作流的上一次运行 {cause.partition(':')[2]} 还在等人工输入或审核，"
                    "处理前每一轮都会被跳过（同一原因不再重复提醒）。" if blocked else
                    f"监控「{monitor_name(job)}」{clock_text(now)} 这一轮执行失败（{_short_cause(run, facts, 160)}）。"
                    + ("这是一次性提醒。你可以回复「查看详情」。" if one_shot_run(job, run) else
                       "后续轮次照常执行，同一原因再失败不重复提醒"
                       + ("，连续 3 次起自动拉长间隔" if escalate else "")
                       + "。你可以回复「查看详情」或「暂停监控」。")))
        elif uncertain and not owner_restarted and undecided_dropped and previous_overflow == 0 and policy['notify_on_uncertain']:
            notices.append(_notice('uncertain', cause, _uncertain_text(
                job, item, facts, run, overflow=overflow), now))
        if escalate:
            _apply_backoff(updated, run, policy, episode['count'], now)
        pause_after = policy['same_cause_pause_after'] if escalate else 0
        if pause_after and episode['count'] >= pause_after and updated.get('status') == 'active':
            updated.update(status='paused', paused_at=now, paused_reason='same_cause_failures')
            notices.append(_notice('paused', cause, f"监控「{monitor_name(job)}」同一原因连续失败 {episode['count']} 次，已按设置暂停。"
                                   "需要恢复时请回复「恢复监控」。", now))
    attention['notices'] = _bounded_notices(job, _ringing_failure(job, run, notices), now)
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
        if not (open_items or episode or attention.get('self_heal') or job.get('paused_reason') == 'same_cause_failures'):
            continue
        facts.append({'job_ref': monitor_ref(job), 'name': monitor_name(job), 'uncertain_open': len(open_items),
                      'oldest_uncertain_at': min((item['at'] for item in open_items), default=0),
                      'failure_count': int(episode.get('count') or 0), 'since': episode.get('since', 0),
                      'cause_key': episode.get('cause_key', ''), 'paused': job.get('status') == 'paused',
                       'self_heal': attention.get('self_heal') or {}, 'pending_notices': len(undelivered)})
    return facts


@dataclass(frozen=True)
class RecipientRejection:
    """仅把本次已核目的地的摘要落在原通知中，不保留平台正文。"""
    destination: str
    binding_probe: str
    rejected_ns: int


@dataclass(frozen=True)
class OwnerActivity:
    owner_id: str
    occurred_ns: int


def request_attention_flush(agent, *, channel='', actor_id='', conversation_id=''):
    """只在本人新消息已写入后发布边沿；不在会话车道上读账或发送。还没建过任务的人没有攒着的通知，不惊动调度车道。"""
    service = getattr(agent, 'scheduler_service', None)  # absent: 不带调度服务的轻量宿主没有要补送的通知
    progress = getattr(service, '_tick_progress', None)  # absent: 这个人的调度车道还没走过第一拍，第一拍自己会全看一遍
    home = getattr(agent, 'home_paths', None)
    if progress is None or not home:
        return
    if channel and channel == home.owner_provider and channel != 'local':
        subject = conversation_id if home.owner_kind == 'group' else actor_id
        if not subject or subject != home.owner_id.rsplit('/', 1)[-1]:
            return
    if service.has_schedule_book():
        progress.attention_request = OwnerActivity(home.owner_id, time.time_ns())


def retryable_notices(job, *, include_held=False):
    if not isinstance(job, Mapping) or job.get('status') == 'deleted':
        return ()
    attention = job.get('attention')
    notices = attention.get('notices', ()) if isinstance(attention, Mapping) else ()
    if not isinstance(notices, (list, tuple)):
        return ()
    return tuple(item for item in notices if isinstance(item, Mapping)
                 and (item.get('status') in ('pending', 'undelivered') or include_held and item.get('status') == 'held')
                 and type(item.get('attempts', 0)) is int)


def _stale_legacy_notice(item, now):
    if item.get('status') != 'undelivered':
        return False
    created = item.get('created_at')
    return type(created) not in (int, float) or created < now - LEGACY_NOTICE_REPLAY_SECONDS


def pending_attention_notices(job, *, now=None):
    clock = time.time() if now is None else now
    # 旧唤醒或轮次收口可能先于调度扫描，过期项留给写事务统一合并。
    return tuple(item for item in retryable_notices(job) if item.get('event') not in STALL_DECISIONS | {PEOPLE_NOTICE}
                 and current_pickup_notice(job, item)
                 and item.get('retry_at', 0) <= clock and not _stale_legacy_notice(item, clock))


def notice_outcomes(job) -> dict:
    """监控账上最近几轮的加急和转告结果：run_id -> {rings, people, told}。"""
    return (job.get('attention') or {}).get('notice_outcomes') or {}


def pending_people_notices(job, *, now):
    """到期的转告待办：由通知机器人发给名单里的人。"""
    return tuple(item for item in retryable_notices(job) if item['event'] == PEOPLE_NOTICE and item.get('retry_at', 0) <= now)


def notice_needs_rearm(item, *, force):
    # 未尝试过的预约提醒有独立的首次发送时间，提前唤起只适用于失败后的退避。
    # 创建人的新消息和 agent 机器人重连都说明不了通知机器人的情况，转告按自己的退避重试。
    if item.get('status') == 'held' or item.get('event') == PEOPLE_NOTICE:
        return False
    if item.get('reminder') and not item.get('last_status') and not item.get('attempts'):
        return False
    return item.get('status') == 'undelivered' or bool(force and item.get('retry_at'))


def rearm_notices(job, *, force, now=None, releases=None):
    """合并过期旧提醒，其余原地恢复，保留尝试次数、已发回执和冻结键。"""
    clock = time.time() if now is None else now
    attention = deepcopy(job['attention'])
    kept, merged = [], 0
    for item in attention['notices']:
        if _stale_legacy_notice(item, clock):
            merged += int(item.get('merged_count', 1))
            continue
        kept.append(item)
        released = (releases or {}).get(item['notice_id'], ())
        if not released and not notice_needs_rearm(item, force=force):
            continue
        for key, row in (('', item), *item.get('route_receipts', {}).items()):
            if row.get('status') == 'held' and (key in released or not key and released):
                row.pop('rejection', None)
                row.update(status='pending', retry_at=0)
            elif row.get('status', 'pending') in ('pending', 'undelivered'):
                row['status'] = 'pending'
                if force or not key and released:
                    row['retry_at'] = 0
    if merged:
        attention['notices'] = _bounded_notices(job, kept, clock, merged=merged)
    return {**job, 'attention': attention}


def route_notice_pending(item, route):
    return item.get('status') != 'held' and (
        item.get('route_receipts', {}).get(route) or {}).get('status', 'pending') in ('pending', 'undelivered')


def _retry_state(row, status, now):
    attempts = min(NOTICE_ATTEMPTS_MAX_COUNT, int(row.get('attempts') or 0) + int(status != 'deferred'))
    if isinstance(status, RecipientRejection):
        # 已明确拒绝的宿主回执是终态；仅当重新核实后才会使用下一代键。
        return {'status': 'held', 'attempts': attempts, 'last_status': 'recipient_rejected', 'retry_at': 0,
                'rejection': {'destination': status.destination, 'binding_probe': status.binding_probe,
                              'rejected_ns': status.rejected_ns}, 'delivery_epoch': uuid.uuid4().hex}
    delay = min(NOTICE_RETRY_CAP_SECONDS, NOTICE_RETRY_SECONDS * 2 ** max(0, attempts - 2))
    return {'status': 'pending', 'attempts': attempts, 'last_status': status, 'retry_at': now + delay,
            **({'delivery_epoch': row['delivery_epoch']} if row.get('delivery_epoch') else {})}


def route_notice_retry_at(item, route):
    receipts = item.get('route_receipts')
    return ((receipts.get(route) or {}).get('retry_at', 0) if receipts else item.get('retry_at', 0))


def _record_route_results(item, results, now):
    # 待发期间可移除再加回一个目标，已送达的收据仍属于同一事件。
    previous = item.get('route_receipts') or {}
    # 轮换目标不能让旧地址永久积累。保留当前目标和一页曾经成功的目标，复用原幂等键。
    past = [(route, row) for route, row in previous.items() if route not in results and row.get('status') == 'sent']
    receipts = dict(past[-PENDING_NOTICES_MAX_COUNT:])
    for route, status in results.items():
        row = previous.get(route, {})
        if route_notice_pending(item, route) and status is not None:
            if status == 'sent':
                row = {'status': 'sent'}
            else:
                row = _retry_state(row, status, now)
        receipts[route] = row
    outstanding = [r for r in receipts.values() if r.get('status') != 'sent']
    if not outstanding:
        return None
    # 单个拒收地址既不能拖住其余地址，也不能把它们的退避压回零。
    pending = [r for r in outstanding if r.get('status') != 'held']
    return {**item, 'route_receipts': receipts, 'status': 'pending' if pending else 'held',
            'attempts': min(r.get('attempts', 0) for r in pending or outstanding),
            'retry_at': min((r.get('retry_at', 0) for r in pending), default=0),
            'last_status': next((r['last_status'] for r in pending or outstanding if 'last_status' in r), 'pending')}


def record_notice_results(job: dict, results: dict, *, now: float) -> dict:
    attention = deepcopy(job.get('attention')) if isinstance(job.get('attention'), dict) else {}
    kept, sent = [], []
    for item in attention.get('notices', []):
        # 较早发出的唤醒可能比明确拒收更晚返回未知结果，不能凭旧回执重新排队。
        if item.get('status') == 'held':
            kept.append(item)
            continue
        status = results.get(item.get('notice_id'))
        if isinstance(status, dict):
            updated = _record_route_results(item, status, now)
            if updated is not None:
                kept.append(updated)
                continue
            status = 'sent'
        if status is None:
            kept.append(item)
        elif status == 'sent':
            sent.append({'event': item['event'], 'cause_key': item['cause_key'], 'at': now})
            # 只在第一次确实送达后预约一次提醒；暂停期间复用原通知索引，不唤醒模型。
            if item['event'] == 'script_repair' and not item.get('reminder') and job.get('script_repair'):
                reminder = _notice('script_repair', item['cause_key'], item['text'], now)
                kept.append({**reminder, 'reminder': True, 'retry_at': now + 86400})
        else:
            kept.append({**item, **_retry_state(item, status, now)})
    attention['notices'] = _bounded_notices(job, kept, now)
    if sent:
        attention['last_sent'] = sent[-1]
    return {**job, 'attention': attention}


# 函数用途: /schedule history 每行的裁决标注：结果未确认的轮次显示"待裁决"或已记录的裁决（只读 job 的 attention）；其它轮次返回空串。
def round_decision_text(job, run) -> str:
    attention = job.get('attention') if isinstance(job.get('attention'), dict) else {}
    item = next((entry for entry in attention.get('uncertain', []) if isinstance(entry, dict)
                 and entry.get('scheduler_run_id') and entry.get('scheduler_run_id') == run.get('run_id')), None)
    if item is None:
        return ''
    # 与 /schedule settle 回执的用词一致。
    labels = {'confirm_done': '已发生', 'confirm_not_done': '未发生/接受不确定', 'redo': '重做（已另起新运行）',
              'settled_elsewhere': '此前已裁决'}
    decision = item.get('decision')
    return '  结果未确认:待裁决' if decision is None else f"  裁决:{labels.get(decision, str(decision))}"


def open_occurrences(job):
    attention = job.get('attention') or {}
    return [item for item in attention.get('uncertain', ()) if isinstance(item, Mapping) and item.get('decision') is None]


def record_uncertain_decision(job, run_id, decision, *, now, channel, redo_run_id=''):
    """序号只供展示。写入时按原轮身份核对，不能把已处理的决定顺延到别的轮次。"""
    changed = {**job, 'attention': deepcopy(job.get('attention') or {})}
    matches = [item for item in open_occurrences(changed) if item.get('scheduler_run_id') == run_id]
    if not run_id or len(matches) != 1 or job.get('status') == 'deleted':
        return None
    item, = matches
    item.update(decision=decision, decided_at=now, decided_via=channel or 'slash_command')
    if redo_run_id:
        item['redo_run_id'] = redo_run_id
    return changed


def update_attention_due(store, job, now):
    pending = store.get('health_due') or {}
    due = next_notice_time(job, now)
    if due or job['job_id'] in pending:
        pending = dict(pending)
        if due:
            pending[job['job_id']] = due
        else:
            pending.pop(job['job_id'], None)
        store['health_due'] = pending
