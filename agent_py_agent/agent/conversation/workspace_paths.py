from __future__ import annotations

"""LLM: 运行路径验证与业务目录授权分离；旧 tasks 运行链接保持可恢复，新归档位于 runs。

模块用途: 验证当前用户的宿主运行引用，兼容旧审计工作区。
"""

from pathlib import Path

from ..common.home_paths import canonical_task_root, resolved_work_paths
from ..path_access_policy import TASK_ROOT_LAYOUT, real_path


# LLM: 此根只供宿主运行身份与恢复使用，不能作为普通文件操作的权限白名单。
# 函数用途: 返回内部运行或 Audit 的默认归档根。
def durable_work_root(owner_home: str | Path, work_kind: str) -> Path:
    owner = real_path(Path(owner_home).expanduser())
    return owner / ("audits" if str(work_kind or "").strip().lower() == "audit" else "runs")


# LLM: 验证真实路径归属；包含旧归档根只为结构化历史兼容，不从目录正文或命名推断权限。
# 函数用途: 检查运行记录仍属于当前用户，防止恢复时串到其他用户。
def validated_durable_work_path(
    owner_home: str | Path,
    task_path: str | Path,
    work_kind: str,
    *,
    require_directory: bool = False,
) -> Path:
    owner, path = resolved_work_paths(owner_home, task_path)
    kind = str(work_kind or "").strip().lower()
    roots = (owner / name for name, _ in TASK_ROOT_LAYOUT if not kind or (kind == "audit") == (name == "audits"))
    root = next((candidate for candidate in roots if path.is_relative_to(candidate)), None)
    if root is None:
        raise ValueError("durable work path is outside its owner run and audit roots")
    if path == root:
        raise ValueError("durable work path must be below its owner root")
    if require_directory and not path.is_dir():
        raise ValueError("durable work path is not a directory")
    return path



__all__ = [
    "canonical_task_root",
    "durable_work_root",
    "validated_durable_work_path",
]
