# LLM: runner 会话的「耐久判活」(dispatch 路稳定性专项,真机实锤 §8-2/§7-7 坑A):
#   进程内线程注册表 _background_subagent_dispatches 挂在 agent 实例上,而 gateway 的
#   唤醒轮跑在后台线程私有池的【另一个 agent 实例】(cli/gateway_loops.py `_owner_pool`
#   注释"后台线程私有池")——注册表判活对唤醒轮恒为空 → 活着的子代理被出口孤儿回收
#   整批误判为死、abandon+requeue,编队/多子代理任务反复被屠。本模块给出跨实例、
#   跨进程都成立的判活事实源:runner_session_lease 每 ~5s 把心跳写进任务权威 store
#   (session_pool._heartbeat_loop),读它即可。契约:只读任务属性,零 IO、零信号、
#   不改状态;判据全结构化(status/时间戳)。改动时同步 session_pool.py、
#   background_liveness.py、tests/test_runner_session_liveness.py。
# 模块用途: 回答"这个子代理 run 是不是还有活着的 runner 在别处跑"——不依赖当前
#   进程/实例的内存注册表,靠盘上心跳事实判断。
from __future__ import annotations

import time

# 新鲜阈值下限:心跳间隔默认 5s(session_pool._runner_session_heartbeat_interval),
# 6 拍容忍 GC/磁盘抖动;interval 更大时按 6×interval 放宽。
_MIN_FRESH_SECONDS = 45.0
# 会话新鲜期的最小间隔倍数；间隔不足时按此倍数拉长等待（无物理单位）。
_FRESH_INTERVAL_MULTIPLIER = 6.0


def runner_session_of(task: object) -> dict:
    """取任务属性里的 runner_session(兼容对象/dict 两种形态;非 dict 归一空 dict)。"""
    attrs = getattr(task, "attributes", None)
    if attrs is None and isinstance(task, dict):
        attrs = task.get("attributes")
    if not isinstance(attrs, dict):
        return {}
    session = attrs.get("runner_session")
    return session if isinstance(session, dict) else {}


def has_fresh_runner_session(task: object, *, now: float | None = None) -> bool:
    """run 是否有「还在跳的 runner 会话」:status=running 且心跳未过期。

    completed/failed 会话(runner 已收尾)不算;心跳过期(宿主进程被杀等硬死亡)
    不算——过期窗内的硬死亡最多延迟一个阈值周期被判死,由周期性 supervision 兜底。
    """
    session = runner_session_of(task)
    if str(session.get("status") or "").strip() != "running":
        return False
    try:
        heartbeat_at = float(session.get("heartbeat_at") or 0.0)
    except (TypeError, ValueError):
        return False
    if heartbeat_at <= 0:
        return False
    moment = time.time() if now is None else now
    return (moment - heartbeat_at) <= _fresh_window_seconds(session)


def runner_session_matches_stop(task: object, session: dict) -> bool:
    """只认原停止回执绑定的同一attempt/会话实例，不让迟到退出覆盖后继。"""
    attrs = task.get('attributes', {}) if isinstance(task, dict) else getattr(task, 'attributes', {})
    if not isinstance(attrs, dict) or not isinstance(session, dict):
        return False
    run_id = task.get('id', '') if isinstance(task, dict) else getattr(task, 'id', '')
    active = task.get('runner_active_attempt_id', '') if isinstance(task, dict) else getattr(task, 'runner_active_attempt_id', '')
    previous = attrs.get('runner_session') or {}
    control = attrs.get('cancel_subagents') or {}
    if not isinstance(control, dict):
        return False
    receipt = control.get('stop_receipt') or {}
    if not isinstance(previous, dict) or not isinstance(receipt, dict):
        return False
    attempt = session.get('attempt_id')
    fields = ('session_id', 'run_id', 'attempt_id', 'launch_id', 'worker_pid', 'worker_birth_token', 'process_epoch')
    return (bool(attempt) and bool(session.get('session_id')) and active in ('', attempt)
            and receipt.get('schema') == 'runner-stop.v1' and receipt.get('run_id') == run_id
            and receipt.get('attempt_id') == attempt and session.get('run_id') == run_id
            # 控制方的cancelled不是宿主退出证明；只有原宿主最终回执才封口。
            and previous.get('status') not in {'completed', 'failed'}
            and all(previous.get(key) == session.get(key) for key in fields))


def cancelled_runner_accepts_exit(task, session: dict) -> bool:
    """仅准原 worker 在取消后提交退出，不用于授予中断或进程信号权限。"""
    if isinstance(task, dict):
        attrs, run_id, active = task["attributes"], task["id"], task["runner_active_attempt_id"]
    else:
        attrs, run_id, active = task.attributes, task.id, task.runner_active_attempt_id
    if "cancel_subagents" in attrs:
        return runner_session_matches_stop(task, session)
    # worker 先观察到整树栅栏并自行写成 CANCELLED 时，没有控制方的 stop_receipt。
    # 必须仍是原任务的同一受管执行轮、同一未退出会话。后继轮及已结会话均不接受迟到的写入。
    previous = attrs.get("runner_session")
    authority = attrs.get("runtime_authority")
    fields = ("session_id", "run_id", "attempt_id", "launch_id", "worker_pid", "worker_birth_token",
              "process_epoch", "started_at", "in_process", "schema_version")
    return (not active and isinstance(previous, dict) and previous.get("status") == "running"
            and isinstance(authority, dict) and bool(session.get("attempt_id"))
            and authority.get("attempt_id") == session["attempt_id"] and session.get("run_id") == run_id
            and session.get("schema_version") == "runner_session_pool.v1" and bool(session.get("session_id"))
            and all(key in session and key in previous and type(previous[key]) is type(session[key])
                    and previous[key] == session[key] for key in fields))


def _fresh_window_seconds(session: dict) -> float:
    try:
        interval = float(session.get("interval_seconds") or 0.0)
    except (TypeError, ValueError):
        interval = 0.0
    return max(_MIN_FRESH_SECONDS, interval * _FRESH_INTERVAL_MULTIPLIER)


__all__ = ["has_fresh_runner_session", "runner_session_of"]
