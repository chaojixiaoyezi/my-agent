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


def cmd_update(args, *, rehearsal=None) -> int:
    if rehearsal is not None:
        # 仅显式注入、无真实安装器的演练。参数解析器及真实安装路径均不提供此对象。
        from .storage_export import rehearse_rollback

        return rehearse_rollback(getattr(args, "package", None), rehearsal)
    if package := getattr(args, "package", None):
        reason = installation_maintenance.apply_offline_update(package, storage_check=_check_package_storage)
        print({
            "storage_export_required": (
                "已有运行库使用第 3 代存储，无法确认此包兼容，未启动安装器。"
                "回退必须由新版先反向导出数据（export-back）；此功能尚未提供，暂不能回退。"
            ),
            "storage_inventory_unknown": "无法核实所有运行库的代际，未启动安装器。请保留当前版本，待配置或数据可用后重试。",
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


def _check_package_storage(prefix: Path) -> str:
    # 只在已核验离线身份后加载。配置优先级与安装器 _resolve_adoption_roots 一致。
    try:
        from ..agent.common.configured_home import configured_home_root
        from ..agent.runtime_db.offline_generation_adoption import check_update_storage
        from ..agent.settings import load_config

        default = prefix / "data"
        roots = [default]
        path = default / "config" / "agent_config.yaml"
        try:
            path.lstat()
        except FileNotFoundError:
            pass
        else:
            if path.resolve(strict=True) != path or not path.is_file():
                return "storage_inventory_unknown"
            config = load_config(path)
            if config.config_parse_diagnostics:
                return "storage_inventory_unknown"
            configured = configured_home_root(config, env={"MY_AGENT_HOME": str(default)})
            if configured:
                root = Path(configured).expanduser()
                if not root.is_absolute():
                    return "storage_inventory_unknown"
                if root != default:
                    roots.append(root)
        return check_update_storage(roots)
    except (ImportError, OSError, ValueError, RuntimeError):
        return "storage_inventory_unknown"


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
