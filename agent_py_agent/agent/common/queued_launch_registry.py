# LLM: T7-05：进程内后台派工在受管池里排队时既没有 pid 也没有 runner 心跳，排得久了会被后台启动残留判定当成
#   宿主已死而回收重派，旧条目留在队列里白占名额。受管池把"本进程队列里还拿着的 launch_id"登记在这里，残留判定
#   （subagents.process_control）据此不回收。只登记排队阶段：出队开跑后由 runner 心跳接管存活判定。
#   放在 common 层，subagents 与 agent_core 都能引用而不跨层。
# 模块用途: 记录本进程受管派工池里仍在排队的后台启动 launch_id。
from __future__ import annotations

import os
import threading

# 排队 launch_id 集合的保护锁；只做集合增删查，不嵌套别的锁。
_LOCK = threading.Lock()
# 本进程受管派工池里仍在排队的 launch_id。
_QUEUED: set[str] = set()


# 函数用途: 登记一个进入受管池队列的 launch_id。
def hold_queued_launch(launch_id: str) -> None:
    if launch_id:
        with _LOCK:
            _QUEUED.add(launch_id)


# 函数用途: 撤销一个 launch_id 的排队登记（出队开跑、交接失败或停机丢弃时）。
def release_queued_launch(launch_id: str) -> None:
    if launch_id:
        with _LOCK:
            _QUEUED.discard(launch_id)


# 函数用途: 判断一个 launch_id 是否仍在本进程受管池队列里。
def queued_launch_held(launch_id: str) -> bool:
    if not launch_id:
        return False
    with _LOCK:
        return launch_id in _QUEUED


# 函数用途: fork 子进程丢弃父进程的排队登记并换新锁（父进程的池不在子进程里）。
def _reset_after_fork() -> None:
    global _LOCK, _QUEUED
    _LOCK = threading.Lock()
    _QUEUED = set()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)
