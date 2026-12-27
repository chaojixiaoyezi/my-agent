"""SQLite 原始码和主码。只依赖标准库，坏件读取不反向导入运行库的恢复入口。"""
from __future__ import annotations

import sqlite3


def sqlite_error_codes(error: BaseException) -> tuple[int | None, int | None]:
    if not isinstance(error, sqlite3.Error):
        return None, None
    # absent: Python 解码或调用方构造的异常可能没有原生错误码，不从异常文字推测。
    code = getattr(error, "sqlite_errorcode", None)
    if type(code) is not int:
        return None, None
    # 大正文的溢出页在截断点之后，短读等同坏页。其他读盘故障仍按环境故障上报。
    return code, sqlite3.SQLITE_CORRUPT if code == sqlite3.SQLITE_IOERR_SHORT_READ else code & 0xFF
