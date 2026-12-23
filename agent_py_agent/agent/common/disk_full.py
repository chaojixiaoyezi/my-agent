"""磁盘写满的唯一判据：文件调用报 ENOSPC，数据库报 SQLITE_FULL。"""
from __future__ import annotations

import errno
import sqlite3


def is_disk_full(error: BaseException | None) -> bool:
    if isinstance(error, sqlite3.Error):
        # absent: 不是数据库自己报出来的错误没有错误码，也就不是写满。
        return getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_FULL
    return isinstance(error, OSError) and error.errno == errno.ENOSPC
