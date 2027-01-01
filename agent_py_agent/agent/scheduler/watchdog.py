"""轮次时限和恢复义务。所有时刻、裁决和补跑身份随原调度账本提交。"""
from __future__ import annotations

import math
import time
from collections.abc import Mapping

# 每条规则保留最近二十个成功耗时，足以分辨一个长尾样本。
HISTORY_SAMPLE_COUNT = 20
# 至少五次真实完成才用分位数代替周期估计。
HISTORY_MIN_COUNT = 5
# 采用接近最慢一轮的第九十五百分位。
DURATION_PERCENTILE_PERCENT = 95
# 预留两倍历史慢轮耗时，覆盖供应侧正常波动。
DURATION_BUDGET_PERCENT = 200
# 普通慢轮至少二十分钟才做首次观察。
BUDGET_FLOOR_SECONDS = 1200
# 再慢的历史也应在六小时内看一次进度。
BUDGET_CAP_SECONDS = 21600
# 一次性或事件型任务没有固定周期，首次等待一小时。
DEFAULT_BUDGET_SECONDS = 3600
# 两次进度观察至少间隔五分钟，抑制大量并发轮询。
STALL_WINDOW_SECONDS = 300
# 即使不断产生输出，一轮执行最多占用一天；显式等输入不受此限。
HARD_CAP_SECONDS = 86400
# 一轮过了应结束时刻（开工加观察预算；领取后未开工从领取时刻算）三十分钟仍未收口，由看门狗按已提交事实修复。
UNSETTLED_REPAIR_SECONDS = 1800
# 每个维护片最多核验四个到时身份。
CHECK_PAGE_COUNT = 4
# 单个身份查询超过此数即保留为未知，不按截断的集合取消。
EVIDENCE_LIMIT_COUNT = 32
# 旧工作流的单文件头超过六十四 KiB 时保留未知，避免读入整份步骤历史。
LEGACY_HEADER_MAX_BYTES = 65536
# 运行时事实查询只占用五十毫秒的 SQLite 准入等待。
EVIDENCE_DB_WAIT_SECONDS = .05
# 三轮连续同因停滞才请用户决策。
ESCALATION_COUNT = 3
# 同一批故障先合并两分钟，再放行补跑。
SHARED_WINDOW_SECONDS = 120
# 半小时内反复迟到算同一段负载；单项监控也不会因一轮恢复就再次打扰。
PICKUP_COOLDOWN_SECONDS = 1800
# 三个不同监控且至少半数在跑轮次停滞才推断共享故障。
SHARED_MIN_COUNT = 3
# 至少一半在跑监控同时停滞才按同一窗口合并。
SHARED_MIN_PERCENT = 50
# 补跑通过原队列额外打散一分钟。
MAKEUP_JITTER_SECONDS = 60

# 轮次截止后只等原资源的清理回执五秒；超时保留取消墓碑，不推迟后续轮次。
RUN_CLEANUP_GRACE_SECONDS = 5
RUN_BUDGET_CODE = 'SCHEDULER_RUN_BUDGET_EXHAUSTED'
STALL_CODE = 'SCHEDULER_OUTPUT_STALLED'
UNKNOWN_CODE = 'SCHEDULER_RUN_OUTCOME_UNKNOWN'


def budget_seconds(schedule, durations, *, anchor=None, next_slot=None):
    if len(durations) >= HISTORY_MIN_COUNT:
        ordered = sorted(durations[-HISTORY_SAMPLE_COUNT:])
        estimate = ordered[math.ceil(len(ordered) * DURATION_PERCENTILE_PERCENT / 100) - 1] * DURATION_BUDGET_PERCENT / 100
    else:
        schedule = schedule or {}
        estimate = schedule.get('every_seconds') or DEFAULT_BUDGET_SECONDS
        if schedule.get('kind') == 'cron' and anchor and next_slot is not None:
            first = next_slot(schedule, after=anchor)
            estimate = next_slot(schedule, after=first) - first
    return min(BUDGET_CAP_SECONDS, max(BUDGET_FLOOR_SECONDS, estimate))


def start_watch(job, run, now, next_slot):
    rule = next((r for r in (job.get('rules') or ()) if r['id'] == run.get('rule_id')), job)
    samples = (job.get('round_durations') or {}).get(str(run.get('rule_id') or ''), ())
    seconds = budget_seconds(rule.get('schedule'), samples, anchor=now, next_slot=next_slot)
    return {'budget_seconds': seconds, 'check_at': now + seconds}


def remember_duration(job, run):
    started, ended = run.get('started_at'), run.get('ended_at')
    if run.get('status') != 'done' or not started or not ended or ended < started:
        return job
    key = str(run.get('rule_id') or '')
    samples = dict(job.get('round_durations') or {})
    samples[key] = [*samples.get(key, ())[-(HISTORY_SAMPLE_COUNT - 1):], ended - started]
    return {**job, 'round_durations': samples}


def pickup_streak(job):
    attention = job.get('attention')
    episode = attention.get('pickup_delay') if isinstance(attention, Mapping) else None
    if (isinstance(episode, Mapping) and episode.get('generation') == job.get('definition_generation', 1)
            and type(episode.get('count')) is int and 0 < episode['count'] <= ESCALATION_COUNT):
        return episode
    return {}


def current_pickup_notice(job, row):
    # 旧版本由排队时间推断要用户修改间隔，升级后不能把积压的旧提示重新投递。
    return row.get('event') != 'pickup_delay' or (
        row.get('cause_key') == 'interval_overrun' and job.get('status') == 'active'
        and row.get('generation') == job.get('definition_generation', 1) and not job.get('rules'))


class GatewayPickupWindow:
    """仅存同一网关最近三个不同归属的观测，加一条管理员通知。复用到期投影的锁和工位。"""

    def __init__(self, lock, wake):
        self._lock = lock
        self._wake = wake
        self._latest = {}
        self._shared_at = None
        self._notice = ''
        self._retry_at = self._expires = 0.

    def observe(self, owner, at):
        with self._lock:
            # 并发提交可乱序；只需最近三个不同归属即可证明两分钟内是否有三方迟到。
            self._latest[owner] = max(at, self._latest.get(owner, at))
            if len(self._latest) > SHARED_MIN_COUNT:
                del self._latest[min(self._latest, key=self._latest.get)]
            latest = max(self._latest.values())
            if (len(self._latest) < SHARED_MIN_COUNT or latest - min(self._latest.values()) > SHARED_WINDOW_SECONDS
                    or self._shared_at is not None and latest <= self._shared_at):
                return
            if self._shared_at is None or latest - self._shared_at >= PICKUP_COOLDOWN_SECONDS:
                self._notice = f'gateway:pickup:{int(latest // PICKUP_COOLDOWN_SECONDS)}'
                self._retry_at = 0.
                self._expires = time.monotonic() + PICKUP_COOLDOWN_SECONDS
                self._wake.set()
            self._shared_at = latest

    def overlaps(self, since, now):
        with self._lock:
            return self._shared_at is not None and since - SHARED_WINDOW_SECONDS <= self._shared_at <= now + SHARED_WINDOW_SECONDS

    def retry_delay(self):
        with self._lock:
            if self._notice:
                return max(0., self._retry_at - time.monotonic())
            return None

    def due_notice(self):
        # 只由原单工位取件，先放锁再核实本地收件人和写会话。
        with self._lock:
            now = time.monotonic()
            if now >= self._expires:
                self._notice = ''
            return self._notice if now >= self._retry_at else ''

    def finish_notice(self, key, *, sent, retry_seconds):
        with self._lock:
            if key != self._notice:
                return
            if sent:
                self._notice = ''
            else:
                self._retry_at = min(self._expires, time.monotonic() + retry_seconds)


def queued_pickup_at(run, job):
    """按原到期时点观察，反复领取、退回或重启都不能推迟提醒。"""
    schedule = job.get('schedule') or {}
    if (run.get('status') != 'queued' or run.get('trigger') != 'due' or run.get('started_at')
            or run.get('cancel_requested_at') or run.get('rule_id') or schedule.get('kind') != 'every'
            or job.get('status') != 'active' or run.get('definition_generation', 1) != job.get('definition_generation', 1)):
        return 0
    remaining = ESCALATION_COUNT - pickup_streak(job).get('count', 0)
    return run['scheduled_for'] + remaining * schedule['every_seconds'] if remaining > 0 else 0


def budget_expired(run, now):
    deadline = run.get('run_deadline_at')
    return bool(deadline and now >= deadline and not run.get('cancel_requested_at'))


def budget_blocks_effect(run, now, *, kind):
    # 按时完成但渠道暂时拒收的轮次，执行时限不抹去已存在的投递义务。
    if run.get('cancel_reason') == RUN_BUDGET_CODE:
        return True
    return budget_expired(run, now) and not (kind == 'delivery' and run.get('ended_at'))


def round_deadline(run, job, next_slot):
    """本轮应结束的时刻：开工（或首次等待）加原观察预算；领取后一直没开工的以领取时刻为开工期限。"""
    if run.get('status') == 'claimed' and not run.get('started_at'):
        return float(run.get('claimed_at') or 0)
    started = run.get('started_at') or run.get('waiting_since')
    if not started:
        return 0.
    watch = run.get('watchdog')
    budget = watch.get('budget_seconds') if isinstance(watch, Mapping) else None
    if type(budget) not in (int, float):
        budget = start_watch(job, run, started, next_slot)['budget_seconds']
    return started + budget


def check_at(run, job, next_slot):
    # 活动期限一次冻结，进度、供应侧退避或已开工后让回队列均不能推迟它。
    due = _observation_at(run, job, next_slot)
    deadline = run.get('run_deadline_at')
    if deadline and not run.get('cancel_requested_at'):
        return min(due, deadline) if due else deadline
    return due


def _observation_at(run, job, next_slot):
    if run.get('status') == 'queued':
        return queued_pickup_at(run, job)
    if run.get('cancel_requested_at') and run.get('cancel_initiated_by') != 'system':
        return 0
    if run.get('status') == 'claimed':
        # 领取后一直没开工的轮次到开工期限后三十分钟复核一次（交回重派或如实结清）；执行者仍在时到 start_check_at 再看；
        # 已请求取消的归取消阶段收口。
        deadline = 0 if run.get('started_at') or run.get('cancel_requested_at') else round_deadline(run, job, next_slot)
        return max(deadline + UNSETTLED_REPAIR_SECONDS, float(run.get('start_check_at') or 0)) if deadline else 0
    if run.get('status') not in ('running', 'waiting'):
        return 0
    watch = run.get('watchdog')
    if isinstance(watch, Mapping) and type(watch.get('check_at')) in (float, int):
        return watch['check_at']
    started = run.get('started_at') or run.get('waiting_since')
    return start_watch(job, run, started, next_slot)['check_at'] if started else 0


def defer_read(watch, now, error):
    # 锁忙只延期读取，不能向后移动故障所属的原观察窗口。
    retry = SHARED_WINDOW_SECONDS if isinstance(error, BlockingIOError) else STALL_WINDOW_SECONDS
    return {**watch, 'state': 'unknown', 'reason_code': getattr(error, 'reason', None) or type(error).__name__,
            'deferred_check_at': watch.get('deferred_check_at', watch.get('check_at', now)), 'check_at': now + retry}


# 唤醒索引失读时也须由维护工位投递，不能依赖同一条受损的唤醒队列。网关没开错过的时点也按聊天合成一条。
STALL_DECISIONS = frozenset({'stall_escalation', 'stall_uncertain', 'wake_read_unavailable', 'gateway_away'})
# 单个监控的变更和延迟按原会话投递，不与跨监控的停滞裁决合并。
JOB_WAKE_EVENTS = frozenset({'monitor_changed', 'pickup_delay', 'model_paused', 'space_paused', 'model_fallback',
                             'script_repair', 'creator_pause', 'run_budget', 'people_notice', 'notice_unreached'})


def next_notice_time(job, now, *, events=STALL_DECISIONS | JOB_WAKE_EVENTS):
    if job.get('status') == 'deleted':
        return 0.
    notices = (job.get('attention') or {}).get('notices', ())
    return min((max(float(row['created_at']), float(row.get('retry_at') or 0))
                for row in notices if row.get('status') == 'pending' and row.get('event') in events
                and current_pickup_notice(job, row)), default=0.)


def due_entries(store, next_slot):
    entries = []
    runs = store.get('runs')
    for key, run in (runs.items() if isinstance(runs, Mapping) else ()):
        if not isinstance(run, Mapping):
            continue
        job = store['jobs'].get(run.get('job_id'))
        if not isinstance(job, Mapping):
            continue
        try:
            due = check_at(run, job, next_slot)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if type(due) in (int, float) and math.isfinite(due) and due > 0:
            entries.append((due, 'run', key))
    for key in store.get('health_due', {}):
        job = store['jobs'].get(key) or {}
        if due := next_notice_time(job, 0, events=STALL_DECISIONS):
            entries.append((due, 'attention', key))
        if due := next_notice_time(job, 0, events=JOB_WAKE_EVENTS):
            entries.append((due, 'change_notice', key))
    batch = store.get('stall_batch') or {}
    if batch.get('until'):
        entries.append((batch['until'], 'batch', ''))
    return sorted(entries)
