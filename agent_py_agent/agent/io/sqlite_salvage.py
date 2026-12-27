"""从已经判坏的只读 SQLite 副本分批取行。只把 SQLite 本身能读出的记录交给写方。"""
from __future__ import annotations

import os
import sqlite3
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import closing
from itertools import islice

from .sqlite_connection import sqlite_error_details
from .sqlite_header import scan_open_sqlite_header

_ENVIRONMENT_CODES = frozenset({
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_NOMEM, sqlite3.SQLITE_READONLY,
    sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN,
})
# SQLite 表键是有符号的 64 位整数，右端开区间不能绑定进 SQL。
_END = 1 << 63


def require_damage(error: sqlite3.Error | UnicodeDecodeError) -> None:
    """环境故障不能算成记录丢失。SQLite 报错里的坏字节和行内的坏字节同样处理。"""
    if sqlite_error_details(error).get("sqlite_primary_code") in _ENVIRONMENT_CODES:
        raise error


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def read_batch(conn, sql, parameters=()):
    """先结束读语句再让调用方写，保留遇错以前已经取到的行。"""
    batch = []
    try:
        with closing(conn.execute(sql, parameters)) as cursor:
            batch.extend(cursor)
    except (sqlite3.Error, UnicodeDecodeError) as error:
        require_damage(error)
        return batch, str(error)
    return batch, ""


def _separator(page: bytes, index: int) -> int:
    """表内页的分隔键在四字节子页号后，前八个字节每字节七位，第九个八位。"""
    pos = 12 + index * 2
    start = int.from_bytes(page[pos:pos + 2]) + 4
    value = 0
    for byte in page[start:start + 8]:
        value = (value << 7) | (byte & 127)
        if byte < 128:
            return value
    value = (value << 8) | page[start + 8]
    return value - 2 * _END if value >= _END else value


def _page_edges(conn, schema, table):
    """两个坏区之间可能只有一页好数据。倍增时用表内页的分隔键限制步长，避免一步跨过它。

    只借 SQLite 已经打开的描述符，不另开再关导致进程丢锁。不解码记录，不靠页号判定可读性：
    主文件可能比 WAL 旧，分隔键只能加一个探点，能否取行始终由带 WAL 的 SQL 决定。
    """
    databases, _ = read_batch(conn, "PRAGMA database_list")
    path = next((name for _, alias, name in databases if alias == schema), "")
    roots, _ = read_batch(conn, f"SELECT rootpage FROM {schema}.sqlite_master WHERE type='table' AND name=?", (table,))
    if not path or not roots or os.name != "posix":
        return
    info = os.stat(path)
    identity = info.st_dev, info.st_ino
    fd, header = scan_open_sqlite_header(identity)
    if fd is None or len(header) < 18:
        return
    size = int.from_bytes(header[16:18])
    if size == 1:
        size = 65536
    if size < 512 or size & (size - 1):
        return
    # 一次只保留当前树枝；断页、循环指针或残缺的单元指针都不能让提示本身阻碍抢救。
    branch = []

    def boundary(point):
        upper, number = _END, roots[0][0]
        depth = 0
        while type(number) is int and 0 < number <= info.st_size // size:
            if depth == len(branch) or branch[depth][0] != number:
                del branch[depth:]
                if any(item[0] == number for item in branch):
                    break
                current = os.fstat(fd)
                if (current.st_dev, current.st_ino) != identity:
                    break
                page = os.pread(fd, size, (number - 1) * size)
                current = os.fstat(fd)
                if (current.st_dev, current.st_ino) != identity or len(page) != size or page[0] != 5:
                    break
                count = int.from_bytes(page[3:5])
                if 12 + count * 2 > size:
                    break
                try:
                    keys = [_separator(page, i) for i in range(count)]
                except IndexError:  # keep: 分隔键落在半页之外，只用上一级边界，原件仍在
                    break
                if any(a >= b for a, b in zip(keys, keys[1:])):
                    break
                branch.append((number, page, keys))
            _, page, keys = branch[depth]
            offset = bisect_left(keys, point)
            if offset == len(keys):
                number = int.from_bytes(page[8:12])
            else:
                upper = min(upper, keys[offset] + 1)
                pos = 12 + 2 * offset
                cell = int.from_bytes(page[pos:pos + 2])
                number = int.from_bytes(page[cell:cell + 4])
            depth += 1
        return upper

    return boundary


def _after_damage(conn, sql, bad, edges):
    """bad 处连单行也读不到。先倍增，再在最后一个坏点和第一个可读点之间二分。"""
    def readable(start):
        rows, damage = read_batch(conn, sql, (start,))
        return not damage and (not rows or type(rows[0][0]) is int and rows[0][0] >= start)

    step, low = 1, bad
    while low < _END - 1:
        high = min(low + step, _END - 1)
        if edges is not None and step > 1:
            high = min(high, edges(low))
        if readable(high):
            while high > low + 1:
                mid = (low + high) // 2
                if readable(mid):
                    high = mid
                else:
                    low = mid
            return high
        low = high
        step = min(step * 2, 2 * _END)
    return _END


def stream_batches(conn, sql, parameters, batch_rows):
    """每段只开一条读语句。写方在取下一批之前提交，避免坏页让 SQLite 撤掉已交回的行。"""
    batch = []
    try:
        with closing(conn.execute(sql, parameters)) as cursor:
            while True:
                batch = []
                batch.extend(islice(cursor, batch_rows))
                if batch:
                    yield batch, ""
                if len(batch) < batch_rows:
                    return
    except (sqlite3.Error, UnicodeDecodeError) as error:
        require_damage(error)
        yield batch, str(error)


def rowid_batches(conn: sqlite3.Connection, schema: str, table: str, batch_rows: int,
                  *, start: int = -_END) -> Iterator[tuple[list[tuple], str]]:
    """按行号单向取 (rowid, *各列)。严格前进，即使损坏的页反复交出 0 也不会回头。"""
    # Python 还会解码结果列名。用位置别名隔开坏字节，避免在第一行之前就退出。
    info, error = read_batch(conn, "SELECT ncol FROM pragma_table_list WHERE schema=? AND name=? AND type='table'", (schema, table))
    if not info:
        yield [], error or "表定义不可读"
        return
    aliases = ",".join(f"c{i}" for i in range(info[0][0]))
    sql = (f"WITH records(id,{aliases}) AS (SELECT rowid,* FROM {schema}.{quote(table)} NOT INDEXED) "
           "SELECT * FROM records WHERE id>=? ORDER BY id")
    single = sql + " LIMIT 1"
    number = f"SELECT rowid FROM {schema}.{quote(table)} NOT INDEXED WHERE rowid>=? ORDER BY rowid LIMIT 1"
    edges = None
    while start < _END:
        with closing(stream_batches(conn, sql, (start,), batch_rows)) as batches:
            for rows, damage in batches:
                for i, row in enumerate(rows):
                    if type(row[0]) is not int or row[0] < start:
                        rows, damage = rows[:i], "rowid out of order"
                        break
                    start = row[0] + 1
                yield rows, damage
                if damage:
                    break
            else:
                return
        if start >= _END:
            return
        # Python 在交付当前行前会先走下一步，下一页坏了会连带丢掉上一行。LIMIT 1 不跨页。
        one, error = read_batch(conn, single, (start,))
        if one and type(one[0][0]) is int and one[0][0] >= start:
            yield one, ""
            start = one[0][0] + 1
        elif not one and not error:
            return
        else:
            # 行号还在，坏的是一条正文或它的溢出页。同页别的行仍要逐条读出。
            key, _ = read_batch(conn, number, (start,))
            if key and type(key[0][0]) is int and key[0][0] >= start:
                start = key[0][0] + 1
                continue
            if edges is None:
                edges = _page_edges(conn, schema, table)
            start = _after_damage(conn, number, start, edges)
