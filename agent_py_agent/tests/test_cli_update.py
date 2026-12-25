"""my-agent update 自更新命令测试:安装来源探测 + 更新计划/执行(monkeypatch git/pip,不真跑)。

雏鸟学飞:普通用户/agent 一条 `my-agent update` 就能升级。这里钉死核心逻辑:
① git 检出(含 worktree 的 .git 文件)被认出 ② 非 git 安装给明确指引不瞎跑 ③ 无上游时 --check 诚实
不谎报"有更新" ④ pull 失败返回非 0 ⑤ 成功时报 before→after。

注:_git 收参数序列(args: Sequence[str]),不用 *args(架构守卫禁产品代码用可变位置参数),故 fake 也按
(repo, args) 签名,args[0] 仍是 git 子命令。
"""

from __future__ import annotations

import sys
from argparse import ArgumentParser, Namespace
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common import installation_maintenance as M
from agent_py_agent.cli import storage_export
from agent_py_agent.cli import update as U


@pytest.fixture(autouse=True)
def _packages_are_empty_shells(monkeypatch):
    from agent_py_agent.tests.test_storage_wiring import take_shells_for_older_packages

    take_shells_for_older_packages(monkeypatch)


def test_detect_install_source_is_git_in_repo() -> None:
    s = U.detect_install_source()
    assert s.kind == "git" and s.repo is not None and (s.repo / ".git").exists()  # 含 worktree 的 .git 文件


def test_cmd_update_non_git_returns_1(monkeypatch, capsys) -> None:
    monkeypatch.setattr(U, "detect_install_source", lambda: U.InstallSource("pip", None))
    rc = U.cmd_update(Namespace(check=False))
    assert rc == 1
    assert "pip install" in capsys.readouterr().out  # 给明确指引,不瞎跑 git


def test_check_update_no_upstream_is_honest(monkeypatch, capsys) -> None:
    monkeypatch.setattr(U, "detect_install_source", lambda: U.InstallSource("git", Path("/tmp/x")))

    def fake_git(repo, args):
        if args[0] == "fetch":
            return 0, ""
        if args[0] == "rev-parse":
            return 0, "abc123"
        if args[0] == "rev-list":
            return 128, "no upstream"  # 无上游 → 算不出 behind
        return 0, ""

    monkeypatch.setattr(M, "_git", fake_git)
    rc = U.cmd_update(Namespace(check=True))
    out = capsys.readouterr().out
    assert rc == 0 and "无法判断" in out  # ⭐ 诚实:不谎报"有更新可用"


def test_check_update_up_to_date(monkeypatch, capsys) -> None:
    monkeypatch.setattr(U, "detect_install_source", lambda: U.InstallSource("git", Path("/tmp/x")))
    monkeypatch.setattr(M, "_git", lambda repo, args: (0, "0" if args[0] == "rev-list" else "abc123"))
    assert U.cmd_update(Namespace(check=True)) == 0
    assert "已是最新" in capsys.readouterr().out


def test_apply_update_pull_fail_returns_1(monkeypatch, capsys) -> None:
    monkeypatch.setattr(U, "detect_install_source", lambda: U.InstallSource("git", Path("/tmp/x")))

    def fake_git(repo, args):
        if args[0] == "rev-parse":
            return 0, "abc123"
        if args[0] == "pull":
            return 1, "本地有改动"  # pull 失败
        return 0, ""

    monkeypatch.setattr(M, "_git", fake_git)
    rc = U.cmd_update(Namespace(check=False))
    assert rc == 1 and "git pull 失败" in capsys.readouterr().out


def test_apply_update_success_reports_before_after(monkeypatch, capsys) -> None:
    monkeypatch.setattr(U, "detect_install_source", lambda: U.InstallSource("git", Path("/tmp/x")))
    commits = iter(["aaa111", "bbb222"])  # before, after

    def fake_git(repo, args):
        if args[0] == "rev-parse":
            return 0, next(commits)
        if args[0] == "pull":
            return 0, "Updated"
        return 0, ""

    monkeypatch.setattr(M, "_git", fake_git)
    monkeypatch.setattr(M, "_pip_install_editable", lambda repo: (0, "ok"))
    rc = U.cmd_update(Namespace(check=False))
    out = capsys.readouterr().out
    assert rc == 0 and "aaa111 → bbb222" in out and "更新完成" in out


def test_apply_update_pip_fail_returns_1(monkeypatch, capsys) -> None:
    monkeypatch.setattr(U, "detect_install_source", lambda: U.InstallSource("git", Path("/tmp/x")))
    monkeypatch.setattr(M, "_git", lambda repo, args: (0, "abc" if args[0] == "rev-parse" else ""))
    monkeypatch.setattr(M, "_pip_install_editable", lambda repo: (1, "依赖装失败"))
    rc = U.cmd_update(Namespace(check=False))
    assert rc == 1 and "依赖刷新失败" in capsys.readouterr().out  # 代码更新了但依赖失败 → 报警


def _offline_refusal(monkeypatch, capsys, prefix, package, *, check=True, reason="storage_export_required"):
    # 模拟安装身份核实后才进入的回调，不运行安装器、导回或停服，也不依赖主机上的安装。
    def offline(path, *, storage_check, check_only):
        assert (path, check_only) == (package, check)
        return storage_check(prefix)

    rollback, stop = Mock(return_value=0), Mock()
    monkeypatch.setattr(M, "apply_offline_update", offline)
    monkeypatch.setattr(U, "_check_package_storage", lambda *a, **kw: reason)
    monkeypatch.setattr(storage_export, "package_scope", lambda _: object())
    monkeypatch.setattr(storage_export, "rollback", rollback)
    monkeypatch.setattr(storage_export, "_stop", stop)
    monkeypatch.setattr(sys, "argv", ["/other/__main__.py"])
    parser = ArgumentParser(prog="my-agent")
    U.add_update_subcommand(parser.add_subparsers())
    args = parser.parse_args(["update", "--package", str(package)] + (["--check"] if check else []))
    assert args.func(args) == 1
    stop.assert_not_called()
    if check:
        rollback.assert_not_called()
    else:
        rollback.assert_called_once()
    return capsys.readouterr().out


@pytest.mark.parametrize("relative", [False, True])
def test_check_explains_export_without_starting_rollback(monkeypatch, capsys, tmp_path, relative):
    monkeypatch.chdir(tmp_path)
    prefix = tmp_path / "app's folder"
    package = tmp_path / "旧版 $file; (1).run"
    text = _offline_refusal(monkeypatch, capsys, prefix, Path(package.name) if relative else package)
    first, second, last = text.splitlines()
    assert first.startswith("storage_export_required：")
    assert all(word in first for word in ("只检查", "未导回", "未停服", "未安装"))
    assert all(word in second for word in ("存储切换", "总会", "未验证", "不代表回退会失败"))
    assert "自动导回" in last and "export-back" in last and "再安装" in last
    assert "管理员决定" in last and "--package" not in last and str(prefix) not in last and package.name not in last


@pytest.mark.parametrize(("prefix", "package"), [
    ("relative", "/bad/old.run"),
    ("/bad/\x1b", "/bad/old.run"),
    ("/bad", "/bad/a\nb.run"),
    ("/bad", "~/old.run"),
])
def test_check_omits_command_if_paths_are_uncertain(monkeypatch, capsys, prefix, package):
    lines = _offline_refusal(monkeypatch, capsys, Path(prefix), Path(package)).splitlines()
    assert len(lines) == 3
    assert "--check" not in lines[-1] and "export-back" in lines[-1] and "管理员决定" in lines[-1]
    assert all("/" not in line and line.isprintable() for line in lines)


def test_export_still_required_after_real_mode_retry(monkeypatch, capsys):
    text = _offline_refusal(monkeypatch, capsys, Path("/app"), Path("/old.run"), check=False)
    assert text == "storage_export_required：本次导回后仍有第三代运行库或待完成交接，未启动安装器。请保留当前版本和输出，核对交接进度后，从同一新版入口重试。\n"


def test_wal_check_keeps_its_own_repair_step(monkeypatch, capsys):
    text = _offline_refusal(monkeypatch, capsys, Path("/app"), Path("/old.run"), reason="storage_wal_incomplete")
    assert text == (
        "storage_wal_incomplete：数据库日志与索引缺少一项。本次只检查，未停服或安装。"
        "正式更新须先通过停服前检查，才能停服修复并重新核实数据。\n"
    )
