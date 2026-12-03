"""为固定根中的 JSON 记录共用原旁路锁，并在获取锁后复核父目录身份。"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .json_io import locked_json_path
from .nofollow_fs import NoFollowPathError, ensure_private_dir, open_directory_beneath


def directory_identity(root: Path, parts: tuple[str, ...]) -> tuple[int, int]:
    """逐段打开现有目录并读取设备和 inode。"""
    descriptor = open_directory_beneath(root, parts, require_dir_fd=True)
    try:
        info = os.fstat(descriptor)
        return info.st_dev, info.st_ino
    finally:
        os.close(descriptor)


@contextmanager
def locked_rooted_json_path(root: Path, parts: tuple[str, ...]) -> Iterator[None]:
    """使用既有 JSON 记录锁，需要时创建私有父目录。"""
    parent_parts = parts[:-1]
    ensure_private_dir(root)
    ensure_private_dir(root.joinpath(*parent_parts), canonical_root=root)
    before = directory_identity(root, parent_parts)
    with locked_json_path(root.joinpath(*parts)):
        if directory_identity(root, parent_parts) != before:
            raise NoFollowPathError("JSON 记录加锁期间父目录身份发生变化")
        yield
