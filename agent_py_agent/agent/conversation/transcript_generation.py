# LLM: 代次链只记录“本进程持消息写锁的追加者亲手做过的纯追加”，不落盘、不授予覆盖或读取权；跨进程写、回滚版本、截断、
#   替换及任何未登记修改都接不上链，读方随即回到原完整前缀重哈希。粗时间戳判定只调用 common.cache_freshness，不另立窗口。
#   Compact 段索引（SQLite）用同一张表登记本进程的写事务，读方据此认出别的进程写入和用旧备份就地恢复。
# 模块用途: 登记消息文件的追加代次转换 {dev,ino,size,mtime_ns,ctime_ns} 前→后，并为读方缓存签发/核对可信代次锚点。
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature

try:
    from ..common import cache_capacity
except ImportError:
    cache_capacity = None


# LLM: 链对象只在本模块锁内改head/seq；链断开时换新对象，旧锚点按对象身份失配，不能借序号接到别的链。
# 类用途: 一段连续的已登记代次：当前末代次、已登记转换次数，和本进程正在写、还没登记的写事务数。
#   whole_lines 只在本进程刚追加完整行之后为真；读方登记的代次只核过前缀，不说明文件尾是不是停在半行上。
class _GenerationRun:
    __slots__ = ('head', 'seq', 'whole_lines', 'writers')

    # 函数用途: 以一个已知可信代次开启新链。
    def __init__(self, head, *, whole_lines=False):
        self.head = head
        self.seq = 0
        self.whole_lines = whole_lines
        self.writers = 0


# LLM: 只表示“该代次的已验证前缀此后只经本进程登记的纯追加”；不含正文，不可跨进程持久化。
# 类用途: 读方缓存持有的可信代次锚点（所属链、链上序号、当时代次指纹）。
@dataclass(frozen=True, slots=True)
class GenerationAnchor:
    run: _GenerationRun
    seq: int
    signature: tuple[int, int, int, int, int]


_RUNS: OrderedDict = OrderedDict()
_RUNS_LOCK = threading.Lock()


# LLM: 文件数上限与消息位置缓存同源（_POSITION_CACHE_MAX_FILES 按常驻 owner 推导），每文件只占常数字节；超限按LRU丢链。
# 函数用途: 返回进程内最多保留代次链的文件数。
def _max_runs() -> int:
    from .message_selection import _POSITION_CACHE_MAX_FILES

    return (cache_capacity.resident_owners(_POSITION_CACHE_MAX_FILES)
            if cache_capacity is not None else _POSITION_CACHE_MAX_FILES)


# 函数用途: 返回与消息位置缓存同源的常驻转写本文件数上限，供按文件的派生缓存共用。
def resident_transcripts() -> int:
    return _max_runs()


# 函数用途: 读取路径当前代次指纹，文件缺失返回None。
def path_signature(path: Path):
    try:
        return cache_stat_signature(os.stat(path))
    except FileNotFoundError:  # absent: transcript file not created yet
        return None


def is_known_clean_head(signature) -> bool:
    """判断给定的文件 stat 指纹是否正是本进程刚写完完整 LF 行后的末代次。"""
    if signature is None:
        return False
    with _RUNS_LOCK:
        run = _RUNS.get(signature[:2])
        return run is not None and run.head == signature and run.whole_lines


def record_append_signatures(before, after) -> None:
    """由单次打开追加直接提交写前/写后 fstat 指纹，不再在文件外重复 stat 两次。"""
    if after is None:
        return
    key, limit = after[:2], _max_runs()
    with _RUNS_LOCK:
        run = _RUNS.get(key)
        if (run is not None and before is not None and run.head == before
                and before[:2] == key and after[2] >= before[2]):
            run.head = after
            run.seq += 1
            run.whole_lines = True
        else:
            _RUNS[key] = _GenerationRun(after, whole_lines=True)
        _RUNS.move_to_end(key)
        while len(_RUNS) > limit:
            _RUNS.popitem(last=False)


# LLM: 调用方必须已持该消息文件写锁；写入抛错不登记。前态等于上次登记代次且同dev/ino、未变短
#   才续链，否则以写后代次另起新链（读方旧锚点随之失效、回到完整验证）。
# 函数用途: 包住一次消息追加，成功后登记前→后代次转换。
@contextmanager
def published_append(path: Path):
    before = path_signature(path)
    yield
    after = path_signature(path)
    record_append_signatures(before, after)


# LLM: 调用方必须已持该库的写事务：此刻的代次不会再被别人改，不必等它稳定；不是末代次就说明别人改过，observe 会另起新链。
#   SQLite 提交时先改文件、最后放锁，登记只能在放锁之后，所以先记下有人在写，读方这段时间沿用原链。回滚后内容不变，照样接上。
# 函数用途: 包住本进程对一个 SQLite 库的一次写事务，结束时把新代次接到原链上。
@contextmanager
def own_transaction(path: Path):
    run = observe(cache_stat_signature(os.stat(path)), True).run
    with _RUNS_LOCK:
        run.writers += 1
    try:
        yield
    finally:
        after = path_signature(path)
        with _RUNS_LOCK:
            run.head, run.seq, run.writers = after, run.seq + 1, run.writers - 1


# LLM: 链对象没换，就是这个库自那时起只被本进程的写事务改过（含正在提交的一次）。别的进程写入、用旧备份就地恢复都接不上：
#   稳定后另起新链，2 秒内刚改过、还不能证明不再变的返回 None。只 stat 一次，不打开库。
# 函数用途: 返回一个 SQLite 库当前所在的本进程写入链，读方用它判断已核验的结果是否仍然有效。
def own_lineage(path: Path):
    signature = path_signature(path)
    anchor = None if signature is None else observe(signature, ctime_settled(signature))
    return None if anchor is None else anchor.run


# LLM: racily-clean：读方完整校验时冻结的代次只有两种可信来源——①正是本进程写者登记的末代次，或本进程的写事务还没登记完；
#   ②其ctime在fstat时刻已离开 cache_freshness 粗时间窗（之后任何改写必然换ctime）。其余（窗口内的未知改动）返回None，
#   下次照旧完整重哈希。
# 函数用途: 为一次完整校验过的文件代次签发可信锚点，必要时以它开启新链。
def observe(signature, ctime_settled: bool):
    key, limit = signature[:2], _max_runs()
    with _RUNS_LOCK:
        run = _RUNS.get(key)
        if run is not None and (run.head == signature or run.writers):
            _RUNS.move_to_end(key)
            return GenerationAnchor(run, run.seq, signature)
        if not ctime_settled:
            return None
        run = _GenerationRun(signature)
        _RUNS[key] = run
        _RUNS.move_to_end(key)
        while len(_RUNS) > limit:
            _RUNS.popitem(last=False)
        return GenerationAnchor(run, 0, signature)


# 函数用途: 在fstat刚取得代次时判定其ctime是否已离开粗时间窗（racily-clean判定的唯一入口）。
def ctime_settled(signature) -> bool:
    return cache_entry_trustworthy(signature[4])


# LLM: 代次未变或经同一条链上的已登记纯追加到达当前代次才返回新锚点；链被替换/淘汰、dev/ino变化、任何未登记改动均返回None。
# 函数用途: 判断锚点所证前缀在当前代次是否仍未改变（只看元数据，不读正文）。
def follow(anchor, signature):
    if anchor is None or signature is None:
        return None
    if signature == anchor.signature:
        return anchor
    with _RUNS_LOCK:
        run = _RUNS.get(signature[:2])
        if run is anchor.run and run.head == signature and run.seq >= anchor.seq:
            return GenerationAnchor(run, run.seq, signature)
    return None
