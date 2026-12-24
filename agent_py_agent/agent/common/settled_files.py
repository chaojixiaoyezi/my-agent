# LLM: 同一个文件（设备、inode、大小、修改时间、变更时间都没动）内容一定没变：改内容、换文件、改权限、改属主都会动变更时间。
#   戳先于读取拿到，而且那时已经放稳（见 cache_freshness），同一个时间刻度里又被改写的不会当成没变。链接不算，它指的东西会自己变。
#   这里只省掉重复打开，每次仍然问一次系统，所以不会看不见别的进程刚写的。
# 模块用途: 没变过的小文件不再打开、没变过的文件夹不再列一遍。
"""没变过的小文件和文件夹，看一眼元数据就够了。"""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from itertools import islice
from typing import TypeVar

from .bounded_byte_cache import ShardedByteBudgetCache
from .cache_freshness import cache_entry_trustworthy, cache_stat_signature, wal_stat_signature
from .nofollow_fs import read_bytes_beneath

# measured: 实验室里一个人的设置文件都在 1 KB 上下，模型目录几 KB；1,000 个人各 8 个约 2 MB
_SETTLED_TOTAL_BYTES = 8 * 1024 * 1024
# measured: 已放稳小文件缓存的条目上限；一个人不到 12 个这样的小文件，1,000 个人约 12,000 个
_SETTLED_ENTRIES_COUNT = 16384
_SETTLED = ShardedByteBudgetCache("settled_files", max_entries=_SETTLED_ENTRIES_COUNT, max_bytes=_SETTLED_TOTAL_BYTES)
# measured: 单条文件签名的内存占用估算；一个文件的签名是五个整数的元组，sys.getsizeof 合计约 200 字节
_SIGNATURE_SIZE_BYTES = 200
# measured: 12-24 逐条账单里一句话单独问到的名字，最多的一个文件夹是 11 个；每句话一个的记录名会一直多出来，记满就从头记
_KNOWN_KINDS_COUNT = 64

_Answer = TypeVar("_Answer")


# 函数用途: 看这一眼的时候，它是不是已经放稳了；读得再慢，也按看的那一刻算。
def _was_settled(signature: tuple[int, ...], looked_at: int) -> bool:
    return cache_entry_trustworthy(max(signature[3:]) + time.time_ns() - looked_at)


# LLM: seen 是调用方刚看过的那一眼和看的时刻（时刻只能报早，不能报晚）；不给就现在看。checked 表示 read 会查整条路上没有
#   链接：它读到的和不查链接的人读到的分开记，后者记下的不能拿来冒充查过的。
# 函数用途: 文件的内容；和上次读的是同一份就直接给上次的字节，否则交给 read 读。文件不在时照常抛 FileNotFoundError。
def settled_bytes(path: str | os.PathLike[str], read: Callable[[str], bytes], *,
                  seen: tuple[os.stat_result, int] | None = None, checked: bool = False) -> bytes:
    name, looked_at = os.fspath(path), time.time_ns()
    if seen is None:
        info = os.lstat(name)
    else:
        info, looked_at = seen
    if not stat.S_ISREG(info.st_mode):
        return read(name)
    signature, key = cache_stat_signature(info), f"\0{name}" if checked else name
    kept = _SETTLED.get(key)
    if kept is not None and kept[0] == signature:
        return kept[1]
    content = read(name)
    if _was_settled(signature, looked_at):
        _SETTLED.put(key, (signature, content), len(key) + len(content))
    return content


# LLM: 整条路径由 read_bytes_beneath 证明不经过链接；再问时元数据一点没变，就还是证明过的那个文件。每次都现看一眼，改之前读也可以用。
# 函数用途: root 底下自己的一个小文件，没变过就不打开；没有是 None，路上有链接照常拒绝。
def settled_private_bytes(root: str | os.PathLike[str], parts: tuple[str, ...], *, max_bytes: int | None = None,
                          seen: tuple[os.stat_result, int] | None = None) -> bytes | None:
    def read(name: str) -> bytes:
        content = read_bytes_beneath(os.fspath(root), parts, max_bytes=max_bytes)
        if content is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
        return content

    try:
        return settled_bytes(os.path.join(root, *parts), read, seen=seen, checked=True)
    except FileNotFoundError:  # absent: 还没有这个文件，读的人按“没有”处理
        return None


# LLM: seen 同 settled_bytes；它是链接时照旧自己跟过去看。limit 给"多了就换别的办法"的人用：最多列到多出一个，没列全的不记下来。
# 函数用途: 文件夹里的名字；文件夹没变过就直接给上次列出来的。文件夹不在是空的。
def settled_names(directory: str | os.PathLike[str], *, seen: tuple[os.stat_result, int] | None = None,
                  limit: int | None = None) -> tuple[str, ...]:
    name, looked_at = os.fspath(directory), time.time_ns()
    try:
        if seen is None or stat.S_ISLNK(seen[0].st_mode):
            info = os.stat(name)
        else:
            info, looked_at = seen
        if not stat.S_ISDIR(info.st_mode):
            return ()
        signature, key = cache_stat_signature(info), name + os.sep
        kept = _SETTLED.get(key)
        if kept is not None and kept[0] == signature:
            return kept[1]
        with closing(os.scandir(name)) as found:
            names = tuple(sorted(entry.name for entry in islice(found, None if limit is None else limit + 1)))
    except (FileNotFoundError, NotADirectoryError):  # absent: 从来没有往这个文件夹里放过东西，等于一个名字也没有
        return ()
    if (limit is None or len(names) <= limit) and _was_settled(signature, looked_at):
        _SETTLED.put(key, (signature, names), len(key) + sum(map(len, names)))
    return names


# 函数用途: 一个名字现在是什么：stat.S_IFMT 的类型位，没有是 None。
def kind_now(name: str) -> int | None:
    try:
        return stat.S_IFMT(os.lstat(name).st_mode)
    except (FileNotFoundError, NotADirectoryError):  # absent: “没有”本身就是这一眼的结论
        return None


# LLM: 名字的增、删、改名、替换都会动所在文件夹自己的时间：文件夹和上次一模一样、那时又已经放稳，底下这个名字就还是那样东西。
#   只管“有没有、是哪一种”；就地改内容、改权限都不动文件夹，要这些的人照旧自己看文件。
# 函数用途: 文件夹底下一个名字是什么，文件夹没变过就不再单独问它；seen 是刚看到的文件夹和不晚于看它的时刻。
def settled_kind(folder: str, leaf: str, seen: tuple[os.stat_result, int],
                 look: Callable[[str], int | None] = kind_now) -> int | None:
    signature, key = cache_stat_signature(seen[0]), f"{folder}\0kinds"
    kept = _SETTLED.get(key)
    known = kept[1] if kept is not None and kept[0] == signature else {}
    if leaf in known:
        return known[leaf]
    found = look(os.path.join(folder, leaf))
    if _was_settled(signature, seen[1]):
        known = {**(known if len(known) < _KNOWN_KINDS_COUNT else {}), leaf: found}
        _SETTLED.put(key, (signature, known), len(key) + _SIGNATURE_SIZE_BYTES + 2 * sum(map(len, known)))
    return found


# 函数用途: 一个文件此刻的代次；没有这个文件是 None。
# 函数用途: 现在看一眼文件夹，回答它自己和底下几个固定名字各是什么；文件夹没变过就不再一个一个问。
def kinds_now(folder: str | os.PathLike[str], leaves: Sequence[str]) -> tuple[int | None, tuple[int | None, ...]]:
    name, looked_at = os.fspath(folder), time.time_ns()
    try:
        info = os.lstat(name)
    except (FileNotFoundError, NotADirectoryError):  # absent: 文件夹都没有，底下的名字也就都没有
        return None, (None,) * len(leaves)
    if not stat.S_ISDIR(info.st_mode):
        return stat.S_IFMT(info.st_mode), tuple(kind_now(os.path.join(name, leaf)) for leaf in leaves)
    return stat.S_IFDIR, tuple(settled_kind(name, leaf, (info, looked_at)) for leaf in leaves)


def _signature_or_none(name: str) -> tuple[int, ...] | None:
    try:
        info = os.lstat(name)
    except FileNotFoundError:  # absent: 没有这个文件本身就是可比的样子，它一出现签名就对不上
        return None
    return wal_stat_signature(info) if name.endswith("-wal") else cache_stat_signature(info)


# LLM: 签名先于 look 取得，看的途中有人改，下一次就对不上。数据库要连它的 -wal 一起列：提交先只写在那里。
# 函数用途: 从这几个文件得出的结论；它们一个都没变过就直接给上次的，否则重新得出。question 是这个问题的名字，同名必须问的是同一件事。
#   first 是第一个文件在同一步里已经看到的样子：早看一眼只会更保守，不必再问系统一次。
def settled_answer(
    question: str, files: Sequence[str | os.PathLike[str]], look: Callable[[], _Answer], *, first: os.stat_result | None = None,
) -> _Answer:
    looked_at = time.time_ns()
    seen = () if first is None else (cache_stat_signature(first),)
    signatures = seen + tuple(_signature_or_none(os.fspath(path)) for path in files[len(seen):])
    key = question + "\0"
    kept = _SETTLED.get(key)
    if kept is not None and kept[0] == signatures:
        return kept[1]
    answer = look()
    if all(signature is None or _was_settled(signature, looked_at) for signature in signatures):
        _SETTLED.put(key, (signatures, answer), len(key) + _SIGNATURE_SIZE_BYTES * len(signatures))
    return answer


# LLM: 只拿来比“是不是还是同一个”。刚改过的、已经不记得的每次都给新的，比的人就会重算一遍，不会误当成没变。
# 函数用途: 这几个文件此刻这一代的记号：一个都没变过就还是上次那个对象。
def settled_generation(question: str, files: Sequence[str | os.PathLike[str]]) -> object:
    return settled_answer(question, files, object)


class SettledFile:
    """没变过就不再打开的小文件，可以直接交给 json_io.read_json_object_report。"""

    __slots__ = ("_read", "path")

    def __init__(self, path: str | os.PathLike[str], read: Callable[[str], bytes]) -> None:
        self.path, self._read = os.fspath(path), read

    def read_bytes(self) -> bytes:
        return settled_bytes(self.path, self._read)

    def __str__(self) -> str:
        return self.path
