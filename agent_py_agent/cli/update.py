"""my-agent 自更新命令的参数、步骤展示与退出码。"""
from __future__ import annotations

import argparse
from pathlib import Path

from ..agent.common import installation_maintenance
from ..agent.common.installation_maintenance import (
    InstallSource,
    apply_update_steps,
    detect_install_source,
    rollback_update_steps,
    update_status,
)


def add_update_subcommand(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("update", help="自更新:拉取最新代码并刷新依赖")
    parser.add_argument("--check", action="store_true", help="只检查有没有更新,不实际更新")
    parser.add_argument("--package", type=Path, help="离线更新包 .run；保留当前安装目录、配置和数据")
    parser.set_defaults(func=cmd_update)


def cmd_update(args) -> int:
    if package := getattr(args, "package", None):
        reason = installation_maintenance.apply_offline_update(package)
        print({
            "invalid_package": "请指定存在的离线 .run 更新包。",
            "offline_install_not_found": "当前程序不是离线安装实例，请用 bash 新包.run --update 识别已有实例。",
            "offline_marker_invalid": "当前离线安装标记不一致，未更新。",
        }[reason])
        return 1
    source = detect_install_source()
    if source.kind != "git" or source.repo is None:
        print("⚠️ my-agent 不是从 git 检出安装的(可能是 pip 包)。请用 `pip install --upgrade ...` 或重跑安装脚本更新。")
        return 1
    if bool(getattr(args, "check", False)):
        return _check_update(source.repo)
    return _apply_update(source.repo)


def _check_update(repo: Path) -> int:
    # CLI 保留原来的 git 调用顺序；远程诊断的额外探测不能改变旧 fake-git 契约。
    return update_status(repo, inspect_worktree=False, on_step=_print_step)["returncode"]


def _apply_update(repo: Path) -> int:
    return apply_update_steps(repo, on_step=_print_step)["returncode"]


def _print_step(step: dict) -> None:
    if "cli" in step:
        print(step["cli"])


__all__ = ["InstallSource", "add_update_subcommand", "cmd_update", "detect_install_source",
           "update_status", "apply_update_steps", "rollback_update_steps"]
