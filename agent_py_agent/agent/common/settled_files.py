# LLM: 同一个文件（设备、inode、大小、修改时间、变更时间都没动）内容一定没变：改内容、换文件、改权限、改属主都会动变更时间。
#   戳先于读取拿到，而且那时已经放稳（见 cache_freshness），同一个时间刻度里又被改写的不会当成没变。链接不算，它指的东西会自己变。
#   这里只省掉重复打开，每次仍然问一次系统，所以不会看不见别的进程刚写的。
# 模块用途: 没变过的小文件不再打开、没变过的文件夹不再列一遍。
"""没变过的小文件和文件夹，看一眼元数据就够了。"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

from .bounded_byte_cache import ShardedByteBudgetCache
from .cache_freshness import cache_entry_trustworthy, cache_stat_signature

# measured: 实验室里一个人的设置文件都在 1 KB 上下，模型目录几 KB；1,000 个人各 8 个约 2 MB
_SETTLED_TOTAL_BYTES = 8 * 1024 * 1024
_SETTLED_ENTRIES_COUNT = 16384  # measured: 一个人不到 12 个这样的小文件，1,000 个人约 12,000 个
_SETTLED = ShardedByteBudgetCache("settled_files", max_entries=_SETTLED_ENTRIES_COUNT, max_bytes=_SETTLED_TOTAL_BYTES)
_SIGNATURE_SIZE_BYTES = 200  # measured: 一个文件的签名是五个整数的元组，sys.getsizeof 合计约 200 字节

_Answer = TypeVar("_Answer")


# 函数用途: 看这一眼的时候，它是不是已经放稳了；读得再慢，也按看的那一刻算。
def _was_settled(signature: tuple[int, ...], looked_at: int) -> bool:
    return cache_entry_trustworthy(max(signature[3:]) + time.time_ns() - looked_at)


# 函数用途: 文件的内容；和上次读的是同一份就直接给上次的字节，否则交给 read 读。文件不在时照常抛 FileNotFoundError。
def settled_bytes(path: str | os.PathLike[str], read: Callable[[str], bytes]) -> bytes:
    name, looked_at = os.fspath(path), time.time_ns()
    info = os.lstat(name)
    if not stat.S_ISREG(info.st_mode):
        return read(name)
    signature = cache_stat_signature(info)
    kept = _SETTLED.get(name)
    if kept is not None and kept[0] == signature:
        return kept[1]
    content = read(name)
    if _was_settled(signature, looked_at):
        _SETTLED.put(name, (signature, content), len(name) + len(content))
    return content


# 函数用途: 文件夹里的名字；文件夹没变过就直接给上次列出来的。文件夹不在是空的。
def settled_names(directory: str | os.PathLike[str]) -> tuple[str, ...]:
    name, looked_at = os.fspath(directory), time.time_ns()
    try:
        info = os.stat(name)
    except (FileNotFoundError, NotADirectoryError):  # absent: 从来没有往这个文件夹里放过东西，等于一个名字也没有
        return ()
    if not stat.S_ISDIR(info.st_mode):
        return ()
    signature, key = cache_stat_signature(info), name + os.sep
    kept = _SETTLED.get(key)
    if kept is not None and kept[0] == signature:
        return kept[1]
    names = tuple(sorted(os.listdir(name)))
    if _was_settled(signature, looked_at):
        _SETTLED.put(key, (signature, names), len(key) + sum(map(len, names)))
    return names


# LLM: 以 root 运行时 SQLite 每次打开 -wal 都重设一遍属主，只读也会动它的变更时间；提交必改大小或修改时间，所以 -wal 只看到修改时间。
# 函数用途: 一个文件此刻的代次；没有这个文件是 None。
def _signature_or_none(name: str) -> tuple[int, ...] | None:
    try:
        signature = cache_stat_signature(os.lstat(name))
    except FileNotFoundError:  # absent: 没有这个文件本身就是可比的样子，它一出现签名就对不上
        return None
    return signature[:4] if name.endswith("-wal") else signature


# LLM: 签名先于 look 取得，看的途中有人改，下一次就对不上。数据库要连它的 -wal 一起列：提交先只写在那里。
# 函数用途: 从这几个文件得出的结论；它们一个都没变过就直接给上次的，否则重新得出。question 是这个问题的名字，同名必须问的是同一件事。
def settled_answer(question: str, files: Sequence[str | os.PathLike[str]], look: Callable[[], _Answer]) -> _Answer:
    looked_at = time.time_ns()
    signatures, key = tuple(_signature_or_none(os.fspath(path)) for path in files), question + "\0"
    kept = _SETTLED.get(key)
    if kept is not None and kept[0] == signatures:
        return kept[1]
    answer = look()
    if all(signature is None or _was_settled(signature, looked_at) for signature in signatures):
        _SETTLED.put(key, (signatures, answer), len(key) + _SIGNATURE_SIZE_BYTES * len(signatures))
    return answer


class SettledFile:
    """没变过就不再打开的小文件，可以直接交给 json_io.read_json_object_report。"""

    __slots__ = ("_read", "path")

    def __init__(self, path: str | os.PathLike[str], read: Callable[[str], bytes]) -> None:
        self.path, self._read = os.fspath(path), read

    def read_bytes(self) -> bytes:
        return settled_bytes(self.path, self._read)

    def __str__(self) -> str:
        return self.path
