"""停机的最后一道期限：到点还没结束就直接结束进程，下次启动按被强杀处理。

某个用户的目录不响应时，等他那条线程、等它手里的锁、读他的账，哪一处都可能回不来；旧进程不退，新的就接不了班，所有人都没有服务。
"""
from __future__ import annotations

import os
import threading
import time

from .fd_wait import fd_ready

_ALLOWED = threading.Event()


def allow_forced_end() -> None:
    """只由独占进程的入口（python -m agent_py_agent）调用。网关跑在别的程序里时，不能替它结束进程。"""
    _ALLOWED.set()


def end_process_by(deadline: float, code: int) -> None:
    """期限按 time.monotonic()；期限前进程自己结束就什么也不做。可以设几次，最早的那个算数。"""
    if _ALLOWED.is_set():
        threading.Thread(target=_end, args=(deadline, code), name="process-end-deadline", daemon=True).start()


def _end(deadline: float, code: int) -> None:
    # measured: 期限由停机流程给出：12-22 真网关停机期限过后最多 1 秒就结束，这里再多等 10 秒才动手。
    time.sleep(max(0.0, deadline - time.monotonic()))
    try:
        # 日志和标准输出的锁可能正在没回来的线程手里，只能直接写描述符；管道满了没人读就不写。
        if fd_ready(2, write=True, timeout=0):
            os.write(2, f"PROCESS_END_FORCED pid={os.getpid()} code={code} next_action=check the folders of the users\n".encode())
    finally:
        os._exit(code)
