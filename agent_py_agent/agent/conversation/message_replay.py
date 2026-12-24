# LLM: 仅重放原canonical行地址及hash，不存正文、不写索引或授予覆盖；范围切片共享同次冻结身份，联测选择器及Compact。
# 模块用途: 让历史来源按需读取独立消息对象，解除全量正文驻留，迟到追加留给下一次来源。
from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ..runtime_errors import DataCorruptionError
from .message_scan import _message_from_line, _validate_boundary, message_source_changed
from .models import MessageLogEntry

# measured: 2026-12-23，两次压缩之间的会话样本只有几百 KB；重放读缓冲上限取 256 KiB，每遍有 1～2 次底层读取就够。
_REPLAY_BUFFER_MAX_BYTES = 256 * 1024


# LLM: 投影一段历史要回头读好几遍。块从要读的那一行读到冻结尾界（有上限），块里的行不再碰文件；短读由调用方逐行核长度和 hash 发现。
# 类用途: 一次打开里按块读原文件，只有 seek 和 read 两个动作。
class _ReplayWindow:
    __slots__ = ("_at", "_block", "_descriptor", "_start", "_through")

    def __init__(self, descriptor: int, start: int, through: int) -> None:
        self._descriptor, self._through = descriptor, through
        self._load(start, 0)

    def _load(self, offset: int, length: int) -> None:
        size = max(length, min(self._through - offset, _REPLAY_BUFFER_MAX_BYTES))
        if hasattr(os, "pread"):  # absent: Windows does not provide POSIX pread.
            self._block = os.pread(self._descriptor, size, offset)
        else:  # Windows retains the same seek/read on this private descriptor.
            os.lseek(self._descriptor, offset, os.SEEK_SET)
            self._block = os.read(self._descriptor, size)
        self._at = self._start = offset

    def seek(self, offset: int) -> None:
        self._at = offset

    def read(self, length: int) -> bytes:
        if not self._start <= self._at <= self._start + len(self._block) - length:
            self._load(self._at, length)
        begin = self._at - self._start
        self._at += length
        return self._block[begin:begin + length]


# LLM: 地址只是本次读取投影；hash绑定完整原字节，不能用ID/长度相同替代内容一致性。
# 类用途: 保存一行的位置与完整性证据，不保存正文或包含native正文的metadata。
@dataclass(frozen=True)
class MessageRowAddress:
    offset: int
    length: int
    digest: bytes


# LLM: 每次迭代重开并验证原文件，退出关闭FD；短路组合读也显式关闭，切片仅复制轻量地址。
# 类用途: 提供len、索引、切片和多次读取一致的只读消息序列，文件变化时明确拒绝。
@dataclass(frozen=True, eq=False)
class MessageSnapshotRows(Sequence[MessageLogEntry]):
    path: Path
    thread_id: str
    through: int
    identity: tuple[int, int] | None
    addresses: tuple[MessageRowAddress, ...]
    interrupt_check: Callable[[], bool] | None = None
    # 选择时热文件在整段会话中的起点（虚拟坐标）；热inode被合法冷转替换后据此在当前布局中定位原行。
    hot_base: int = 0
    # 只在 opened 范围内有值：那次已经核对过身份和尾界的文件。
    handle: _ReplayWindow | None = None

    # LLM: 不读文件或正文，条数只来自已验证选择结果。
    # 函数用途: 返回冻结范围的消息数量。
    def __len__(self):
        return len(self.addresses)

    # LLM: 切片保持原冻结绑定；单行读取也完整校验且关闭生成器，不允许绕过hash。
    # 函数用途: 按地址选择子范围或读取一个独立消息对象。
    def __getitem__(self, key):
        if isinstance(key, slice):
            return replace(self, addresses=self.addresses[key])
        selected = replace(self, addresses=(self.addresses[key],))
        iterator = iter(selected)
        try:
            return next(iterator)
        finally:
            iterator.close()

    # LLM: 正文每次重新解析，原inode与固定尾界必验；append合法，改写/截短不能成为新冻结来源。
    #   热inode已换时只接受合法冷转（布局hot_base前进）：经当前完整会话按虚拟坐标逐行核原hash后沿用原快照；
    #   其它换文件、截短或改写仍按原代次来源损坏拒绝，并带结构化不变量字段。
    # 函数用途: 用一个短生命周期FD顺序重放选中行，取消或读取失败时关闭文件。
    def __iter__(self):
        from .compact_guard import raise_if_compact_interrupted

        raise_if_compact_interrupted(self.interrupt_check)
        if not self.addresses:
            return
        with self.opened() as rows:
            if rows.handle is None:
                yield from replay_through_current_layout(self, self.hot_base, self.hot_base)
                return
            for address in self.addresses:
                raise_if_compact_interrupted(self.interrupt_check)
                rows.handle.seek(address.offset)
                raw = rows.handle.read(address.length)
                if len(raw) != address.length or hashlib.sha256(raw).digest() != address.digest:
                    raise replay_source_changed(self.thread_id)
                row = _message_from_line(raw, self.thread_id)
                del raw
                raise_if_compact_interrupted(self.interrupt_check)
                yield row
                del row
            raise_if_compact_interrupted(self.interrupt_check)

    # LLM: 投影一段历史要走好几遍，还要按轮回头取信封行；逐遍、逐行重开时，会话越长打开次数越多。这里打开并核对一次，
    #   范围内各遍共用这一次打开和读进来的块，逐行哈希照旧；出范围就关。热文件已换过时 handle 为 None，由每遍按当前布局重放。
    # 函数用途: 给出一份绑定在同一次打开上的同一段历史。
    @contextmanager
    def opened(self):
        if self.handle is not None or not self.addresses:
            yield self
            return
        descriptor = os.open(self.path, os.O_RDONLY | getattr(os, "O_BINARY", 0))  # absent: 只有 Windows 有这个标志
        try:
            info = os.fstat(descriptor)
            if self.identity != (info.st_dev, info.st_ino):
                yield self
                return
            window = _ReplayWindow(descriptor, min(address.offset for address in self.addresses), self.through)
            _validate_boundary(window, self.through, info.st_size)
            yield replace(self, handle=window)
        finally:
            os.close(descriptor)

    # LLM: 值比较仅为原序列调用者兼容；不缓存比较读出的正文，线程/覆盖权不由相等运算决定。
    # 函数用途: 保持与既有tuple/list结果的逐值比较行为。
    def __eq__(self, other):
        if not isinstance(other, Sequence) or len(self) != len(other):
            return False
        with closing(iter(self)) as rows:
            other_rows = iter(other)
            try:
                return all(a == b for a, b in zip(rows, other_rows))
            finally:
                close = getattr(other_rows, 'close', None)
                if close is not None:
                    close()

    # LLM: predicate仅决定保留，地址、顺序和冻结身份不变；调用者不得从正文推断权限。
    # 函数用途: 在同次来源上选择前台或可摘要行，避免构造正文列表。
    def filtered(self, predicate):
        with closing(iter(self)) as rows:
            selected = tuple(address for address, row in zip(self.addresses, rows) if predicate(row))
        return replace(self, addresses=selected)

    # LLM: 提交前检查本次实际覆盖的完整字节，检查本身不推进head或游标。
    # 函数用途: 完整耗尽来源以发现摘要期间的改写，保留原失败语义。
    def validate(self):
        for _row in self:
            pass


# 冻结行来源稳定性的不变量名：重放时原行须在原代次来源中逐字节复现。
_STABLE_REPLAY_INVARIANT = "stable_source_during_replay"


# LLM: 冷转只把热前缀原字节搬入冷段并抬高hot_base（只增不减），整段会话虚拟坐标上的字节不变；
#   选择复核、快照重放与首次种子物化共用本判定：前进即合法冷转，未前进的换文件/截短/改写仍是来源变化。
# 函数用途: 判断当前会话布局是否已被合法冷转推进到冻结起点之后。
def transcript_layout_advanced(frozen_base: int, current_base: int) -> bool:
    return current_base > frozen_base


# 函数用途: 构造带结构化字段的重放期来源变化错误，消息文本保持原合同。
def replay_source_changed(thread_id: str) -> DataCorruptionError:
    return message_source_changed(thread_id, 'canonical message source changed during replay',
                                  invariant=_STABLE_REPLAY_INVARIANT)


# LLM: 读取器打开时自证清单与热FD同代一致，不取写锁（重放可能发生在持锁调用方内）；冷段与热尾按虚拟坐标
#   逐行核原hash、长度与冻结尾界，全部一致才沿用原快照，不重新选择、不改变行集或顺序；任一不符即来源变化。
# 函数用途: 原热文件被合法冷转替换后，经当前完整会话布局按虚拟坐标重放冻结行；address_base为地址所在坐标起点。
def replay_through_current_layout(rows: MessageSnapshotRows, frozen_base: int, address_base: int):
    from .compact_guard import raise_if_compact_interrupted
    from .message_scan import TranscriptReader

    with TranscriptReader(rows.path) as reader:
        if not transcript_layout_advanced(frozen_base, reader.base) or address_base + rows.through > reader.end:
            raise replay_source_changed(rows.thread_id)
        for address in rows.addresses:
            raise_if_compact_interrupted(rows.interrupt_check)
            reader.seek(address_base + address.offset)
            raw = reader.read(address.length)
            if len(raw) != address.length or hashlib.sha256(raw).digest() != address.digest:
                raise replay_source_changed(rows.thread_id)
            row = _message_from_line(raw, rows.thread_id)
            del raw
            raise_if_compact_interrupted(rows.interrupt_check)
            yield row
            del row
        raise_if_compact_interrupted(rows.interrupt_check)


# LLM: 磁盘来源只保留地址；已有内存序列沿原对象引用，不能把一遍迭代器当可重放来源。
# 函数用途: 统一筛选消息，保持顺序和完整正文。
def filtered_message_rows(rows, predicate):
    return rows.filtered(predicate) if isinstance(rows, MessageSnapshotRows) else tuple(row for row in rows if predicate(row))


# LLM: 同一冻结文件的多个子范围合并地址，不重新筛选或复制正文；内存输入继续保留原引用。
# parts 是显式有序元组，不用可变位置参数，符合架构守卫的服务接口约束。
# 函数用途: 合并近期尾部和媒体保护后缀，不改变原消息顺序。
def concatenate_message_rows(parts):
    nonempty = [part for part in parts if part]
    if not nonempty:
        return ()
    first = nonempty[0]
    if isinstance(first, MessageSnapshotRows) and all(
        isinstance(part, MessageSnapshotRows) and (part.path, part.thread_id, part.through, part.identity)
        == (first.path, first.thread_id, first.through, first.identity) for part in nonempty
    ):
        return replace(first, addresses=tuple(address for part in nonempty for address in part.addresses))
    return tuple(row for part in nonempty for row in part)


# LLM: 普通内存序列无需关闭，文件生成器在短路/异常时显式close；只管理读取资源，不拥有选择或覆盖语义。
# 函数用途: 为分区、原生投影及提交校验提供一个可安全提前退出的读取范围。
@contextmanager
def message_rows_iterator(rows):
    iterator = iter(rows)
    try:
        yield iterator
    finally:
        close = getattr(iterator, 'close', None)
        if close is not None:
            close()


# 函数用途: 有 opened() 的来源自己管理读取范围；普通内存序列不打开文件，直接交给调用方。
@contextmanager
def opened_message_rows(rows):
    opened = getattr(rows, 'opened', None)  # absent: in-memory rows have no file
    if opened is None:
        yield rows
        return
    with opened() as bound:
        yield bound
