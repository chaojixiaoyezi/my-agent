"""库里的大正文压着存。

一行装不进一页时，每改一次要连溢出页、空闲页清单和库头页一起写；压到一页以内，就只写它自己那一页。
样子：四字节标记、十位十进制原文长度、zlib 数据。长度写在头上，问大小时不解压。
"""
from __future__ import annotations

import zlib

_MARK = b"\x00kz1"
_HEAD = _MARK + b"%010d"
PACKED_HEAD_SIZE_BYTES = len(_HEAD % 0)  # measured: 2026-12-24 头固定 14 字节：4 字节标记加 10 位长度


def pack(body: bytes) -> bytes:
    """正文在库里的样子；压不小就原样存，恰好以标记开头的也压，读到标记就一定是压过的。"""
    packed = _HEAD % len(body) + zlib.compress(body, 1)
    return packed if len(packed) < len(body) or body.startswith(_MARK) else body


def unpack(stored: bytes) -> bytes:
    """库里那一栏还原成正文。"""
    if not stored.startswith(_MARK):
        return bytes(stored)
    try:
        return zlib.decompress(stored[PACKED_HEAD_SIZE_BYTES:])
    except zlib.error:  # keep: 坏掉的一条原样交出去，读的人按坏记录处理，跟文件内容坏了一样
        return bytes(stored)


def packed_size(head: bytes, stored_size: int) -> int:
    """正文字节数：压过的写在开头，没压过的就是库里那一栏的长度。"""
    return int(head[len(_MARK):PACKED_HEAD_SIZE_BYTES]) if head.startswith(_MARK) else stored_size


def size_sql(column: str) -> str:
    """正文字节数的 SQL 写法，不解压；但装不进一页的大正文会整条读进来。"""
    mark = len(_MARK)
    return (f"CASE WHEN substr({column},1,{mark})=X'{_MARK.hex()}' "
            f"THEN CAST(substr({column},{mark + 1},{PACKED_HEAD_SIZE_BYTES - mark}) AS INTEGER) "
            f"ELSE length({column}) END")
