"""磁盘写满的唯一判据：文件调用报 ENOSPC，数据库报 SQLITE_FULL；中间层包过一层的，沿 raise ... from 的原因找。"""
from __future__ import annotations

import errno
import sqlite3


def is_disk_full(error: BaseException | None) -> bool:
    while error is not None:
        # absent: 不是数据库自己报出来的错误没有错误码，也就不是写满。
        if isinstance(error, sqlite3.Error) and getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_FULL:
            return True
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            return True
        error = error.__cause__
    return False
