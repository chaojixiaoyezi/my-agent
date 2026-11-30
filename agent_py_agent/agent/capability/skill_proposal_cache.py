"""把无文件名的 SQLite 排序投影交给共享池租借、压力驱逐和空闲回收。"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import struct
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from ..common import json_io
from ..common.nofollow_fs import (
    file_identity_snapshot,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..io.sqlite_connection import TrackedSQLiteConnection
from ..io.sqlite_pool import PooledSqlite
from ..user_space.owner_quota import OwnerQuotaChange

# 原提案扫描单片的正式默认上限，同时限制可丢弃提示的物理长度。
PROPOSAL_CHANGE_WINDOW = 256
PROPOSAL_WRITE_LOCK = ".proposals"
# 代次、末序号、是否正在改变规范叶，以及按时序排列的提案 ID。
_HEADER = struct.Struct(">4s16sQB")
# 每条技能提案变更在日志中写入的定长提案标识字节数。
_KEY_BYTES = 12
_DIGEST_BYTES = hashlib.sha256().digest_size


def _journal_path(directory: Path) -> Path:
    # 原子替换的暂存与发布都在 owner 数据根，不能改变提案目录自身的代次。
    return directory.with_name(f".{directory.name}-changes")


def proposal_writer_active(directory: Path) -> bool:
    """仅把既有同 inode 的 POSIX 排他锁争用视为写者在场，不创建、收权或等待。"""
    if json_io.fcntl is None:
        return False
    path = directory / (PROPOSAL_WRITE_LOCK + ".lock")
    try:
        fd = open_readonly_file_beneath(directory, (path.name,))
    except (OSError, NotImplementedError):
        return False
    try:
        try:
            json_io._flock_shared_descriptor(fd, blocking=False)
        except BlockingIOError:
            return json_io._descriptor_matches_lock_path(fd, path)
        except OSError:
            return False
        return False
    finally:
        os.close(fd)


def proposal_changes_stamp(directory: Path) -> tuple | None:
    """只读廉价的叶身份以核对并发替换；文件内容和权限仍以正式提案为准。"""
    try:
        info, changed = file_identity_snapshot(_journal_path(directory))
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or changed is None:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def read_proposal_publication(directory: Path, limit: int) -> tuple[str, int, tuple[str, ...], bool] | None:
    """返回同一代最近的有序文件名，seq - len(names) 以前的变化需重新核验。"""
    if type(limit) is not int or limit < 1:
        return None
    try:
        journal = _journal_path(directory)
        raw = read_bytes_beneath(journal.parent, (journal.name,),
            max_bytes=_HEADER.size + _KEY_BYTES * PROPOSAL_CHANGE_WINDOW + _DIGEST_BYTES)
    except (OSError, ValueError):
        return None
    if raw is None or len(raw) < _HEADER.size + _KEY_BYTES + _DIGEST_BYTES:
        return None
    content = raw[:-_DIGEST_BYTES]
    if hashlib.sha256(content).digest() != raw[-_DIGEST_BYTES:]:
        return None
    magic, generation, ordinal, pending = _HEADER.unpack_from(content)
    keys = content[_HEADER.size:]
    if magic != b"SPJ2" or pending not in (0, 1) or len(keys) % _KEY_BYTES or ordinal < len(keys) // _KEY_BYTES:
        return None
    keys = keys[-_KEY_BYTES * min(limit, PROPOSAL_CHANGE_WINDOW):]
    names = tuple(keys[i:i + _KEY_BYTES].hex() + ".json" for i in range(0, len(keys), _KEY_BYTES))
    return generation.hex(), ordinal, names, bool(pending)


def read_proposal_changes(directory: Path, limit: int) -> tuple[str, int, tuple[str, ...]] | None:
    publication = read_proposal_publication(directory, limit)
    return publication[:3] if publication is not None else None


def note_proposal_change(path: Path, *, limit: int, admission, pending=False, reserved=(), restart=False) -> bool:
    """尽力记录已开始或已结清的叶变更；提示缺失由原目录检查补证。"""
    if admission is None or limit < 1:
        return False
    limit = min(limit, PROPOSAL_CHANGE_WINDOW)
    try:
        key = bytes.fromhex(path.stem)
        if len(key) != _KEY_BYTES or path.name != key.hex() + ".json":
            return False
        old = read_proposal_publication(path.parent, limit)
        # 新写者进入时发现前一轮仍在进行，旧游标不能把两次写错认为连续且已知。
        if restart or old is None or (pending and old[3]) or (old[1] + 1).bit_length() > 64:
            generation, ordinal, names = uuid.uuid4().hex, 0, ()
        else:
            generation, ordinal, names, _ = old
        keys = b"".join(bytes.fromhex(name[:-5]) for name in names) + key
        content = _HEADER.pack(b"SPJ2", bytes.fromhex(generation), ordinal + 1, pending) + keys[-_KEY_BYTES * limit:]
        data = content + hashlib.sha256(content).digest()
        journal = _journal_path(path.parent)
        admission.check([*reserved, OwnerQuotaChange(journal, len(data))], staging_bytes=len(data), reclaimable=True)
        write_bytes_atomic_beneath(journal.parent, (journal.name,), data, durable=False)
        return True
    except Exception as exc:  # noqa: BLE001 已经发生的正式写入不因可重建提示而变为失败。
        logging.getLogger(__name__).debug("skill proposal change journal deferred", exc_info=exc)
        return False


@contextmanager
def publishing_proposal(path: Path, *, limit: int, admission, reserved=()):
    """原写锁内先公布将修改的叶；成功、失败或取消均结清，提示不能代替原件。"""
    prepared = note_proposal_change(path, limit=limit, admission=admission, pending=True, reserved=reserved)
    try:
        yield
    finally:
        note_proposal_change(path, limit=limit, admission=admission, restart=not prepared)


class _ProposalPool(PooledSqlite):
    _replace_idle_cache = True

    def _identity(self) -> tuple[int, int] | None:
        # 库本身匿名且随物理连接销毁；来源目录换 inode 后不能采用原投影。
        try:
            info = self.path.parent.lstat()
        except FileNotFoundError:
            return None
        return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def proposal_projection_pool(directory: Path, initialize: Callable[[sqlite3.Connection], None]) -> PooledSqlite:
    return _ProposalPool(
        directory / ".proposal-projection",
        verify_open=partial(sqlite3.connect, "", check_same_thread=False, cached_statements=0,
                            timeout=0, factory=TrackedSQLiteConnection),
        ensure_schema=initialize,
    )
