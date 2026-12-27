"""网关主库坏了也要能自己起来：坏件整份留在旁边，平常的启动先建好新库，再把坏件里读得出来的记录放回去。

一个人的主库坏了由 runtime_db/salvage.py 抢救，只影响他自己；网关这一份是大家共用的，起不来就谁都用不了。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from ..io.sqlite_connection import sqlite_error_details
from . import kept_files

_LOGGER = logging.getLogger(__name__)
#: SQLite 用这两种主码说“文件坏了”和“这不是数据库”；忙、满、没权限、读盘出错都不算坏。
_DAMAGE_CODES = frozenset((sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB))
#: 有的页坏了，按行号走和按主键目录走坏在不同的地方，两条路都从头、从尾各走一遍，合起来漏得最少。
_WAYS_THROUGH = tuple(
    f"SELECT rowid FROM kept_files {way} {order}"
    for way, orders in (
        ("NOT INDEXED ORDER BY rowid", ("ASC", "DESC")),
        ("INDEXED BY sqlite_autoindex_kept_files_1 ORDER BY family", ("ASC, key ASC", "DESC, key DESC")),
    )
    for order in orders
)


def open_gateway_records(root: Path) -> None:
    """网关启动时接好自己的记录库；发现库坏了就换一份新的，再把读得出来的记录放回去。"""
    root = Path(root)
    # 自己走完停机的，库是好好关上的；被杀掉、断过电的先整库查一遍，坏在哪一页都看得见。
    aside = None if _ended_by_itself(root) else _set_aside_if_damaged(root)
    try:
        kept_files.enable_gateway_on_startup(root)
    except sqlite3.DatabaseError as error:
        if not _says_damaged(error):
            raise
        aside = _set_aside_if_damaged(root, check="integrity_check")  # 用的时候说坏了而快查看不出来：慢一点，连索引一起核
        if aside is None:
            raise
        kept_files.enable_gateway_on_startup(root)
    if aside is not None:
        back = kept_files.put_back_rows(root, _readable_rows(aside))
        _LOGGER.error("GATEWAY_DATABASE_RESCUED kept_as=%s records_back=%d", aside, back)


def _says_damaged(error: sqlite3.Error) -> bool:
    return sqlite_error_details(error)["sqlite_primary_code"] in _DAMAGE_CODES


# 函数用途: 上一个网关是不是自己走完停机的；看不出来就当作不是，多查一遍库。
def _ended_by_itself(root: Path) -> bool:
    try:
        state = json.loads((root / "gateway_state.json").read_bytes())
    except (OSError, ValueError):  # absent: 第一次启动没有这份状态；写了一半的状态正说明上次没走完停机
        return False
    return isinstance(state, dict) and state.get("status") == "stopped"


# LLM: 只在网关单实例启动锁里调用，本进程还没有别的连接开着这个库。飞书转接进程可能正开着它：改名以后它的旧连接还指着坏件，
#   下一次唤醒发现文件换了就自己重开。主文件最后改名，中间就不会有人在原来的路径上建出空库、把 WAL 当成没用的删掉。
# 函数用途: 整库查一遍，坏了就把主文件和 WAL 原样改名留在旁边，返回新名字；没坏返回 None。
def _set_aside_if_damaged(root: Path, *, check: str = "quick_check") -> Path | None:
    db = kept_files.db_path_for_root(root, "gateway")
    if not os.path.lexists(db) or _intact(db, check):
        return None
    kept_files.close_connections(root, scope="gateway")
    aside = db.with_name(f"{db.name}.damaged-{time.time_ns()}")
    for suffix in ("-wal", "-shm", ""):
        if os.path.lexists(f"{db}{suffix}"):
            os.rename(f"{db}{suffix}", f"{aside}{suffix}")
    _LOGGER.error("GATEWAY_DATABASE_DAMAGED kept_as=%s; a new one is built from the records that can still be read", aside)
    return aside


def _intact(db: Path, check: str) -> bool:
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)  # 只是来看：关上时不把 WAL 并进坏库
        try:
            return conn.execute(f"PRAGMA {check}(1)").fetchone()[0] == "ok"
        except UnicodeDecodeError:  # keep: SQLite 的报错里都带着坏字节，这就是目录页坏了，交给抢救
            return False
        except sqlite3.DatabaseError as error:
            if not _says_damaged(error):
                raise
            return False


def _readable_rows(aside: Path) -> Iterator[tuple[str, str, bytes, int]]:
    """坏一页只丢那一页：先找出还看得见的全部行号，再一行一行读，读不出来的那几行跳过。"""
    lost = 0
    with closing(sqlite3.connect(f"{aside.as_uri()}?mode=ro", uri=True, isolation_level=None)) as conn:
        conn.text_factory = bytes.decode  # 名字里有坏字节的行按解码错误停下，只丢这一行
        numbers: set[int] = set()
        for statement in _WAYS_THROUGH:
            try:
                conn.execute("PRAGMA writable_schema=ON")  # 文件比开头写的页数短时默认整份拒读，这样前半段仍读得出来
                numbers.update(number for (number,) in _until_damaged(conn, statement, ()))
            except sqlite3.DatabaseError as error:  # keep: 这条路一步也走不通，换下一条；都走不通就是一条也没有
                _LOGGER.warning("GATEWAY_DATABASE_WAY_CLOSED reason=%s", error)
        for number in sorted(numbers):
            row = next(_until_damaged(conn, "SELECT family,key,body,mtime_ns FROM kept_files WHERE rowid=?", (number,)), None)
            if row is None:
                lost += 1
            else:
                yield row
    _LOGGER.error("GATEWAY_DATABASE_READ kept_as=%s records_seen=%d records_unreadable=%d", aside, len(numbers), lost)


def _until_damaged(conn: sqlite3.Connection, statement: str, values: tuple[int, ...]) -> Iterator[tuple]:
    """逐行交回，走到坏页或文字读不出来的行就停；别的错照样抛出。"""
    try:
        yield from conn.execute(statement, values)
    except UnicodeDecodeError as error:  # keep: 这一行的名字坏了，读的一方算它丢了，接着读下一行
        _LOGGER.warning("GATEWAY_DATABASE_ROW_UNREADABLE reason=%s", error.reason)
    except sqlite3.DatabaseError as error:
        if not _says_damaged(error):
            raise
