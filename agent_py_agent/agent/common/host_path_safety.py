"""宿主可信根及候选目录的路径预检。"""

import os
import stat
from pathlib import Path


def lstat_mode_or_none(path: Path, *, follow_symlinks: bool = False) -> int | None:
    """确认路径不存在时返回 None；其他元数据读取错误原样上抛。"""
    try:
        return (os.stat if follow_symlinks else os.lstat)(path).st_mode
    except (FileNotFoundError, NotADirectoryError):  # absent: ENOENT/ENOTDIR 确认路径不存在；其余 OSError 原样上抛
        return None


def is_real_directory_within(root: str | Path, directory: Path) -> bool:
    """预检调用方提供的可信根和规范候选路径，逐级拒绝根下的符号链接。"""
    current = Path(root)
    try:
        parts = directory.relative_to(current).parts
    except ValueError:
        return False
    for part in parts:
        current = current / part
        if current.is_symlink():
            return False
    return directory.is_dir()


def is_real_directory_within_or_raise(root: str | Path, directory: Path) -> bool:
    """预检调用方提供的可信根和规范候选路径，逐级拒绝根下的符号链接；读取错误原样上抛。"""
    current = Path(root)
    if not directory.is_relative_to(current):
        return False
    parts = directory.relative_to(current).parts
    mode: int | None = None
    for part in parts:
        current = current / part
        mode = lstat_mode_or_none(current)
        if mode is None or stat.S_ISLNK(mode):
            return False
    if not parts:
        mode = lstat_mode_or_none(directory, follow_symlinks=True)
    return mode is not None and stat.S_ISDIR(mode)
