"""my-agent 自更新命令的参数、步骤展示与退出码。"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from ..agent.common import installation_maintenance
from ..agent.common.installation_maintenance import (
    InstallSource,
    apply_update_steps,
    detect_install_source,
    rollback_update_steps,
    update_status,
)
from . import older_package


def add_update_subcommand(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("update", allow_abbrev=False, help="自更新:拉取最新代码并刷新依赖")
    parser.add_argument("--check", action="store_true", help="只检查有没有更新,不实际更新")
    parser.add_argument("--package", type=Path, help="离线更新包 .run；保留当前安装目录、配置和数据")
    parser.set_defaults(func=cmd_update)


def cmd_update(args, *, rehearsal=None) -> int:
    if rehearsal is not None:
        # 仅显式注入、无真实安装器的演练。参数解析器及真实安装路径均不提供此对象。
        from .storage_export import rehearse_rollback

        return rehearse_rollback(getattr(args, "package", None), rehearsal)
    if package := getattr(args, "package", None):
        from .gateway_host_guard import refuse_gateway_command

        check_only = bool(getattr(args, "check", False))
        if not check_only and refuse_gateway_command(offline_update=True):
            return 2
        reported = False
        capacity = ""

        def prepare(prefix):
            nonlocal reported, capacity
            from .storage_export import package_scope

            try:
                scope = package_scope(prefix)
            except Exception:
                return "storage_inventory_unknown"
            try:
                # 先问清楚旧包读得懂什么，再停服务：装不了的包不该让人先断线。
                older = older_package.older_than_installed(package, prefix)
            except older_package.PackageUnusable as error:
                reported = True
                print(f"{error}本次未停服、未导回、未安装。")
                return "invalid_package"
            reason = _check_package_storage(prefix, expected=scope)
            if older is None and reason == "storage_export_required":
                reason = _without_going_back(scope)
            if check_only and reason in ("storage_export_required", "storage_wal_incomplete"):
                from .storage_export import _capacity_check

                _, summary, plan = _capacity_check(scope)
                if reason == "storage_export_required":
                    capacity = summary
                elif plan is not None and (plan.deferred or plan.deferred_owners):
                    capacity = "\n" + summary
            if not check_only and reason in ("storage_export_required", "storage_wal_incomplete"):
                from .storage_export import rollback

                reported = True
                if rollback(args, prefix=prefix, expected=scope) != 0:
                    return reason
                reported = False
                reason = _check_package_storage(prefix, expected=scope)
            if older is not None and not check_only and reason == "ready":
                _fit_monitors(older, args, prefix, scope)
            return reason

        reason = installation_maintenance.apply_offline_update(package, storage_check=prepare, check_only=check_only)
        if reported:
            return 1
        if check_only and reason == "ready":
            print("离线包与代际预检通过，未停服或安装。")
            return 0
        print({
            "storage_export_required": (
                "storage_export_required：已有第三代运行库或待完成交接。本次只检查，未导回数据，未停服，未安装。\n"
                f"{capacity} 存储切换完成后，预检总会停在这里。本次未验证能否回退，不代表回退会失败。\n"
                "请管理员决定是否安排停服回退；正式回退会先自动导回数据（export-back），成功后再安装已确认的旧包。"
                if check_only else
                "storage_export_required：本次导回后仍有第三代运行库或待完成交接，未启动安装器。请保留当前版本和输出，核对交接进度后，从同一新版入口重试。"
            ),
            "storage_wal_incomplete": (
                "storage_wal_incomplete：数据库日志与索引缺少一项。本次只检查，未停服或安装。"
                f"正式更新须先通过停服前检查，才能停服修复并重新核实数据。{capacity}" if check_only else
                "storage_wal_incomplete：停服后仍有数据库缺少日志或索引，未启动安装器。"
            ),
            "storage_inventory_unknown": "无法核实所有运行库的代际，未启动安装器。请保留当前版本，待配置或数据可用后重试。",
            "invalid_package": "离线包不存在、不是 .run 文件，或检查后文件已改变；未启动安装器。请核对原包的文件名和发布摘要。",
            "offline_install_not_found": "当前程序不是离线安装实例，未启动安装器。请用原安装目录的 bin/my-agent-preview --version 核对入口和版本，不要用安装命令代替检查。",
            "offline_marker_invalid": "当前离线安装标记不一致，未启动安装器。请核对原安装目录与所属账号，并查看服务状态；不要改写标记。",
        }[reason])
        return 1
    source = detect_install_source()
    if source.kind == "offline":
        print('当前是离线安装，尚未检查或安装更新。请从原安装目录运行 bin/my-agent-preview update --package "/路径/新包.run" --check；检查通过后去掉 --check 才会真正更新。')
        return 1
    if source.kind != "git" or source.repo is None:
        print("⚠️ my-agent 不是从 git 检出安装的(可能是 pip 包)。请用 `pip install --upgrade ...` 或重跑安装脚本更新。")
        return 1
    if bool(getattr(args, "check", False)):
        return _check_update(source.repo)
    return _apply_update(source.repo)


def _without_going_back(scope) -> str:
    """同一版或更新的包认得现在的数据，不用先导回旧布局；上一次导回没做完的，仍要先接着做完。"""
    from ..agent.user_space.storage_control import pending

    try:
        return "storage_export_required" if any(pending(home) for home in scope.roots) else "ready"
    except (OSError, ValueError, sqlite3.Error):  # keep: 进度读不清就不装，和原来的盘点一样交代为无法核实
        return "storage_inventory_unknown"


# LLM: 走到这里数据已经导回旧布局，或者从来没切换过。停服务由这里做完，装旧版的安装器只管装和启动。
# 函数用途: 退回旧版前停好服务，把旧版不认识的监控设置去掉，并告诉管理员去掉了什么。
def _fit_monitors(older: older_package.OlderPackage, args, prefix: Path, scope) -> None:
    from .storage_export import _record_services

    services = _record_services(prefix, scope)
    if services.members or services.active:
        services.stop(args, prefix, lambda: None)
    for line in older_package.fit_monitors(older, scope.roots):
        print(line, flush=True)


def _check_package_storage(prefix: Path, *, expected=None) -> str:
    roots = ()
    try:
        from ..agent.io.readonly_sqlite import wal_coverage_unavailable
        from ..agent.runtime_db.offline_generation_adoption import check_update_storage
        from ..agent.user_space.storage_control import pending
        from .storage_export import package_scope

        scope = package_scope(prefix)
        if expected is not None and scope != expected:
            return "storage_inventory_unknown"
        roots = scope.roots
        reason = check_update_storage(roots, readonly_shm=True)
        if reason == "ready" and any(pending(home) for home in roots):
            reason = "storage_export_required"
    except Exception as exc:
        if not roots or not wal_coverage_unavailable(exc):
            return "storage_inventory_unknown"
        reason = "storage_wal_incomplete"
    try:
        if reason == "storage_wal_incomplete":
            # 缺旁件可能先在运行库或首根出现。其余进度库也须可核实，不能吞掉独立的拒绝。
            for home in roots:
                try:
                    pending(home)
                except OSError as exc:
                    if not wal_coverage_unavailable(exc):
                        raise
        return reason if package_scope(prefix) == scope else "storage_inventory_unknown"
    except Exception:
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
