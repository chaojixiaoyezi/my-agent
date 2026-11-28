"""把无文件名的 SQLite 排序投影交给共享池租借、压力驱逐和空闲回收。"""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Callable
from functools import partial
from pathlib import Path

from ..io.sqlite_connection import TrackedSQLiteConnection
from ..io.sqlite_pool import PooledSqlite


class _ProposalPool(PooledSqlite):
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
        replace_idle_cache=True,
    )
