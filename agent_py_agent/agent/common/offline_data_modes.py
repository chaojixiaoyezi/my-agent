"""已停写的私有安装：只收紧本人旧数据的模式位，不读取文件内容。"""
from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack
from pathlib import Path

from .nofollow_fs import (
    NoFollowPathError,
    directory_real_path,
    open_directory_beneath,
    open_verified_nofollow_directory,
)


def tighten_offline_data_modes(prefix: Path, *, pinned_root: int | None = None) -> tuple[int, int]:
    """从已校验的物理 prefix 锚定 data；返回修改数和跳过的条目数，不沿链接重新解析后代。"""
    owner = os.geteuid()
    changed = skipped = 0

    with ExitStack() as base:
        anchor = open_verified_nofollow_directory(prefix)
        base.callback(os.close, anchor)
        if os.fstat(anchor).st_uid != owner:
            raise ValueError("更新未收紧旧权限：安装目录不属于当前账户。")
        try:
            data = os.stat("data", dir_fd=anchor, follow_symlinks=False)
        except FileNotFoundError:
            if pinned_root is not None:
                raise ValueError("更新未收紧旧权限：原数据目录已变化。") from None
            return 0, 0
        if pinned_root is not None and not os.path.samestat(data, os.fstat(pinned_root)):
            raise ValueError("更新未收紧旧权限：原数据目录已变化。")

        def bound_path(fd, path, info):
            actual = directory_real_path(fd)
            if actual is not None:
                return actual == os.fsencode(path)
            # 无内核 FD 路径（例如未挂载 proc）的安装，逐段不跟链重开父目录并重新核对当前名称。
            parts = path.relative_to(prefix).parts
            try:
                parent = open_directory_beneath(prefix, parts[:-1], require_dir_fd=True)
                try:
                    current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                    return os.path.samestat(info, current)
                finally:
                    os.close(parent)
            except (FileNotFoundError, NotADirectoryError, NoFollowPathError):  # absent: the name no longer resolves (no-follow) to an entry, so this inode is not bound there
                return False

        def open_entry(parent, name, listed, path):
            nonlocal changed, skipped
            directory = stat.S_ISDIR(listed.st_mode)
            regular = stat.S_ISREG(listed.st_mode) and listed.st_nlink == 1
            if listed.st_uid != owner or listed.st_dev != data.st_dev or not (directory or regular):
                skipped += 1
                return None
            if not directory and not listed.st_mode & 0o022:
                return None
            flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if directory else 0)
            try:
                # 写门不截断/创建，只为无本人读权限的旧普通文件获取 chmod 句柄。
                try:
                    fd = os.open(name, flags | os.O_RDONLY, dir_fd=parent)
                except PermissionError:
                    if directory:
                        raise
                    fd = os.open(name, flags | os.O_WRONLY, dir_fd=parent)
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR):
                    try:
                        latest = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:  # absent: the entry left after the failed open; it is counted as skipped below
                        pass
                    else:
                        if (os.path.samestat(listed, latest) and latest.st_uid == owner
                                and (directory or latest.st_nlink == 1)):
                            raise
                skipped += 1
                return None
            keep = False
            try:
                info = os.fstat(fd)
                if (not os.path.samestat(listed, info) or info.st_uid != owner
                        or (not directory and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
                        or not bound_path(fd, path, info)):
                    skipped += 1
                    return None
                if info.st_mode & 0o022:
                    wanted = stat.S_IMODE(info.st_mode) & ~0o022
                    os.fchmod(fd, wanted)
                    applied = os.fstat(fd)
                    if (not os.path.samestat(info, applied) or applied.st_uid != owner
                            or (not directory and applied.st_nlink != 1) or stat.S_IMODE(applied.st_mode) != wanted):
                        raise ValueError("更新未收紧旧权限：文件系统未确认预期权限。")
                    changed += 1
                if directory:
                    keep = True
                    return fd
            finally:
                if not keep:
                    os.close(fd)
            return None

        if not stat.S_ISDIR(data.st_mode):
            raise ValueError("更新未收紧旧权限：data 不是可核实的真实目录。")
        root = prefix / "data"
        fd = open_entry(anchor, "data", data, root)
        if fd is None:
            raise ValueError("更新未收紧旧权限：data 的身份或归属未核实。")
        # 只保留当前祖先的描述符和枚举位置；不整树列表化，也不受 Python 递归层数限制。
        stack = []

        def descend(descriptor, directory):
            scope = ExitStack()
            try:
                scope.callback(os.close, descriptor)
                items = scope.enter_context(os.scandir(descriptor))
                stack.append((descriptor, directory, items, scope))
            except BaseException:
                scope.close()
                raise

        try:
            descend(fd, root)
            while stack:
                parent, directory, items, scope = stack[-1]
                entry = next(items, None)
                if entry is None:
                    stack.pop()
                    scope.close()
                    continue
                try:
                    listed = entry.stat(follow_symlinks=False)
                except FileNotFoundError:  # absent: the entry left between listing and stat; it is counted as skipped
                    skipped += 1
                    continue
                if entry.inode() != listed.st_ino:
                    skipped += 1
                    continue
                path = directory / entry.name
                child = open_entry(parent, entry.name, listed, path)
                if child is not None:
                    descend(child, path)
        finally:
            while stack:
                stack.pop()[-1].close()
    return changed, skipped
