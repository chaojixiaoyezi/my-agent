
from __future__ import annotations

# LLM: 模块导入本身就是启动边界，顶层依赖必须保持轻量；只有实际需要完整路由时
# 才加载管理命令族与扩展发现，不在导入阶段初始化业务状态。
# 模块用途: 构建命令行解析器并分发命令；chat/resume 走轻量入口，让 TUI 不必等待所有管理
# 命令和插件加载，其他命令仍使用完整解析器。

"""builds the argparse root and delegates subcommand registration.

给人看的解释：
这个文件现在只做一件事：创建顶层 parser，然后把各命令族交给
`cli.commands` 下的注册模块。命令参数细节和执行逻辑都不再堆在这里。
"""

import argparse
import sys
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING

from .argv_compat_v1 import CanonicalArgumentParser, CanonicalCommandRegistrar
from .bootstrap import configure_stdio, default_config_path, deferred_cli_handler
from .chat_command_parser import add_chat_subcommands, add_workspace_arguments

if TYPE_CHECKING:
    from ..agent.extensions import ExtensionRegistry


# LLM: 全量解析器先装配内置规范树，再切换扩展注册阶段；扩展不可复用保留名或修改内置处理器。
# 顶层与run共用目录字段；传入的扩展已经由main加载，本函数不加载配置或执行任何业务。
# skills保留技能候选确认入口，admin password/identities保留密码与身份绑定入口。
# 函数用途: 构建包含全部内置命令和扩展命令的解析器，供管理命令、测试和帮助页使用。
def build_parser(extension_registry: ExtensionRegistry | None = None) -> argparse.ArgumentParser:
    parser = _build_root_parser()
    parser.add_subparsers(dest="command")
    subparsers = CanonicalCommandRegistrar(parser)

    from .admin_identity_commands import add_admin_identity_subcommands
    from .background_main_agent import add_background_main_agent_subcommands
    from .commands import (
        add_bench_model_command,
        add_collaboration_subcommands,
        add_feishu_subcommands,
        add_guidance_subcommand,
        add_operations_subcommands,
        add_task_subcommands,
    )
    from .config_cmd import add_config_subcommands
    from .contracts_commands import add_contracts_subcommand
    from .skill_proposal_commands import add_skill_subcommands
    from .subagents import add_subagents_subcommands
    from .subcommands_basic import (
        add_basic_subcommands,
        add_local_store_subcommands,
        add_memory_subcommands,
    )
    from .subcommands_gateway import (
        add_adapter_subcommand,
        add_daemon_subcommand,
        add_gateway_subcommands,
    )
    from .update import add_update_subcommand

    parser.set_defaults(func=deferred_cli_handler(".gateway_client", "cmd_default"))

    add_basic_subcommands(subparsers)
    add_workspace_arguments(subparsers.choices["run"])
    add_bench_model_command(subparsers)
    add_contracts_subcommand(subparsers)
    add_memory_subcommands(subparsers)
    add_skill_subcommands(subparsers)
    add_local_store_subcommands(subparsers)
    add_guidance_subcommand(subparsers)
    add_subagents_subcommands(subparsers)
    add_daemon_subcommand(subparsers)
    add_gateway_subcommands(subparsers)
    add_adapter_subcommand(subparsers)
    add_task_subcommands(subparsers)
    add_operations_subcommands(subparsers)
    add_background_main_agent_subcommands(subparsers)
    add_collaboration_subcommands(subparsers)
    add_update_subcommand(subparsers)
    add_config_subcommands(subparsers)
    add_feishu_subcommands(subparsers)
    add_admin_identity_subcommands(subparsers)
    from .credential_commands import add_credential_subcommands

    add_credential_subcommands(subparsers)
    # 已退役的 space/team 仍占用原名字：任何参数都只得到一句明确的“已移除”，不落入 argparse 报错。
    for name in ("space", "team"):
        retired = subparsers.add_parser(name, help=argparse.SUPPRESS, add_help=False)
        retired.add_argument("removed_args", nargs=argparse.REMAINDER)
        retired.set_defaults(func=_retired_business_command, retired_command=name)

    if extension_registry is not None:
        subparsers.begin_extensions()
        extension_registry.register_cli_commands(subparsers)

    memory = subparsers.choices["memory"]
    memory_actions = next(a for a in memory._actions if isinstance(a, argparse._SubParsersAction))
    doctor = memory_actions.choices["doctor"]
    doctor.add_argument("--compat-view", choices=["v1"], default="", help=argparse.SUPPRESS)
    doctor.add_argument("--scope", choices=["runtime", "memory", "all"], default="memory")
    return parser


_RETIRED_COMMAND_TEXT = {
    "space": "my-agent space 已移除：业务空间已并入普通会话，原会话和历史都保留，不需要任何操作，直接在会话里继续即可。",
    "team": "my-agent team 已移除：命名后台代理和团队已退役，派活直接在会话里说明，需要时会自动委派给子代理。",
}


# LLM: 不加载配置、不连 Gateway、不执行任何旧业务；只输出固定说明并以非零码结束。
# 函数用途: 处理已退役的 space/team 命令。
def _retired_business_command(args) -> int:
    print(_RETIRED_COMMAND_TEXT[args.retired_command], file=sys.stderr)
    return 2


# LLM: Fast parser intentionally registers only interactive commands and never loads extensions.
# Extensions can add sibling CLI commands but cannot change the canonical built-in chat contract.
# 函数用途: 构建只含 chat/resume 的轻量解析器，用于尽快进入交互界面。
def build_interactive_parser() -> argparse.ArgumentParser:
    parser = _build_root_parser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_chat_subcommands(subparsers)
    return parser


# LLM: 顶层参数和显式目录由完整/轻量解析器复用；不得在注册期导入Agent或初始化状态。
# 函数用途: 创建两种解析器共用的顶层参数，保证配置路径和普通终端开关语义一致。
def _build_root_parser() -> argparse.ArgumentParser:
    parser = CanonicalArgumentParser(
        prog="my-agent",
        description="Simple Python3 CLI Agent with memory, dynamic prompt and subagents.",
    )
    parser.add_argument(
        "--config",
        default=str(default_config_path()),
        help="配置文件路径；默认读取 MY_AGENT_CONFIG，未设置时使用随包配置",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="使用普通终端聊天模式，不进入应用内滚动历史界面",
    )
    from ..agent.common.build_identity import get_build_identity

    build_info = get_build_identity()
    version_text = f"my-agent {build_info.get('version', '')}"
    if build_info.get("git_sha"):
        version_text += f" ({build_info['git_sha']})"
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=version_text,
        help="显示版本与构建信息并退出",
    )
    add_workspace_arguments(parser)
    parser.legacy_input_boundary = True
    return parser


# 预解析只识别快速启动的内置命令。无命令仍为 chat，两个 status 入口单独走只读诊断。
# 普通停止走轻量入口；显式交接或处置资源仍用完整的解析器和扩展。
def _interactive_command(argv: Sequence[str]) -> str:
    bootstrap = argparse.ArgumentParser(add_help=False)
    bootstrap.add_argument("--config")
    bootstrap.add_argument("--plain", action="store_true")
    add_workspace_arguments(bootstrap)
    _, remaining = bootstrap.parse_known_args(list(argv))
    if not remaining:
        return "chat"
    if remaining[:2] == ["gateway", "stop"] and all(
        arg.partition("=")[0] in {"--kill", "--timeout", "--reason"} or not arg.startswith("--")
        for arg in remaining[2:]
    ):
        return "gateway stop"
    if remaining[:2] == ["gateway", "run"]:
        return "gateway run"
    if remaining[:2] == ["gateway", "status"]:
        return "gateway status"
    if remaining[:2] == ["dev", "storage"]:
        return "storage"
    return remaining[0] if remaining[0] in {"chat", "resume", "status", "storage", "gateway", "update"} else ""


# LLM: 与路由预解析共用目录别名；只给无命令启动补chat，保留顶层显式目录字段与位置。
# The interactive parser requires an explicit subcommand. Inject `chat` only when the
# pre-parser proved that no command remains after root options; never rewrite an unknown route.
# 函数用途: 给裸启动补上内部 chat 子命令，同时保留 --config/--plain 等顶层参数的位置和含义。
def _interactive_argv(argv: Sequence[str], command: str) -> list[str]:
    bootstrap = argparse.ArgumentParser(add_help=False)
    bootstrap.add_argument("--config")
    bootstrap.add_argument("--plain", action="store_true")
    add_workspace_arguments(bootstrap)
    _, remaining = bootstrap.parse_known_args(list(argv))
    if remaining or command != "chat":
        return list(argv)
    return [*argv, "chat"]


# LLM: 预检 argv 是否为帮助或版本查询，在触碰任何文件系统配置或扩展发现之前快速分流，
# 确保损坏或不存在的配置路径不破坏基础 CLI 的自省能力（BIZ-010）。
# 函数用途: 判断命令行参数中是否包含帮助或版本开关（遇到 -- 停止判定）。
def _is_help_or_version_invocation(argv: Sequence[str]) -> bool:
    target_flags = {"-h", "--help", "-V", "--version"}
    for token in argv:
        if token == "--":
            break
        if token in target_flags:
            return True
    return False


# LLM: Dispatch interactive commands before extension/config bootstrap; all other routes preserve
# the existing full parser and extension registration behavior. argv injection exists for tests.
# 函数用途: 交互命令轻量解析，其余命令使用完整解析器。
def main(argv: Sequence[str] | None = None) -> int:
    entered = time.monotonic()
    configure_stdio()
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    interactive_command = _interactive_command(effective_argv)
    if interactive_command in {"chat", "resume"}:
        parser = build_interactive_parser()
        args = parser.parse_args(_interactive_argv(effective_argv, interactive_command))
        args.app_scrollback = not bool(getattr(args, "plain", False))
        return args.func(args)

    from .host_state_guard import host_state_read_only_guard

    # H3：在模型命令的沙箱里宿主状态只读，CLI 起不来时给结构化错误码（只看宿主设的标记和错误码，见 host_state_guard）。
    with host_state_read_only_guard():
        if interactive_command in {"status", "storage", "gateway status", "gateway stop", "gateway run"}:
            # 固有控制命令不构造其他管理命令和扩展，仍在宿主只读门内使用原注册参数。
            parser = _build_root_parser()
            subparsers = parser.add_subparsers(dest="command")
            if interactive_command == "status":
                from .subcommands_basic import add_status_subcommand

                add_status_subcommand(subparsers)
            elif interactive_command == "storage":
                from .subcommands_basic import add_storage_subcommand

                add_storage_subcommand(CanonicalCommandRegistrar(parser))
            elif interactive_command == "gateway run":
                from .subcommands_gateway import add_gateway_run_route

                add_gateway_run_route(subparsers)
            elif interactive_command == "gateway stop":
                from .subcommands_gateway import add_gateway_stop_route

                add_gateway_stop_route(subparsers)
                parser.set_defaults(_gateway_stop_started_at=entered)
            else:
                from .subcommands_gateway import add_gateway_status_route

                add_gateway_status_route(subparsers)
            try:
                args = parser.parse_args(effective_argv)
                args.app_scrollback = not bool(getattr(args, "plain", False))
                return args.func(args)
            except SystemExit as exc:
                return int(exc.code or 0)

        # BIZ-010: Help and version flags must succeed without loading external config.
        if _is_help_or_version_invocation(effective_argv):
            parser = build_parser(None)
            try:
                args = parser.parse_args(effective_argv)
                return args.func(args)
            except SystemExit as exc:
                return int(exc.code or 0)

        # 命令沙箱可能看不见宿主配置。先用内置参数树把停服操作交给原入口拒绝，其他命令照常加载扩展。
        if interactive_command in {"gateway", "update"}:
            from .gateway_host_guard import in_agent_command

            if in_agent_command():
                parser = build_parser(None)
                try:
                    args = parser.parse_args(effective_argv)
                except SystemExit as exc:
                    return int(exc.code or 0)
                if ((args.command == "gateway" and args.gateway_command in {"start", "stop", "restart"})
                        or (args.command == "update" and args.package and not args.check)):
                    return args.func(args)

        from ..agent.extensions import load_extension_registry
        from ..agent.settings import load_config

        bootstrap = argparse.ArgumentParser(add_help=False)
        bootstrap.add_argument("--config", default=str(default_config_path()))
        bootstrap_args, _ = bootstrap.parse_known_args(effective_argv)
        config = load_config(bootstrap_args.config)
        extension_registry = load_extension_registry(config.extension_plugins)
        parser = build_parser(extension_registry)
        try:
            args = parser.parse_args(effective_argv)
        except SystemExit as exc:
            return int(exc.code or 0)
        args.app_scrollback = not bool(getattr(args, "plain", False))
        return args.func(args)
