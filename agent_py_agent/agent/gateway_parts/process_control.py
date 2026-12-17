
from __future__ import annotations

"""wraps OS-level gateway process liveness and termination operations.

这个文件只处理进程层面的事情：pid 是否还活着、怎么礼貌停止、停止后等多久。
这样 gateway 的业务队列逻辑不用知道 Windows 和 Unix 的系统调用差异。
"""

import os
import signal
import sys
import time


def _linux_zombie(pid: int) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            stat = handle.read()
    except OSError:
        return False

    # comm 可含右括号；只认同一 PID 且状态字段完整的记录，不回收退出状态。
    comm, _, rest = stat.rpartition(")")
    if not comm.startswith(f"{pid} (") or not rest.startswith(" "):
        return False
    state, _, tail = rest[1:].partition(" ")
    return state in {"Z", "X"} and tail.partition(" ")[0].isdigit()


def is_pid_alive(pid: int) -> bool:

    if pid <= 0:
        return False
    if os.name == "nt":
        from ..common.heartbeat import windows_process_alive

        return windows_process_alive(pid) is not False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return not _linux_zombie(pid)


def terminate_pid(pid: int) -> None:

    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return


def wait_for_pid_exit(pid: int, timeout: float) -> bool:

    deadline = time.monotonic() + max(0.0, timeout)
    while (remaining := deadline - time.monotonic()) > 0:
        if not is_pid_alive(pid):
            return True
        time.sleep(min(0.2, remaining))
    return not is_pid_alive(pid)
