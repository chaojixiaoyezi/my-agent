
from __future__ import annotations

"""wraps OS-level gateway process liveness and termination operations.

这个文件只处理进程层面的事情：pid 是否还活着、怎么礼貌停止、停止后等多久。
这样 gateway 的业务队列逻辑不用知道 Windows 和 Unix 的系统调用差异。
"""

import os
import signal
import time

from ..common.process_identity import linux_process_exited


def _linux_zombie(pid: int) -> bool:
    return linux_process_exited(pid)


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
