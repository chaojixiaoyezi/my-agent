# LLM: 只用于能定位的普通文件或内存流，结果与 stream.read(limit) 逐字节相同。read(n) 先按 n 开缓冲再缩小：拿 4 MB 上限去读几 KB 的
#   文件，每次都用掉线程手里 4 MB 地址，无 GIL 的解释器要等所有线程过了安全点才准重用。连读几十个文件就用光一个 32 MB 段，线程只好
#   另拿新段；零星的长期对象散在越来越多的段里，网关内存就随时间一直涨。
# 模块用途: 有上限地读文件，缓冲按文件现有大小申请，不按上限。
from __future__ import annotations

import os
from typing import BinaryIO


# 函数用途: 从当前位置读到末尾，最多 limit 字节。
def read_at_most(stream: BinaryIO, limit: int) -> bytes:
    position = stream.tell()
    size = min(limit, max(0, stream.seek(0, os.SEEK_END) - position) + 1)
    stream.seek(position)
    raw = stream.read(size)
    # 多要的一个字节也读到了，说明取大小之后文件又变长：余下的照原来的读法。
    return raw + stream.read(limit - size) if len(raw) == size < limit else raw
