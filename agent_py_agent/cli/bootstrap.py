from __future__ import annotations

# LLM: CLI 早期启动只依赖标准库和 common/config_paths 的纯路径实现；不能导入 settings、Agent 或其它重型运行模块。
# 模块用途: 提供命令行启动的路径引用、终端编码设置和通用参数开关；默认配置路径由低层唯一实现负责，保持首屏轻量。
import errno
import os
import stat
import sys
from importlib import import_module
from pathlib import Path

from ..agent.common.config_paths import DEFAULT_CONFIG as DEFAULT_CONFIG
from ..agent.common.config_paths import default_config_path as default_config_path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAPABILITY_CONFIG = ROOT / "config" / "capability_config.yaml"


# LLM: Keep this parser helper runtime-free; chat and non-chat parsers share its exact option
# contract, so changing either flag requires updating every parser-focused test.
# 函数用途: 给支持恢复上下文的命令添加一对互斥开关，并用 None 表示沿用配置默认值。
def add_resume_context_switches(command) -> None:
    group = command.add_mutually_exclusive_group()
    group.add_argument(
        "--resume-context",
        dest="resume_context",
        action="store_true",
        help="本次请求临时启用恢复上下文注入",
    )
    group.add_argument(
        "--no-resume-context",
        dest="resume_context",
        action="store_false",
        help="本次请求临时关闭恢复上下文注入",
    )
    command.set_defaults(resume_context=None)


def resume_context_override(args) -> bool | None:
    return getattr(args, "resume_context", None)


def add_capability_config_arg(parser) -> None:
    parser.add_argument(
        "--capability-config",
        default=str(DEFAULT_CAPABILITY_CONFIG),
        help="能力路由配置文件路径，默认使用 config/capability_config.yaml",
    )


# LLM: This is the sole stdio reconfiguration entrypoint. It must remain safe before config
# loading and preserve replacement semantics for malformed output on every CLI path.
# 函数用途: 在命令解析和界面启动前把标准输入输出统一为 UTF-8，避免中文终端因编码报错退出。
def configure_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if callable(getattr(stream, "reconfigure", None)):
            _reconfigure_stdio_stream(stream_name, stream)


# LLM: Failure to reconfigure one stream is observable but non-fatal; do not turn a terminal
# encoding mismatch into a CLI startup blocker.
# 函数用途: 单独设置一条标准流；失败时写入原始 stderr，同时允许程序继续启动。
def _reconfigure_stdio_stream(stream_name: str, stream) -> None:
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception as exc:
        # 捕获器可能在 Python 创建 TextIOWrapper 后把原文件描述符改接管道。
        # 文件对象缓存的可 seek 属性不再可信，只依据当前 fd 确认这次 ESPIPE。
        if isinstance(exc, OSError) and exc.errno == errno.ESPIPE and _is_stdio_pipe(stream):
            return
        print(
            f"stdio reconfigure failed stream={stream_name} error_code={type(exc).__name__} error={exc}",
            file=sys.__stderr__,
        )


def _is_stdio_pipe(stream) -> bool:
    try:
        return stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def deferred_cli_handler(module: str, name: str):
    """从定义模块按需取得原处理器，解析、帮助和版本阶段只登记声明。"""
    def invoke(args):
        return getattr(import_module(module, __package__), name)(args)

    invoke.__name__ = name
    return invoke


def bind_json_cli_handler(parser, module: str, name: str) -> None:
    """登记机器可读输出选项和对应的延迟处理器。"""
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.set_defaults(func=deferred_cli_handler(module, name))
