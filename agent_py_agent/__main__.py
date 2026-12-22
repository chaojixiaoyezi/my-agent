from __future__ import annotations

"""CLI module entrypoint for `python -m agent_py_agent`."""

import sys

from .cli.parser import main as _cli_main


def main(argv=None):
    from .agent.common.native_repairs import refuse_unrepaired_runtime
    from .agent.io.bounded_process_log import bounded_stdio_from_environment

    # 在改接标准输出之前检查：派工进程的日志里才看得到这句话。
    refuse_unrepaired_runtime(sys.argv[1:] if argv is None else argv)
    with bounded_stdio_from_environment():
        return _cli_main(argv)

if __name__ == "__main__":
    raise SystemExit(main())
