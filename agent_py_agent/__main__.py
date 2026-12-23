from __future__ import annotations

"""CLI module entrypoint for `python -m agent_py_agent`."""

import atexit
import os
import sys
import threading

from .cli.parser import main as _cli_main


def main(argv=None):
    from .agent.common.native_repairs import refuse_unrepaired_runtime

    # 在改接标准输出之前检查：派工进程的日志里才看得到这句话。
    refuse_unrepaired_runtime(sys.argv[1:] if argv is None else argv)
    from .agent.io.bounded_process_log import bounded_stdio_from_environment

    with bounded_stdio_from_environment():
        return _cli_main(argv)


# LLM: 网关、适配器和终端结束时，后台线程还在跑。解释器自己的收尾先冻结这些线程再拆模块：锁若在冻结的线程手里，就没有人再放，主线程一碰到便
#   永远等下去。进程不结束，launchd/systemd 就不会再拉起，重启和更新后没有人被服务。2026-12-22 实测私有网关 12 次停止有 2 次如此：
#   一次停在线程池回收回调的队列锁上；另有停在 stderr 的锁上，或一秒后以 SIGABRT 收场（被当成崩溃重启）。
#   这里按解释器的次序等非守护线程、跑完全部退出步骤，再直接结束进程，不拆模块；与标准库 multiprocessing 结束子进程的做法相同。
#   没有别的线程时照旧交给解释器。
# 函数用途: 命令正常返回后结束进程，不让仍在运行的后台线程拖住它。
def _end_process(code: int) -> None:
    if threading.active_count() > 1:
        threading._shutdown()
        atexit._run_exitfuncs()
        sys.stdout.flush()
        os._exit(code or 0)  # 没有返回值与 SystemExit(None) 一样算成功
    raise SystemExit(code)


if __name__ == "__main__":
    from .agent.common.process_end import allow_forced_end

    allow_forced_end()
    _end_process(main())
