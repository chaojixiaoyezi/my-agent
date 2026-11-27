# LLM: T7-05：进程内后台派工在受管池里排队时既没有 pid 也没有 runner 心跳，排得久了会被后台启动残留判定当成
#   宿主已死而回收重派，旧条目留在队列里白占名额。受管池把"本进程队列里还拿着的 launch_id"登记在这里，残留判定
#   （subagents.process_control）据此不回收。
#   Q-01：S7 起批内 runner 开跑前要在进程级 runner 准入闸门排队，同样没有 pid 和心跳，所以登记从"排在池里"扩为
#   "本进程进程内派工持有"：受管池从接纳（立即开工与排队都算）持到作业结束，派工 worker 自身在整个执行期间再持一份
#   （覆盖不经池的线程接缝）。同一 launch_id 可被多方同时持有，按引用计数登记，最后一方放手才撤销。
#   放在 common 层，subagents 与 agent_core 都能引用而不跨层。
# 模块用途: 记录本进程仍在进程内派工持有的后台启动 launch_id（引用计数）。
from __future__ import annotations

import os
import threading

# 持有计数表的保护锁；只做计数增减查，不嵌套别的锁。
_LOCK = threading.Lock()
# 本进程进程内派工仍持有的 launch_id -> 持有方数量。
_QUEUED: dict[str, int] = {}


# 函数用途: 为一个 launch_id 增加一份进程内持有。
def hold_queued_launch(launch_id: str) -> None:
    if launch_id:
        with _LOCK:
            _QUEUED[launch_id] = _QUEUED.get(launch_id, 0) + 1


# 函数用途: 撤销一份持有（作业结束、交接失败或停机丢弃时）；最后一份撤销后 launch_id 不再算持有。
def release_queued_launch(launch_id: str) -> None:
    if launch_id:
        with _LOCK:
            remaining = _QUEUED.get(launch_id, 0) - 1
            if remaining > 0:
                _QUEUED[launch_id] = remaining
            else:
                _QUEUED.pop(launch_id, None)


# 函数用途: 判断一个 launch_id 是否仍被本进程进程内派工持有。
def queued_launch_held(launch_id: str) -> bool:
    if not launch_id:
        return False
    with _LOCK:
        return launch_id in _QUEUED


# 函数用途: fork 子进程丢弃父进程的持有登记并换新锁（父进程的池与派工线程不在子进程里）。
def _reset_after_fork() -> None:
    global _LOCK, _QUEUED
    _LOCK = threading.Lock()
    _QUEUED = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)
