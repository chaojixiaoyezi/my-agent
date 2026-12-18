"""只借读调用方已打开的 SQLite 主库描述符；不获取权限、不创建连接或关闭另一个描述符。"""
from __future__ import annotations

import os
import stat
from pathlib import Path


# 函数用途: 借读一个现有 FD 的库头；读前读后 fstat 都必须仍是同一 inode，FD 被关闭或复用则放弃。
def borrowed_sqlite_header(descriptor: int, identity: tuple[int, int], *, size: int = 20) -> bytes | None:
    try:
        before = os.fstat(descriptor)
        if (before.st_dev, before.st_ino) != identity:
            return None
        header = os.pread(descriptor, size, 0)
        after = os.fstat(descriptor)
    # absent: 借读的 FD 可能已被 SQLite 关闭或复用（EBADF）：这个 FD 上没有库头，只作构建提示
    except (OSError, ValueError):
        return None
    return header if (after.st_dev, after.st_ino) == identity else None


def scan_open_sqlite_header(identity: tuple[int, int], *, size: int = 20) -> tuple[int | None, bytes]:
    try:
        # 只查本进程当前活 FD，不扫描历史目录；数据库的打开/关闭仍全由 SQLite 管理。
        with os.scandir("/dev/fd") as entries:
            for entry in entries:
                try:
                    descriptor = int(entry.name)
                # absent: /dev/fd 里不是数字的名字不是描述符
                except ValueError:
                    continue
                header = borrowed_sqlite_header(descriptor, identity, size=size)
                if header is None:
                    continue
                return descriptor, header
    # absent: 没有 /dev/fd 的平台或本进程列不了它：没有可借读的库头，结果只作构建提示
    except OSError:
        pass
    return None, b""


def opened_sqlite_writer_version(db: Path) -> str | None:
    """已打开的普通主库：版本有效时仅给出上次写库的构建提示，不能证明业务布局或 WAL 状态。"""
    try:
        details = os.lstat(db)
        # absent: Windows 没有 os.pread：读不了库头，就没有构建提示
        if not hasattr(os, "pread") or not stat.S_ISREG(details.st_mode):
            return None
        _, header = scan_open_sqlite_header((details.st_dev, details.st_ino), size=100)
    # absent: 主库不在或读不了时没有构建提示；docstring 说明它只是上次写库的提示，不证明任何状态
    except OSError:
        return None
    if (len(header) != 100 or header[:16] != b"SQLite format 3\x00"
            or header[24:28] != header[92:96]):
        return None
    version = int.from_bytes(header[96:100], "big")
    major, rest = divmod(version, 1_000_000)
    if major != 3:
        return None
    minor, patch = divmod(rest, 1_000)
    return f"{major}.{minor}.{patch}"
