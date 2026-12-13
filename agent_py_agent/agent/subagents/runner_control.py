# LLM: 这里只读原 RuntimeDB/canonical 控制事实，不新建取消状态；异进程心跳和注册后准入复用同一判据。
# 模块用途: 让 runner 在自己的进程里识别原执行轮已被停止，避免按共享 PID 杀掉其它任务。
from __future__ import annotations

import time

from ..contracts.protocol_status import SUBAGENT_HANDLED_TERMINAL_STATUSES

# 60TUI-W1：runner 停止事实探针借用 runtime.db 停放连接时用的开启方标签（S3-11a shared 键的一部分）。
RUNNER_STOP_PROBE_SQLITE_OPENER = "runner_control.stop_probe"


def scheduled_remaining(task: object) -> float | None:
    """原轮的绝对期限，不能因排队、角色超时关闭或重新领取而重置。"""
    deadline = (getattr(task, "attributes", None) or {}).get("scheduled_run_deadline_at")
    return max(0.0, deadline - time.time()) if type(deadline) in (int, float) else None


# LLM: 只把明确取消、UNKNOWN、废弃、代次替换或显式暂停/待生效控制当原轮失效；自然完成/失败不在正常结果提交途中制造中断。
# 查询错误由调用方保留，不能把暂时读失败当取消；空身份的 dry run 不受此入口控制。
# S3-11a-cw：两次 runtime.db 读在同一连接作用域里共用一条物理连接（心跳每拍原先各新开一次）；作用域不跨等待、不持事务。
# 60TUI-W1：心跳池线程没有自有作用域，原先每拍仍新开、关闭一条物理连接；改为借停放连接（有自有作用域时照旧并入）。
# 函数用途: 从唯一状态源判断原 runner 是否应停止，无写入、信号或新执行副作用。
def runner_attempt_cancelled(manager: object, run_id: str, attempt_id: str) -> bool:
    from ..runtime_db.schema import parked_runtime_connection_reuse
    from .task_control import task_control_blocks_execution

    if not attempt_id:
        return False
    repo = manager.runtime_db
    if repo is not None:
        with parked_runtime_connection_reuse(RUNNER_STOP_PROBE_SQLITE_OPENER):
            read_stop = getattr(repo, "runner_attempt_stop_status", None)
            row = read_stop(run_id, attempt_id) if callable(read_stop) else repo.agent_run_for_run_id(run_id)
            if row is None:
                raise RuntimeError("runner 原执行权记录不可读")
            if str(row["current_attempt_id"] or "") != attempt_id:
                return True
            if callable(read_stop):
                status = row["status"]
                if row["stop_requested"]:
                    return True
            else:
                # 嵌入式旧仓储没有网关停止栅栏，继续核原本的两项执行权事实。
                attempt = repo.get_attempt(attempt_id)
                status = attempt["status"] if attempt is not None else None
            if status is None:
                raise RuntimeError("runner 原执行轮不可读")
            if status in {"cancelled", "unknown", "abandoned"}:
                return True
    task = manager.load(run_id)
    from .capability_updates import observe_capability_updates
    observe_capability_updates(manager, task)
    return (
        scheduled_remaining(task) == 0
        or task.status in SUBAGENT_HANDLED_TERMINAL_STATUSES
        or task_control_blocks_execution(task)
        or attempt_id in task.runner_abandoned_attempt_ids
        or bool(task.runner_active_attempt_id and task.runner_active_attempt_id != attempt_id)
    )
