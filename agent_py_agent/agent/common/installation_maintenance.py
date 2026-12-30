"""主机安装来源识别、本地预检和安装维护步骤。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .process_spawn import spawn_run


@dataclass(frozen=True)
class InstallSource:
    """安装来源:kind=git(可 git pull 自更新)/ pip(需 pip --upgrade)/ unknown。"""

    kind: str
    repo: Path | None


class UpdatePreflightError(RuntimeError):
    """报告本地安装条件不满足的具体原因，供调用方映射到自己的协议。"""

    def __init__(self, reason: str, *, source: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.source = source


def _private_release_marker() -> tuple[Path, bool] | None:
    """从运行中的解释器定位首个私有发行标记并核验其身份。"""
    launch = Path(sys.executable)
    runtime, executable = launch.parent.parent, launch.resolve()
    # runtime 可单独搬出项目，解释器仍须属于启动它的那个运行目录。
    if runtime.name == "runtime" and runtime.is_symlink() and runtime.resolve() / "bin" == executable.parent:
        executable = runtime.parent.resolve() / launch.relative_to(runtime.parent)
    for prefix in executable.parents:
        marker = prefix / ".my-agent-private-install.json"
        if marker.is_file():
            try:
                row = json.loads(marker.read_text(encoding="utf-8"))
                owner_uid = getattr(os, "getuid", None)
                valid = (
                    isinstance(row, dict)
                    and row.get("schema") == "my-agent.private-release.v1"
                    and owner_uid is not None
                    and row.get("owner_uid") == owner_uid()
                    and isinstance(row.get("prefix"), str) and Path(row["prefix"]).is_absolute()
                    and (row["prefix"] == str(prefix) or Path(row["prefix"]).samefile(prefix))
                )
            except (OSError, ValueError):
                valid = False
            return prefix, valid
    return None


def detect_install_source() -> InstallSource:
    """从 agent_py_agent 包目录向上找 .git → git 检出(可自更新);找不到 → pip 包。

    .git 用 exists() 不用 is_dir():worktree/submodule 下 .git 是个指向真 gitdir 的**文件**,
    git 命令照常工作。向上走兼容任意嵌套。
    """
    import agent_py_agent

    start = Path(agent_py_agent.__file__).resolve().parent
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return InstallSource("git", candidate)
    # 离线标记沿解释器前缀核身份，不能把数据 HOME 或任意 .run 文件当安装来源。
    marker = _private_release_marker()
    if marker is not None:
        _, valid = marker
        return InstallSource("offline" if valid else "unknown", None)
    return InstallSource("pip", None)


# LLM: 盘点时会把包读一遍，Linux 默认挂载下读取时间随之变化；拿整份 stat 比较，停服、导回都做完了却报“包不对”。
# 函数用途: 认出还是同一个文件、内容没有被写过。
def _package_identity(package: Path) -> tuple[int, ...]:
    info = package.stat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def apply_offline_update(
    package: Path, *, storage_check: Callable[[Path], str] | None = None, check_only: bool = False,
) -> str:
    """校验安装身份和更新包，成功时将当前进程交给原离线安装器。"""
    package = package.expanduser().resolve()
    if not package.is_file() or package.suffix != ".run":
        return "invalid_package"
    marker = _private_release_marker()
    if marker is None:
        return "offline_install_not_found"
    prefix, valid = marker
    if not valid:
        return "offline_marker_invalid"
    # 上层用本安装的真实数据根检查代际。无检查或无法证明兼容时不把控制权交给包。
    if storage_check is None:
        return "storage_inventory_unknown"
    identity = _package_identity(package)
    reason = storage_check(prefix)
    if reason != "ready":
        return reason if reason in ("storage_export_required", "storage_wal_incomplete") else "storage_inventory_unknown"
    if check_only:
        return "ready"
    # 导回可持续数分钟，不能把等待前核验的权限交给换过的包或路径。
    try:
        if _private_release_marker() != marker or package.resolve(strict=True) != package:
            return "offline_marker_invalid"
        if _package_identity(package) != identity:
            return "invalid_package"
    except OSError:
        return "invalid_package"
    sys.stdout.flush()  # 换程序不会替 Python 写出缓冲：输出接到日志时，前面说的话会整段丢掉
    os.execvp("bash", ["bash", str(package), "--update", "--prefix", str(prefix)])


def _git(repo: Path, args: Sequence[str]) -> tuple[int, str]:
    """跑一条 git 子命令(args 为参数序列),返回 (returncode, stdout+stderr 文本)。git 缺失/异常 → (127, 说明)。"""
    try:
        out = spawn_run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=180
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, f"git 执行失败: {type(exc).__name__}"
    return out.returncode, (out.stdout + out.stderr).strip()


def _current_commit(repo: Path) -> str:
    code, text = _git(repo, ["rev-parse", "--short", "HEAD"])
    return text if code == 0 else "unknown"


def _worktree_problem(code: int, text: str) -> str:
    if code != 0:
        return "worktree_status_unavailable"
    return "worktree_dirty" if text else ""


def preflight_git_update() -> tuple[Path, str]:
    """只读检查本机安装和干净的 Git 工作区，返回仓库路径与完整 HEAD。"""
    source = detect_install_source()
    if source.kind != "git" or source.repo is None:
        raise UpdatePreflightError("source_not_git", source=source.kind)
    repo = source.repo.resolve()
    reason = _worktree_problem(*_git(repo, ["status", "--porcelain"]))
    if reason:
        raise UpdatePreflightError(reason)
    code, commit = _git(repo, ["rev-parse", "--verify", "HEAD"])
    if code or re.fullmatch(r"[0-9a-fA-F]{40,64}", commit) is None:
        raise UpdatePreflightError("commit_unavailable")
    return repo, commit


def _pip_install_editable(repo: Path) -> tuple[int, str]:
    """用当前解释器的 pip 重装 editable(刷新依赖;代码本身 editable 已随 git pull 生效)。"""
    try:
        out = spawn_run(
            [sys.executable, "-m", "pip", "install", "-e", str(repo), "--quiet"],
            capture_output=True, text=True, timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, f"pip 执行失败: {type(exc).__name__}"
    return out.returncode, (out.stdout + out.stderr).strip()


def _step(result: dict, callback: Callable[[dict], None] | None, name: str,
          *, code: int = 0, text: str = "", cli: str | None = None) -> None:
    """结构化步骤和展示分开，远程作业可逐步落盘而不用截获 stdout。"""
    record = {"step": name, "returncode": code, "text": text,
              "stream": "stderr" if code else "status"}
    if cli is not None:
        record["cli"] = cli
    result["steps"].append(record)
    if callback is not None:
        callback(dict(record))


def update_status(repo: Path | None = None, *, inspect_worktree: bool = True,
                  on_step: Callable[[dict], None] | None = None) -> dict:
    """诊断真实安装来源；失败保留诊断，不把 fetch/上游失败说成已是最新。"""
    source = detect_install_source() if repo is None else InstallSource("git", Path(repo))
    result = {"source": source.kind, "current": "unknown", "latest": "",
              "update_available": False, "dirty": False, "notes": [],
              "returncode": 0, "steps": []}
    if source.kind != "git" or source.repo is None:
        result["notes"].append("当前安装不是 git 检出，不能远程拉取更新。")
        return result
    repo = source.repo
    now = result["current"] = _current_commit(repo)
    code, text = _git(repo, ["fetch", "--quiet"])
    if code != 0:
        message = f"⚠️ 无法 fetch 远端(检查网络/远端配置)。当前: {now}"
        result.update(returncode=1, notes=[message])
        _step(result, on_step, "fetch", code=code, text=text, cli=message)
    else:
        _step(result, on_step, "fetch", text=text)
        behind_code, behind = _git(repo, ["rev-list", "--count", "HEAD..@{u}"])
        if behind_code != 0 or not behind.isdigit():
            message = f"⚠️ 无法判断更新:当前分支可能未设上游/远端无此分支。当前: {now}"
            result["notes"].append(message)
        elif behind == "0":
            message = f"✅ 已是最新({now}),无需更新。"
        else:
            result["update_available"] = True
            message = f"有更新可用:落后远端 {behind} 个提交(当前 {now})。跑 `my-agent update` 升级。"
        _step(result, on_step, "availability", code=behind_code, text=behind, cli=message)
        if inspect_worktree and behind_code == 0 and behind.isdigit():
            latest_code, latest = _git(repo, ["rev-parse", "--short", "@{u}"])
            if latest_code == 0:
                result["latest"] = latest[:64]
    if inspect_worktree:
        dirty_code, dirty = _git(repo, ["status", "--porcelain"])
        result["dirty"] = dirty_code != 0 or bool(dirty)
        if dirty_code != 0:
            result["notes"].append("无法核验工作区状态，远程更新将拒绝执行。")
    return result


def _clean_worktree(repo: Path, result: dict, callback) -> bool:
    code, text = _git(repo, ["status", "--porcelain"])
    _step(result, callback, "worktree", code=code, text=text)
    reason = _worktree_problem(code, text)
    if reason:
        result.update(returncode=1, reason=reason)
        return False
    return True


def apply_update_steps(repo: Path, *, on_step: Callable[[dict], None] | None = None,
                       refuse_dirty: bool = False, pre_commit: str | None = None) -> dict:
    """共享 git/pip 主链路；CLI 不新增 dirty 拒绝，远程入口显式选择保守检查。"""
    repo = Path(repo)
    result = {"returncode": 0, "steps": [], "pre_commit": "", "post_commit": ""}
    if refuse_dirty and not _clean_worktree(repo, result, on_step):
        return result
    before = result["pre_commit"] = pre_commit or _current_commit(repo)
    _step(result, on_step, "start", cli=f"当前: {repo} @ {before}\n拉取最新代码…")
    code, text = _git(repo, ["pull", "--ff-only"])
    if code != 0:
        result["returncode"] = 1
        _step(result, on_step, "pull", code=code, text=text,
              cli=f"❌ git pull 失败(本地可能有改动/分叉):\n{text}\n请手动处理后重试。")
        return result
    _step(result, on_step, "pull", text=text, cli="刷新依赖…")
    pip_code, pip_text = _pip_install_editable(repo)
    if pip_code != 0:
        result["returncode"] = 1
        _step(result, on_step, "install", code=pip_code, text=pip_text,
              cli=f"⚠️ 代码已更新但依赖刷新失败:\n{pip_text}\n手动跑 `pip install -e {repo}`。")
        return result
    _step(result, on_step, "install", text=pip_text)
    after = result["post_commit"] = _current_commit(repo)
    message = (f"✅ 已是最新({after}),无变化。" if before == after
               else f"✅ 更新完成:{before} → {after}。")
    _step(result, on_step, "complete", cli=message)
    return result
def rollback_update_steps(repo: Path, pre_commit: str, *,
                          on_step: Callable[[dict], None] | None = None) -> dict:
    """只回退准确提交并复用 editable 安装；拒绝脏工作区，绝不 reset --hard。"""
    repo = Path(repo)
    result = {"returncode": 0, "steps": [], "pre_commit": pre_commit, "post_commit": ""}
    if type(pre_commit) is not str or re.fullmatch(r"[0-9a-fA-F]{7,64}", pre_commit) is None:
        result.update(returncode=1, reason="invalid_pre_commit")
        return result
    if not _clean_worktree(repo, result, on_step):
        return result
    code, text = _git(repo, ["reset", "--keep", pre_commit])
    _step(result, on_step, "reset", code=code, text=text)
    if code != 0:
        result["returncode"] = 1
        return result
    pip_code, pip_text = _pip_install_editable(repo)
    _step(result, on_step, "install", code=pip_code, text=pip_text)
    result["returncode"] = 1 if pip_code else 0
    if not pip_code:
        result["post_commit"] = _current_commit(repo)
        _step(result, on_step, "complete", cli=f"✅ 已回退到 {pre_commit}。")
    return result
