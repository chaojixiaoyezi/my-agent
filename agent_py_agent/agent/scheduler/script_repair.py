"""失败脚本的一次修复提案。原 claim 记事实，前台按监控、轮次和脚本版本裁决。"""
from __future__ import annotations

from contextvars import ContextVar

from .pre_script import DRAWER_FAILURES

# 只在原调度模型片内绑定。不得用模型参数、同名脚本或最新一轮来推断领取身份。
_REPAIR_CLAIM = ContextVar('scheduler_script_repair_claim', default=None)


def script_failure(run):
    """只认宿主观察和已确认失败的直接目标。未知结果仍走原来的裁决。"""
    if run.get('rule_id') or run.get('trigger') in ('failure_investigation', 'workflow_adoption'):
        return None
    target = run.get('execution_target') or {}
    if target:
        outcome = run.get('target_outcome') or {}
        if (target.get('kind') != 'script' or outcome.get('status') != 'failed'
                or outcome.get('run_id') != run.get('run_id') or (run.get('target_start') or {}).get('phase') != 'started'
                or not _script_started(outcome)):
            return None
        from .monitor_attention import run_is_uncertain
        if run_is_uncertain({**run, 'error_code': outcome.get('error_code')}):
            return None
        return target['asset_id'], outcome
    observed = run.get('pre_script_observation') or {}
    if run.get('pre_script') and observed.get('status') == 'failed':
        return run['pre_script'], observed
    return None


def current_repair_claim():
    return _REPAIR_CLAIM.get()


def repair_turn(claim, callback, kwargs):
    with _REPAIR_CLAIM.set(claim):
        return callback(kwargs)


def needs_decision(run):
    return (run.get('script_repair') or {}).get('state') == 'staged' and script_failure(run) is not None


def suppress_repair_reply(run):
    # 已开工的失败由同因提醒或暂存问题统一投递，不能每轮再发模型诊断。
    failure = script_failure(run)
    if not failure:
        return False
    state = (run.get('script_repair') or {}).get('state')
    if state:
        return state == 'staged'
    return _script_started(failure[1])


def _script_started(details):
    if details.get('error_code') in DRAWER_FAILURES:
        return True
    return details.get('started', details.get('exit_code') is not None) is True


def clear_repair(job):
    updated = dict(job)
    updated.pop('script_repair', None)
    attention = dict(job.get('attention') or {})
    attention['notices'] = [item for item in attention.get('notices', ()) if item['event'] != 'script_repair']
    return {**updated, 'attention': attention}


def repair_question(job, run):
    script_id, details = script_failure(run)
    reason = '运行出错'
    if details.get('error_code') in DRAWER_FAILURES:
        reason = DRAWER_FAILURES[details['error_code']]
    elif details.get('error_line'):
        reason = f"执行失败（{details['error_code']}：{details['error_line'][:160]}）"
    elif details.get('exit_code') is not None:
        reason += f"（退出码 {details['exit_code']}）"
    question = '我已暂存修改，原脚本没变。请回复「同意修改」「以后自动修」或「先暂停」。'
    return f'监控「{job["name"][:60]}」的脚本 {script_id} {reason}，已暂停。{question}'
