# LLM: 进程内偏移表每个进程都要整读重建、超过 512 MiB 直接拒绝，封存段与超出结果缓存的小源每次都整解码。
#   本模块把一个索引源（owner 主索引或封存段）的偏移表按源身份持久化成版本化派生文件（旧版本不认识、可随时删除重建）：
#   一份小清单（源 dev/ino、已覆盖的行尾水位、证明基准代次、封存段的清单 sha256）加若干不可变 run 文件；
#   每个 run 覆盖一段源字节，按引用摘要排序并分桶（桶平均不超过一次查找允许核对的候选数），桶带摘要，行带原字节 SHA-256。
#   查找每个 run 只读两个桶表项与一个桶，再按偏移读命中行并逐行核验摘要、字面引用；尾部只直接扫不超过直扫上限的字节。
#   追加只为新字节在后台建 run；覆盖前缀只在代次未变或宿主写者的追加见证链证明纯追加时复用，
#   截断/替换/同长度改写/无见证的变化一律整份重建，没有开关切换的慢路径。
# 模块用途: 工具索引偏移页的持久化、校验、有界查找与后台构建。
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import struct
import sys
import threading
import time
from array import array
from bisect import bisect_left
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from ...common.tool_output_paths import (
    TOOL_OUTPUT_INDEX_DEADLINE,
    TOOL_OUTPUT_SEALED_MANIFEST_NAME,
    TOOL_OUTPUT_SEALED_SEGMENT_RE,
    _manifest_shape_valid,
    _resume_sealed_manifest,
    check_tool_output_index_deadline,
    sealed_tool_output_manifest_digests,
)
from .offset_index import (
    _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES,
    ARTIFACT_OFFSET_APPEND_WITNESS_FILE,
    ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT,
    ARTIFACT_OFFSET_BUILD_QUEUE,
    ARTIFACT_OFFSET_BUILD_WORKERS,
    ARTIFACT_OFFSET_MAX_CANDIDATES,
    ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES,
    ARTIFACT_OFFSET_MAX_ENTRIES,
    ARTIFACT_OFFSET_MAX_LINE_BYTES,
    ARTIFACT_OFFSET_MAX_LOOKUP_BYTES,
    ARTIFACT_OFFSET_SCAN_CHUNK_BYTES,
    _LookupBudgetExceeded,
    _raw_index_rows,
    _ref_hash,
    _Unindexable,
    append_links,
    index_generation,
)

# 清单及二进制布局沿用 1208。run 名在原有前后缀内区分投影，旧读者照清单原名打开。
_PAGES_SUFFIX = ".offsets-v1"
_RUN_MAGIC = b"AOFPRUN1"
# run 头：magic、桶位数、保留、源起止、行数、引用数；其后 16 字节头摘要。
_HEADER = struct.Struct("<8sIIQQQQ")
# 桶表项：桶内首个引用序号与该桶引用字节的 8 字节摘要；表长为桶数加一个哨兵。
_BUCKET = struct.Struct("<Q8s")
_LOGGER = logging.getLogger(__name__)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# 写者侧缓存：主索引偏移页清单路径 -> (清单 lstat 身份, 证明基准代次)；只决定何时前移，前移本身在锁内重读核对。
_WRITER_PROOFS: dict[str, tuple] = {}


class _PageCorrupt(Exception):
    pass


# 函数用途: 返回一个源叶名的偏移页清单名。
def pages_doc_name(leaf: str) -> str:
    return f".{leaf}{_PAGES_SUFFIX}"


# 函数用途: 以小端序把 64 位数组转成字节（大端宿主先换序）。
def _le_bytes(values: array) -> bytes:
    if sys.byteorder != "little":
        values = array(values.typecode, values)
        values.byteswap()
    return values.tobytes()


# 函数用途: 把小端字节还原为指定类型的数组。
def _le_array(typecode: str, raw: bytes) -> array:
    values = array(typecode)
    values.frombytes(raw)
    if sys.byteorder != "little":
        values.byteswap()
    return values


# LLM: pread 可短读；短于请求即视为源/页已变化，由调用方按失效处理。
# 函数用途: 从 FD 的指定偏移完整读取若干字节。
def _pread_exact(descriptor: int, size: int, offset: int) -> bytes:
    data = os.pread(descriptor, size, offset) if size else b""
    while len(data) < size:
        more = os.pread(descriptor, size - len(data), offset + len(data))
        if not more:
            raise _PageCorrupt("short read")
        data += more
    return data


# 函数用途: 把整段字节写完，零进展视为错误。
def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write without progress")
        view = view[written:]


# LLM: 派生文件只在目录 FD 下以 O_EXCL 临时叶写完再原子替换，不跟随链接；失败删除临时叶。可重建，不做 fsync。
# 函数用途: 原子发布目录 FD 下的一个派生文件。
def _publish(directory: int, name: str, chunks) -> int:
    tmp = f"{name}.tmp-{os.getpid()}-{threading.get_ident()}"
    descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=directory)
    written = 0
    try:
        try:
            for chunk in chunks:
                _write_all(descriptor, chunk)
                written += len(chunk)
        finally:
            os.close(descriptor)
        os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=directory)
        except OSError:
            pass
        raise
    return written


# 函数用途: 删除目录 FD 下的普通派生叶，缺失或非普通文件时忽略。
def _unlink(directory: int, name: str) -> None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            os.unlink(name, dir_fd=directory)
    except OSError:
        pass


# 函数用途: 以 nofollow 方式打开目录 FD 下的普通单链接派生文件，返回 FD 与 fstat。
def _open_regular(directory: int, name: str) -> tuple[int, os.stat_result]:
    descriptor = os.open(name, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(descriptor)
        raise _PageCorrupt("untrusted offset page leaf")
    return descriptor, info


# LLM: 清单只由持锁构建者原子替换；形状任何一处不符都整份不采信。
# 函数用途: 读取并校验一个源的偏移页清单，缺失返回 None，损坏抛 _PageCorrupt。
def _read_doc(directory: int, leaf: str) -> tuple[dict, tuple] | None:
    try:
        descriptor, info = _open_regular(directory, pages_doc_name(leaf))
    except FileNotFoundError:
        return None
    try:
        raw = os.read(descriptor, min(info.st_size, ARTIFACT_OFFSET_MAX_LINE_BYTES) + 1)
    finally:
        os.close(descriptor)
    try:
        doc = json.loads(raw) if len(raw) <= ARTIFACT_OFFSET_MAX_LINE_BYTES else None
    except (ValueError, RecursionError):
        doc = None
    if not _doc_shape_valid(doc, leaf):
        raise _PageCorrupt("offset page manifest is invalid")
    return doc, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


# 函数用途: 判断值是否为非负整数。
def _uint(value: object) -> bool:
    return type(value) is int and value >= 0


# 函数用途: 纯形状校验偏移页清单与 run 条目的连续覆盖。
def _doc_shape_valid(doc: object, leaf: str) -> bool:
    if not isinstance(doc, dict) or doc.get("version") != 2 or doc.get("leaf") != leaf:
        return False
    source, runs, covered = doc.get("source"), doc.get("runs"), doc.get("covered")
    if not (isinstance(source, list) and len(source) == 2 and all(map(_uint, source))
            and _uint(covered) and isinstance(runs, list) and _uint(doc.get("next_seq"))
            and isinstance(doc.get("sealed"), str) and isinstance(doc.get("retire"), list)
            and isinstance(doc.get("generation"), list) and len(doc["generation"]) in (0, 5)
            and all(map(_uint, doc["generation"]))):
        return False
    cursor = 0
    prefix = pages_doc_name(leaf) + "."
    for run in runs:
        if not (isinstance(run, dict) and isinstance(run.get("name"), str) and run["name"].startswith(prefix)
                and run["name"].endswith(".run") and "/" not in run["name"]
                and all(_uint(run.get(key)) for key in ("start", "end", "rows", "refs", "bits"))
                and run["start"] == cursor < run["end"] and run["bits"] <= 32
                and isinstance(run.get("digest"), str) and len(run["digest"]) == 32):
            return False
        cursor = run["end"]
    return cursor == covered and all(isinstance(name, str) and name.startswith(prefix) for name in doc["retire"])


# LLM: 覆盖前缀只在能证明仍是建页时字节的情况下复用：同一 dev/ino、长度不小于水位，且源代次（含 ctime）与清单的证明基准
#   完全相同；或长度增长、宿主写者在追加锁内发表的见证链把证明基准逐段连到当前代次（纯追加）。同长度/缩短的代次变化、
#   无见证或见证断链的增长都不是可证明的追加，一律不采信（由正常构建整份重建），绝不据此给出“未登记”。
#   封存段不读正文，只认完全相同的代次与 owner 清单 sha256。
# 函数用途: 判断已读清单是否仍描述当前源前缀。
def _doc_matches_source(doc: dict, info: os.stat_result, sealed: str, open_witness, *, deadline=None,
                        wait_for_publish=True) -> bool:
    if doc["source"] != [info.st_dev, info.st_ino] or info.st_size < doc["covered"] or doc["sealed"] != sealed:
        return False
    current, base = index_generation(info), tuple(doc["generation"])
    if base == current:
        return True
    if sealed or len(base) != 5 or current[2] <= base[2]:
        return False
    # append_links 与进程内投影同一信任模型：只认写者在追加锁内发表的连续见证，并在有限的发表窗口内等待在途见证。
    return append_links(open_witness, base, current, deadline=deadline, wait_for_publish=wait_for_publish) is not None


# 函数用途: 返回经源目录 FD 以 nofollow 打开宿主追加见证（仅普通单链接文件）的回调。
def _witness_opener(directory: int):
    def open_witness():
        descriptor, _info = _open_regular(directory, ARTIFACT_OFFSET_APPEND_WITNESS_FILE)
        try:
            return os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
    return open_witness


# 函数用途: 为当前源身份生成空偏移页清单。
def _fresh_doc(leaf: str, info: os.stat_result, sealed: str, next_seq: int) -> dict:
    return {"version": 2, "leaf": leaf, "source": [info.st_dev, info.st_ino], "covered": 0, "sealed": sealed,
            "runs": [], "next_seq": next_seq, "retire": [], "generation": []}


# 函数用途: 计算 run 文件各段的起始偏移与总长。
def _run_layout(bits: int, rows: int, refs: int) -> tuple[int, int, int, int, int, int]:
    table = _HEADER.size + 16
    refs_at = table + ((1 << bits) + 1) * _BUCKET.size
    offsets_at = refs_at + refs * 8
    lengths_at = offsets_at + rows * 8
    digests_at = lengths_at + rows * 4
    return table, refs_at, offsets_at, lengths_at, digests_at, digests_at + rows * 32


@dataclass
class _RunBuild:
    start: int
    end: int
    offsets: array
    lengths: array
    digests: bytearray
    partitions: list
    lf_only: bool


# 函数用途: 旧构建者只索引顶层字段，不能把旧页或回滚期间合并的页当成嵌套范围的完整答案。
def _legacy_projection(doc: dict) -> bool:
    prefix = pages_doc_name(doc["leaf"])
    return any(not run["name"].startswith((prefix + ".scope.", prefix + ".universal.")) for run in doc["runs"])


# LLM: 只收完整行：末行无换行（写到一半）或以 CR 结束且后面还没有字节（可能是 CRLF 的前半）都留给下次；
#   单行超过 ARTIFACT_OFFSET_MAX_LINE_BYTES、非 UTF-8 沿原投影合同拒绝整源；数组超过原构建数组额度就在行界结束本 run。
# 函数用途: 扫描源 [start, limit) 的完整行，返回 run 构建结果（end 为最后收入行的行尾）。
def _scan_run(descriptor: int, start: int, limit: int, size: int, decode, references, digest) -> _RunBuild:
    build = _RunBuild(start, start, array("Q"), array("I"), bytearray(), [array("Q") for _ in range(256)], True)
    reader = _PositionalReader(descriptor, start, digest)
    next_measurement = start + ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
    for offset, raw in _raw_index_rows(reader, limit - start):
        position = start + offset
        finish = position + len(raw)
        if not raw.endswith((b"\n", b"\r")) or (raw.endswith(b"\r") and finish == limit):
            break
        if raw.endswith(b"\r"):
            build.lf_only = False
        body = raw.removesuffix(b"\n").removesuffix(b"\r")
        row = decode(body.decode("utf-8"))
        refs = references(row) if isinstance(row, dict) else ()
        if refs:
            number = len(build.offsets)
            build.offsets.append(position)
            build.lengths.append(len(raw))
            build.digests.extend(hashlib.sha256(raw).digest())
            for ref in refs:
                value = _ref_hash(ref)
                build.partitions[value >> 24].append((value << 32) | number)
        build.end = finish
        if finish >= next_measurement:
            next_measurement = finish + ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
            if _build_bytes(build) > _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES or (
                    isinstance(digest, _AppendProof) and digest.expired()):
                break
    return build


# 函数用途: 估算 run 构建数组当前占用字节。
def _build_bytes(build: _RunBuild) -> int:
    return (build.offsets.itemsize * len(build.offsets) + build.lengths.itemsize * len(build.lengths)
            + len(build.digests) + sum(len(part) for part in build.partitions) * 8)


# LLM: 扫描器只顺序 read；同时把实际读到的字节喂给可选摘要（封存段整段 sha256 与清单核对）。
# 类用途: 用 pread 从固定 FD 顺序读取，不移动调用方句柄位置。
class _PositionalReader:
    # 函数用途: 记录起点与可选摘要器。
    def __init__(self, descriptor: int, start: int, digest) -> None:
        self.descriptor, self.position, self.digest = descriptor, start, digest

    # 函数用途: 读取下一块源字节。
    def read(self, size: int) -> bytes:
        data = os.pread(self.descriptor, size, self.position)
        self.position += len(data)
        if self.digest is not None:
            self.digest.update(data)
        return data


# LLM: 主索引建页时作为 _PositionalReader 的“摘要器”传入：每读一块就看一次源代次，变了就沿宿主追加见证把证明基准前移
#   （与进程内投影的冷扫同理，避免增长期间滚动见证窗口覆盖起始代次）；断链即标记失效，不再前移。
# 类用途: 扫描期间维护追加证明基准。
class _AppendProof:
    # 函数用途: 绑定源 FD、见证打开回调、起始证明基准与本单元截止时刻（单调时钟，None 为不限时）。
    def __init__(self, descriptor: int, open_witness, proof: list, deadline: float | None) -> None:
        self.descriptor, self.open_witness, self.proof, self.broken = descriptor, open_witness, proof, False
        self.deadline = deadline

    # 函数用途: 判断本单元的时间额度是否已用完（扫描在行边界处停下）。
    def expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    # 函数用途: 读完一块后按当前代次前移证明基准（只认见证链），断链时标记失效。
    def update(self, _data: bytes) -> None:
        if self.broken:
            return
        moved = index_generation(os.fstat(self.descriptor))
        if list(moved) == self.proof:
            return
        if append_links(self.open_witness, tuple(self.proof), moved) is None:
            # fstat 可能落在一次追加的中间，写者从未为这个长度发表见证。复核新观测值。
            latest = index_generation(os.fstat(self.descriptor))
            if latest == moved or append_links(self.open_witness, tuple(self.proof), latest) is None:
                self.broken = True
                return
            moved = latest
        self.proof = list(moved)


# LLM: 分区按摘要高 8 位，各自排序后顺序拼接即全局有序；桶位数让平均桶不超过一页候选，桶摘要防止静默丢引用。
# 函数用途: 把 run 构建结果编码成 run 文件字节块与清单条目。
def _encode_run(build: _RunBuild, name: str) -> tuple[dict, list[bytes]]:
    refs = array("Q")
    for part in build.partitions:
        refs.extend(sorted(part))
    count, rows = len(refs), len(build.offsets)
    bits = 0
    while (count >> bits) > ARTIFACT_OFFSET_MAX_CANDIDATES and bits < 32:
        bits += 1
    shift = 64 - bits
    raw_refs = _le_bytes(refs)
    table = bytearray()
    starts = [bisect_left(refs, bucket << shift) if bits else 0 for bucket in range(1 << bits)] + [count]
    for bucket in range(1 << bits):
        chunk = raw_refs[starts[bucket] * 8:starts[bucket + 1] * 8]
        table += _BUCKET.pack(starts[bucket], hashlib.blake2b(chunk, digest_size=8).digest())
    table += _BUCKET.pack(count, hashlib.blake2b(b"", digest_size=8).digest())
    header = _HEADER.pack(_RUN_MAGIC, bits, 0, build.start, build.end, rows, count)
    digest = hashlib.blake2b(header + table, digest_size=16)
    meta = {"name": name, "start": build.start, "end": build.end, "rows": rows, "refs": count, "bits": bits,
            "digest": digest.hexdigest()}
    lengths = array("I", build.lengths)
    if sys.byteorder != "little":
        lengths.byteswap()
    return meta, [header, digest.digest(), bytes(table), raw_refs, _le_bytes(build.offsets), lengths.tobytes(),
                  bytes(build.digests)]


@dataclass(frozen=True)
class _Validated:
    doc: dict
    doc_identity: tuple
    source: tuple
    sealed: str


@dataclass
class _SourceBuild:
    changed: threading.Condition
    source: tuple[int, int] | None = None
    start: int | None = None
    covered: int = 0
    finished: bool = False


# LLM: 持久页是同 dev/ino 源前缀的可重建投影；缓存只复用已证明覆盖当前代次的清单，不缓存授权或行内容，命中行仍逐次核验。
# 类用途: 管理工具索引偏移页的有界查找和后台构建。
class ArtifactOffsetPages:
    # 函数用途: 绑定引用字段、解码器和后台构建池。
    def __init__(self, fields: tuple[str, ...], decode: Callable[[str], Any], *,
                 scope_fields: tuple[str, ...] = ()) -> None:
        self.fields, self.scope_fields, self.decode = fields, scope_fields, decode
        self._lock = threading.Lock()
        self._validated: dict[tuple, _Validated] = {}
        self._headers: dict[tuple, tuple] = {}
        self._manifests: dict[tuple, tuple] = {}
        self._building: dict[tuple, _SourceBuild] = {}
        self._rejected: dict[tuple, tuple[tuple, str]] = {}
        # 通道预建进度：owner 工具输出根 -> (封存清单代次, 已完成的主索引代次, 封存段游标, 该清单代次的封存段名单)。
        self._lane: dict[str, tuple] = {}
        # 本进程失败关闭丢页的次数：通道一片执行期间它变了，这片就不写回进度、不报告完成（被丢的叶可能已在游标之前）。
        self._discards = 0
        self._pool = ThreadPoolExecutor(max_workers=ARTIFACT_OFFSET_BUILD_WORKERS,
                                        thread_name_prefix="artifact-offset-pages")

    # 函数用途: 登记顶层字面与范围，并为控制面补上顶层缺值时使用的嵌套范围。
    def references(self, row: dict) -> set[str]:
        scope = row.get("scope")
        if not isinstance(scope, dict):
            scope = {}
        return ({str(row.get(name) or "") for name in self.fields}
                | {str(row.get(name) or scope.get(name) or "").strip() for name in self.scope_fields}) - {""}

    # 函数用途: 整批共享一次清单、源代次和尾部核对，无法证全时让调用方整份流读。
    def lookup_runs(self, source, handle, run_ids: frozenset[str], *, source_stat: os.stat_result):
        if "run_id" not in self.scope_fields or not run_ids or "" in run_ids:
            return None
        result = self._lookup(source, handle, run_ids, source_stat, 0, None, self._schedule)
        return result[0] if result is not None else None

    # LLM: 大源入口：页缺失、覆盖不足或损坏时安排后台构建并返回 None（调用方据 unavailable_reason 报告 initializing）。
    # 函数用途: 用持久页回答一个字面引用；完整时返回 (行, {引用: 行})。
    def lookup(self, source, handle, literal_ref: str, *, source_stat: os.stat_result, offset: int = 0,
               incomplete: list[bool] | None = None, discarded: list[bool] | None = None, allow_build: bool = True):
        return self._lookup(source, handle, literal_ref, source_stat, offset, incomplete,
                            self._schedule if allow_build else None, discarded)

    # LLM: 小源入口：只用已有页，从不为缺页安排构建；缺页由调用方整读后按需 schedule。
    # 函数用途: 已有完整页时用页回答字面引用，否则返回 None。
    def lookup_existing(self, source, handle, literal_ref: str, *, source_stat: os.stat_result):
        return self._lookup(source, handle, literal_ref, source_stat, 0, None, None)

    # LLM: 只预测查找顺序（与进程内表的 might_contain 同义）：仅用本进程已核验且代次未变的清单回答，
    #   覆盖外有尾部时一律“可能含有”；调用方仍须用认证 FD 正式查找并核验每一行。
    # 函数用途: 预测持久页是否可能含有某个字面引用，未知时返回 None。
    def might_contain(self, source, literal_ref: str) -> bool | None:
        with self._lock:
            cached = self._validated.get(_key(source))
        if cached is None:
            return None
        try:
            if index_generation(os.lstat(source.path)) != cached.source:
                return None
            if cached.source[2] > cached.doc["covered"]:
                return True
            directory = source.open_parent()
        except OSError:
            return None
        try:
            needle = _ref_hash(literal_ref)
            for run in cached.doc["runs"]:
                check_tool_output_index_deadline()
                if self._run_candidates(directory, run, needle, 0):
                    return True
            return False
        except (_PageCorrupt, _LookupBudgetExceeded, OSError, ValueError, struct.error):
            return None
        finally:
            os.close(directory)

    # 函数用途: 为一个源安排后台偏移页构建（同键排队中或队列满时忽略）。
    def schedule(self, source, source_stat: os.stat_result) -> None:
        self._schedule(source, index_generation(source_stat))

    def wait_for_build(self, source, source_stat: os.stat_result, deadline: float) -> bool:
        """并发调用方共享同一源的构建通知，醒来后各自复核所见代次。"""
        version = index_generation(source_stat)
        with self._lock:
            work = self._building.get(_key(source))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if work is None:
                return True
            return work.changed.wait_for(
                lambda: work.finished or (work.source == version[:2]
                                          and version[2] - work.covered <= ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES),
                timeout=remaining,
            )

    # 函数用途: 报告页不可用时的公开状态（unindexable / initializing / saturated）。
    def unavailable_reason(self, source, source_stat: os.stat_result) -> tuple[str, str]:
        key, version = _key(source), index_generation(source_stat)
        with self._lock:
            rejected, reason = self._rejected.get(key, (None, ""))
            if rejected == version:
                return "unindexable", reason
            if key in self._building:
                return "initializing", "background offset pages in progress"
            if len(self._building) >= ARTIFACT_OFFSET_BUILD_QUEUE:
                return "saturated", "background projection queue reached its limit"
        return "initializing", "persisted offset pages do not cover the current index generation"

    # 函数用途: 等待后台池中已提交的构建全部结束（测试与探针用）。
    def drain(self) -> None:
        while True:
            with self._lock:
                if not self._building:
                    return
            threading.Event().wait(0.01)

    # LLM: 先把源叶绑定到同一目录 FD（dev/ino 与已认证句柄一致），再读清单；覆盖外尾部至多直扫 ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES，
    #   超出时只安排后台构建；结束时源须仍是同一身份且未截短。
    # 函数用途: 偏移页查找主流程。
    def _lookup(self, source, handle, ref, source_stat, floor, incomplete, on_missing, discarded=None):
        check_tool_output_index_deadline()
        version = index_generation(source_stat)
        if on_missing is None:
            # 小源没有页是常态：一次 lstat 判定缺页，不为它打开目录链。
            try:
                os.lstat(source.path.parent / pages_doc_name(source.relative_parts[-1]))
            except OSError:
                return None
        try:
            directory = source.open_parent()
        except OSError:
            return None
        try:
            leaf = source.relative_parts[-1]
            info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != version[:2]:
                return None
            descriptor = handle.fileno()
            sealed = self._sealed_digest(directory, leaf)
            if sealed is None:
                return None
            state = self._state(source, directory, leaf, descriptor, source_stat, sealed)
            if isinstance(ref, frozenset) and state is not None:
                if _legacy_projection(state.doc):
                    self._schedule(source, version)
                    return None
                # 单独 CR 在通用读取器里是换行，策展只按物理 LF 切分。
                if any(".universal." in run["name"] for run in state.doc["runs"]):
                    return None
            if state is None and (on_missing is None or sealed or isinstance(ref, frozenset)):
                if on_missing is not None:
                    on_missing(source, version)
                return None
            covered = state.doc["covered"] if state is not None else 0
            if version[2] - covered > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES:
                if on_missing is None:
                    return None
                on_missing(source, version)
                return None
            rows = self._query(directory, state.doc if state is not None else None, descriptor, ref, floor,
                               version[2])
            if sealed and self._sealed_digest(directory, leaf) != sealed:
                return None
            current = index_generation(os.fstat(descriptor))
            if current != version:
                opener = getattr(source, "open_append_witness", None) or _witness_opener(directory)
                if sealed or append_links(opener, version, current, deadline=TOOL_OUTPUT_INDEX_DEADLINE.get()) is None:
                    return None
            if state is not None and (state.doc["generation"] != list(version) or state.doc["covered"] < version[2]):
                # 见证链证明的追加（或写者已把基准前移到当前代次而覆盖还落后）：后台把页扩到当前长度，证明基准前移。
                self._schedule(source, version)
            return tuple(rows), ({ref: rows} if rows and isinstance(ref, str) else {})
        except _LookupBudgetExceeded:
            if incomplete is not None:
                incomplete.append(True)
            return None
        except (_PageCorrupt, _Unindexable, ValueError, struct.error) as exc:
            # 失败关闭：坏页/行摘要不符都不当缺失，丢弃这份页（持锁时）并让后台重建。
            _LOGGER.debug("artifact offset pages refused: %s", exc)
            self._discard(source, directory, leaf)
            if on_missing is not None:
                on_missing(source, version)
            if discarded is not None:
                discarded.append(True)
            return None
        except OSError as exc:
            _LOGGER.debug("artifact offset pages unreadable: %s", type(exc).__name__)
            return None
        finally:
            os.close(directory)

    # LLM: 封存段名只认固定正则；其 sha256 由 owner 清单（含进行中一轮已封的段）给出，按清单文件身份缓存解析结果；
    #   清单不可读或未登记的封存叶一律拒读。
    # 函数用途: 返回源叶应绑定的封存 sha256（普通源为空串，封存叶未获授权为 None）。
    def _sealed_digest(self, directory: int, leaf: str, *, bounded: bool = True) -> str | None:
        load = _resume_sealed_manifest if bounded else json.load
        return self._sealed_digest_with_loader(directory, leaf, load)

    def _sealed_digest_with_loader(self, directory: int, leaf: str, load) -> str | None:
        if TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(leaf) is None:
            return ""
        try:
            info = os.stat(TOOL_OUTPUT_SEALED_MANIFEST_NAME, dir_fd=directory, follow_symlinks=False)
        except OSError:
            return None
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        with self._lock:
            cached = self._manifests.get(identity)
        if cached is None:
            manifest = _read_manifest_at(directory, load)
            if manifest is None:
                return None
            cached = sealed_tool_output_manifest_digests(manifest)
            current = os.stat(TOOL_OUTPUT_SEALED_MANIFEST_NAME, dir_fd=directory, follow_symlinks=False)
            if index_generation(current) != index_generation(info):
                return None
            with self._lock:
                if len(self._manifests) >= ARTIFACT_OFFSET_MAX_ENTRIES:
                    self._manifests.clear()
                self._manifests[identity] = cached
        return cached.get(leaf)

    # LLM: 同一清单身份与同一源代次只证明一次；源代次变化时读一次宿主追加见证（有上限的小文件）证明纯追加，不读源正文。
    # 函数用途: 返回当前源已核验的偏移页清单，缺失返回 None，损坏抛 _PageCorrupt。
    def _state(self, source, directory, leaf, descriptor, source_stat, sealed) -> _Validated | None:
        loaded = _read_doc(directory, leaf)
        if loaded is None:
            return None
        doc, doc_identity = loaded
        version = index_generation(source_stat)
        key = _key(source)
        with self._lock:
            cached = self._validated.get(key)
        if cached is not None and cached.doc_identity == doc_identity and cached.source == version and cached.sealed == sealed:
            return cached
        opener = getattr(source, "open_append_witness", None) or _witness_opener(directory)
        if not _doc_matches_source(doc, source_stat, sealed, opener, deadline=TOOL_OUTPUT_INDEX_DEADLINE.get()):
            return None
        state = _Validated(doc, doc_identity, version, sealed)
        with self._lock:
            if len(self._validated) >= ARTIFACT_OFFSET_MAX_ENTRIES * 4:
                self._validated.clear()
            self._validated[key] = state
        return state

    # 同一行可由多个字段命中；按物理位置去重，内容相同但偏移不同的行都保留。
    # 函数用途: 汇总各 run 的候选行并核验原字节、字面引用，再直扫覆盖外的有界尾部。
    def _query(self, directory, doc, descriptor, ref, floor, size) -> list[dict]:
        refs = ref if isinstance(ref, frozenset) else frozenset((ref,))
        needles = {_ref_hash(value) for value in refs}
        candidates: list[tuple[int, int, bytes]] = []
        for run in doc["runs"] if doc is not None else ():
            check_tool_output_index_deadline()
            if run["end"] > floor:
                for needle in needles:
                    candidates.extend(self._run_candidates(directory, run, needle, floor))
                    if len(candidates) > ARTIFACT_OFFSET_MAX_CANDIDATES:
                        raise _LookupBudgetExceeded
        if len(needles) > 1:
            candidates = sorted(set(candidates))
        if sum(length for _, length, _ in candidates) > ARTIFACT_OFFSET_MAX_LOOKUP_BYTES:
            raise _LookupBudgetExceeded
        rows = []
        for position, length, digest in candidates:
            check_tool_output_index_deadline()
            raw = _pread_exact(descriptor, length, position)
            if hashlib.sha256(raw).digest() != digest:
                raise _Unindexable("index row digest mismatch")
            row = self.decode(raw.decode("utf-8").removesuffix("\n").removesuffix("\r"))
            if isinstance(row, dict) and not refs.isdisjoint(self.references(row)):
                rows.append(row)
        covered = doc["covered"] if doc is not None else 0
        if size > covered:
            tail = _pread_exact(descriptor, size - covered, covered)
            for offset, raw in _raw_index_rows(_BytesReader(tail), len(tail)):
                check_tool_output_index_deadline()
                if isinstance(ref, frozenset) and raw.endswith(b"\r"):
                    raise _LookupBudgetExceeded
                if covered + offset < floor:
                    continue
                row = self.decode(raw.decode("utf-8").removesuffix("\n").removesuffix("\r"))
                if isinstance(row, dict) and not refs.isdisjoint(self.references(row)):
                    rows.append(row)
                    if len(rows) > ARTIFACT_OFFSET_MAX_CANDIDATES:
                        raise _LookupBudgetExceeded
        return rows

    # LLM: run 头按清单记录的摘要核一次（按 run 文件身份缓存），桶内容每次按桶摘要核；越界地址一律视为坏页。
    # 函数用途: 返回一个 run 中摘要命中的候选行 (偏移, 长度, sha256)。
    def _run_candidates(self, directory, run, needle, floor) -> list[tuple[int, int, bytes]]:
        try:
            descriptor, info = _open_regular(directory, run["name"])
        except FileNotFoundError as exc:
            # 仅重排构建会被清单的旧覆盖水位挡住，须和摘要损坏一样使该页失效。
            raise _PageCorrupt(f"偏移页文件缺失 {run['name']}") from exc
        try:
            identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, run["digest"])
            bits, rows, count = run["bits"], run["rows"], run["refs"]
            table, refs_at, offsets_at, lengths_at, digests_at, total = _run_layout(bits, rows, count)
            with self._lock:
                known = self._headers.get(identity)
            if known is None:
                if info.st_size != total:
                    raise _PageCorrupt("offset page run size mismatch")
                if refs_at > ARTIFACT_OFFSET_MAX_LOOKUP_BYTES:
                    raise _LookupBudgetExceeded
                prefix = _pread_exact(descriptor, refs_at, 0)
                header, stored, buckets = prefix[:_HEADER.size], prefix[_HEADER.size:table], prefix[table:]
                fields = _HEADER.unpack(header)
                if (fields != (_RUN_MAGIC, bits, 0, run["start"], run["end"], rows, count)
                        or stored != bytes.fromhex(run["digest"])
                        or hashlib.blake2b(header + buckets, digest_size=16).digest() != stored):
                    raise _PageCorrupt("offset page run header mismatch")
                with self._lock:
                    if len(self._headers) >= ARTIFACT_OFFSET_MAX_ENTRIES * 32:
                        self._headers.clear()
                    self._headers[identity] = fields
            bucket = needle >> (32 - bits) if bits else 0
            first, first_digest, after, _ = (*_BUCKET.unpack(_pread_exact(descriptor, _BUCKET.size, table + bucket * _BUCKET.size)),
                                             *_BUCKET.unpack(_pread_exact(descriptor, _BUCKET.size, table + (bucket + 1) * _BUCKET.size)))
            if not first <= after <= count:
                raise _PageCorrupt("offset page bucket range invalid")
            if (after - first) * 8 > ARTIFACT_OFFSET_MAX_LOOKUP_BYTES:
                raise _LookupBudgetExceeded
            raw = _pread_exact(descriptor, (after - first) * 8, refs_at + first * 8)
            if hashlib.blake2b(raw, digest_size=8).digest() != first_digest:
                raise _PageCorrupt("offset page bucket digest mismatch")
            entries = _le_array("Q", raw)
            low = bisect_left(entries, needle << 32)
            high = bisect_left(entries, (needle + 1) << 32)
            if high - low > ARTIFACT_OFFSET_MAX_CANDIDATES:
                raise _LookupBudgetExceeded
            numbers = sorted({entries[index] & 0xFFFFFFFF for index in range(low, high)})
            found = []
            for number in numbers:
                check_tool_output_index_deadline()
                if number >= rows:
                    raise _PageCorrupt("offset page row number invalid")
                position = int.from_bytes(_pread_exact(descriptor, 8, offsets_at + number * 8), "little")
                length = int.from_bytes(_pread_exact(descriptor, 4, lengths_at + number * 4), "little")
                if not (run["start"] <= position and 0 < length <= ARTIFACT_OFFSET_MAX_LINE_BYTES
                        and position + length <= run["end"]):
                    raise _PageCorrupt("offset page row address invalid")
                if position >= floor:
                    found.append((position, length, _pread_exact(descriptor, 32, digests_at + number * 32)))
                    if len(found) > ARTIFACT_OFFSET_MAX_CANDIDATES:
                        raise _LookupBudgetExceeded
            return found
        finally:
            os.close(descriptor)

    # 函数用途: 安排后台构建（同键进行中、队列满或同代次已拒绝时忽略）。
    def _schedule(self, source, version) -> None:
        key = _key(source)
        with self._lock:
            if (key in self._building or len(self._building) >= ARTIFACT_OFFSET_BUILD_QUEUE
                    or self._rejected.get(key, (None, ""))[0] == version):
                return
            work = self._building[key] = _SourceBuild(threading.Condition(self._lock))
        try:
            self._pool.submit(self._build, key, source, version, work, True)
        except RuntimeError:
            self._finish_build(key, work)

    def _finish_build(self, key, work: _SourceBuild) -> None:
        with self._lock:
            self._building.pop(key, None)
            work.finished = True
            work.changed.notify_all()

    # LLM: 请求触发的后台构建按通道单元推进到覆盖当前长度：每个单元的字节与时间额度与 tool_outputs 通道一片相同
    #   （STORAGE_LANE_SLICE_BYTES/_MS）；做完一个单元先让出一片时长，再把下一个单元重新排进构建池（占空比不超过一半，
    #   池里别的源可以插队，进程退出时池拒收新单元即停）。源正在追加或偏移页锁竞争导致单元未推进时退避复核一次。
    #   前台内存余量吃紧、持续无进展、出错或已覆盖到当前长度时唤醒读者。一次查找既不在前台活动旁不间断地整源构建，
    #   也不会只建一个单元就停（否则繁忙会话里的旧产物要靠一次次失败的读取推进）。
    # 函数用途: 后台推进一个偏移页单元，需要续建时让出一片后把下一个单元排进构建池。
    def _build(self, key, source, version, work: _SourceBuild, can_retry: bool) -> None:
        from ...common.memory_headroom import foreground_memory_headroom_low
        from ...user_space.storage_lanes import STORAGE_LANE_SLICE_MS

        queued = False
        try:
            outcome = self._build_unit(key, source, version, work)
            if (outcome == "progress" or (outcome == "retry" and can_retry)) and not foreground_memory_headroom_low():
                time.sleep(STORAGE_LANE_SLICE_MS / 1000)
                try:
                    self._pool.submit(self._build, key, source, version, work, outcome == "progress")
                    queued = True
                except RuntimeError:
                    pass
        finally:
            if not queued:
                self._finish_build(key, work)

    # LLM: 源锁外、偏移页锁内进行：清单不符就整份重建；每个 run 落盘后立刻发布清单（可续）；不可索引记入拒绝表。
    # 函数用途: 推进一个通道单元，区分可继续推进、并发变更需复核、构建结束。
    def _build_unit(self, key, source, version, work: _SourceBuild) -> str:
        from ...common.json_io import locked_json_path
        from ...user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_MS

        try:
            directory = source.open_parent()
            try:
                with source.open("rb") as handle:
                    leaf = source.relative_parts[-1]
                    descriptor = handle.fileno()
                    info = os.fstat(descriptor)
                    version = index_generation(info)
                    current = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                        return "finished"
                    sealed = self._sealed_digest_with_loader(directory, leaf, json.load)
                    if sealed is None:
                        return "finished"
                    with locked_json_path(source.path.parent / pages_doc_name(leaf), blocking=False):
                        read, _written = _extend_locked(directory, leaf, descriptor, sealed, self.decode,
                                                        self.references, STORAGE_LANE_SLICE_BYTES,
                                                        STORAGE_LANE_SLICE_BYTES,
                                                        time.monotonic() + STORAGE_LANE_SLICE_MS / 1000,
                                                        source.path)
                    try:
                        loaded = _read_doc(directory, leaf)
                    except _PageCorrupt:
                        loaded = None
                    latest = os.fstat(descriptor)
                    if loaded is not None:
                        doc = loaded[0]
                        with self._lock:
                            if work.source != tuple(doc["source"]):
                                work.start = doc["covered"] - read
                            work.source = tuple(doc["source"])
                            work.covered = doc["covered"]
                            work.changed.notify_all()
                        if read > 0 and work.covered < latest.st_size:
                            return "progress"
                        # 扫描用完时间片时没有机会归并。首建或覆盖翻倍才另排一片，零星追加不重写大表。
                        if (read > 0 and work.start * 2 <= work.covered
                                and _can_fold_runs(doc, STORAGE_LANE_SLICE_BYTES)):
                            return "progress"
                    if read == 0 and index_generation(latest) != version:
                        return "retry"
            finally:
                os.close(directory)
        except BlockingIOError:
            return "retry"
        except (_Unindexable, _PageCorrupt, ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, (_Unindexable, _PageCorrupt)) else type(exc).__name__
            with self._lock:
                self._rejected[key] = (version, reason)
                while len(self._rejected) > ARTIFACT_OFFSET_MAX_ENTRIES:
                    self._rejected.pop(next(iter(self._rejected)))
            _LOGGER.debug("artifact offset pages unavailable: %s", reason)
        except OSError as exc:
            _LOGGER.debug("artifact offset pages build failed: %s", type(exc).__name__)
        return "finished"

    # LLM: 只在拿到偏移页锁时删除（别人正在建就留给他重核）；删清单与其 run，下一次构建从零开始。
    # 函数用途: 失败关闭时丢弃一个源的偏移页。
    def _discard(self, source, directory, leaf) -> None:
        from ...common.json_io import locked_json_path

        with self._lock:
            self._validated.pop(_key(source), None)
            # 丢页后让通道重新巡检（各片仍受预算约束）：清掉进程内进度，正在执行的一片也不写回、不报告完成；
            #   下一片按持久游标续扫时，游标已越过却没有清单的段从它重新检查（见 _resume_position）。
            self._lane.clear()
            self._discards += 1
        try:
            with locked_json_path(source.path.parent / pages_doc_name(leaf), blocking=False):
                try:
                    loaded = _read_doc(directory, leaf)
                except _PageCorrupt:
                    loaded = None
                if loaded is not None:
                    for name in [run["name"] for run in loaded[0]["runs"]] + loaded[0]["retire"]:
                        _unlink(directory, name)
                _unlink(directory, pages_doc_name(leaf))
        except (BlockingIOError, OSError):
            pass


# 函数用途: 返回进程内缓存键（认证根与索引路径）。
def _key(source) -> tuple[str, str]:
    return str(source.root), str(source.path)


# 函数用途: 经目录 FD 读取封存段清单（nofollow；复用 tool_output_paths 的形状校验）。
def _read_manifest_at(directory: int, load) -> dict | None:
    try:
        descriptor, _ = _open_regular(directory, TOOL_OUTPUT_SEALED_MANIFEST_NAME)
    except (OSError, _PageCorrupt):
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            payload = load(handle)
    except (OSError, ValueError):
        return None
    return payload if _manifest_shape_valid(payload) else None


# 类用途: 让内存中的尾部字节按 _raw_index_rows 的 read 协议被逐块消费。
class _BytesReader:
    # 函数用途: 绑定尾部字节。
    def __init__(self, data: bytes) -> None:
        self.data, self.position = data, 0

    # 函数用途: 返回下一块字节。
    def read(self, size: int) -> bytes:
        chunk = self.data[self.position:self.position + size]
        self.position += len(chunk)
        return chunk


# LLM: 持偏移页锁调用。清单不符当前源（替换/截断/同长度改写/无见证变化或封存摘要不符）时退休旧 run 并从零开始；
#   每个新 run 覆盖下一段完整行（单 run 受原构建数组额度约束，budget 限制本次新读的源字节），落盘后立即发布清单（可续）；
#   合并按二进制计数（前一个 run 不大于新 run 的两倍），只读两个 run 的表（不重读源），受 merge_bytes 表字节额度约束，摊还 O(log)。
# 函数用途: 把一个源的偏移页扩展到当前长度，返回 (新读源字节, 写出派生字节)。
def _extend_locked(directory, leaf, descriptor, sealed, decode, references, budget, merge_bytes,
                   deadline: float | None, source_path) -> tuple[int, int]:
    from ...common.json_io import locked_json_path

    info = os.fstat(descriptor)
    try:
        current = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return 0, 0
    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
        # 持锁后复核：源叶已退休或被替换时不为旧 FD 写页（退休清理持同一把锁删页）。
        return 0, 0
    # 证明基准取扫描前的代次：之后的任何非追加变化都会让基准到当前代次的见证链断开。
    proof = list(index_generation(info))
    try:
        loaded = _read_doc(directory, leaf)
    except _PageCorrupt:
        loaded = None
    doc = loaded[0] if loaded is not None else None
    changed = False
    opener = _witness_opener(directory)
    matches = doc is not None and _doc_matches_source(doc, info, sealed, opener)
    if doc is not None and not matches and not sealed:
        # 持偏移页锁时只非阻塞尝试写者锁。写者可能尚未发表见证，冲突时保留水位。
        with locked_json_path(source_path, blocking=False):
            info = os.fstat(descriptor)
            proof = list(index_generation(info))
            matches = _doc_matches_source(doc, info, sealed, opener, wait_for_publish=False)
    if not matches or _legacy_projection(doc):
        retired = ([run["name"] for run in doc["runs"]] + doc["retire"]) if doc is not None else []
        doc = _fresh_doc(leaf, info, sealed, (doc["next_seq"] if doc is not None else 1))
        doc["retire"] = retired
    elif doc["retire"]:
        for name in doc["retire"]:
            _unlink(directory, name)
        doc["retire"], changed = [], True
    size, written = info.st_size, 0
    if sealed:
        if doc["covered"] == size:
            return 0, (_publish(directory, pages_doc_name(leaf), [_doc_bytes(doc)]) if changed else 0)
        # 封存段整段一次建页并与 owner 清单 sha256 核对；不符即不可索引，永不按不符内容建页。
        digest = hashlib.sha256()
        build = _scan_run(descriptor, 0, size, size, decode, references, digest)
        if build.end != size or digest.hexdigest() != sealed:
            raise _Unindexable("sealed segment digest mismatch")
        written += _append_run(directory, leaf, doc, build, proof)
        return size, written + _publish(directory, pages_doc_name(leaf), [_doc_bytes(doc)])
    start = doc["covered"]
    if start == size and _can_fold_runs(doc, merge_bytes):
        # 已追平的收尾片只读派生表，按原清单顺序一次归并，原子发布前旧页仍有效。
        merged = _merged_build(directory, doc["runs"])
        doc["retire"].extend(run["name"] for run in doc["runs"])
        doc["runs"] = []
        written = _append_run(directory, leaf, doc, merged, proof)
        return 0, written + _publish(directory, pages_doc_name(leaf), [_doc_bytes(doc)])
    while doc["covered"] < size and (budget is None or doc["covered"] - start < budget):
        if deadline is not None and doc["covered"] > start and time.monotonic() >= deadline:
            break
        tracker = _AppendProof(descriptor, opener, proof, deadline)
        tracker.update(b"")
        if tracker.broken:
            break
        limit = size if budget is None else min(size, start + budget)
        build = _scan_run(descriptor, doc["covered"], limit, size, decode, references, tracker)
        tracker.update(b"")
        if tracker.broken or build.end == doc["covered"]:
            # 扫描期间出现无见证的变化：本 run 不发布，下一次查找按清单证明规则决定续建或整份重建。
            break
        proof = tracker.proof
        written += _append_run(directory, leaf, doc, build, proof)
        while len(doc["runs"]) >= 2:
            last, previous = doc["runs"][-1], doc["runs"][-2]
            cost = _run_table_bytes(previous) + _run_table_bytes(last)
            if (tracker.expired() or previous["end"] - previous["start"] > 2 * (last["end"] - last["start"])
                    or cost > merge_bytes or cost > _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES):
                break
            merge_bytes -= cost
            merged = _merged_build(directory, (previous, last))
            doc["runs"] = doc["runs"][:-2]
            doc["retire"] = doc["retire"] + [previous["name"], last["name"]]
            written += _append_run(directory, leaf, doc, merged, proof)
        tracker.update(b"")
        doc["generation"] = tracker.proof
        # 每个 run 落盘后立即发布清单：中断后从已发布水位续建。
        written += _publish(directory, pages_doc_name(leaf), [_doc_bytes(doc)])
        changed = False
    if changed:
        written += _publish(directory, pages_doc_name(leaf), [_doc_bytes(doc)])
    return doc["covered"] - start, written


# 函数用途: 返回一个 run 文件的总字节数（合并额度按表字节计）。
def _run_table_bytes(run: dict) -> int:
    return _run_layout(run["bits"], run["rows"], run["refs"])[-1]


# 函数用途: 归并只占一片已有的表字节预算，不扩大构建数组上限。
def _can_fold_runs(doc: dict, budget: int) -> bool:
    return (len(doc["runs"]) > 1
            and sum(map(_run_table_bytes, doc["runs"])) <= min(budget, _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES))


# LLM: 合并只信任通过头摘要与逐桶摘要整体核验的 run；行号平移后按分区重排，行地址与原字节摘要原样搬运。
# 函数用途: 顺序合并连续的页，逐页读一次，避免反复复制已合并的前缀。
def _merged_build(directory: int, runs) -> _RunBuild:
    partitions = [array("Q") for _ in range(256)]
    merged = _RunBuild(runs[0]["start"], runs[-1]["end"], array("Q"), array("I"), bytearray(), partitions, True)
    for run in runs:
        page = _load_run(directory, run)
        refs, delta = page.partitions[0], len(merged.offsets)
        merged.offsets.extend(page.offsets)
        merged.lengths.extend(page.lengths)
        merged.digests.extend(page.digests)
        merged.lf_only = merged.lf_only and page.lf_only
        for partition in range(256):
            low = bisect_left(refs, partition << 56)
            high = bisect_left(refs, (partition + 1) << 56) if partition < 255 else len(refs)
            chunk = refs[low:high]
            partitions[partition].extend(chunk if not delta else array("Q", (value + delta for value in chunk)))
    return merged


# 函数用途: 整体读入并核验一个 run（头、桶表与逐桶摘要），返回其表（引用放在 partitions[0]）。
def _load_run(directory: int, run: dict) -> _RunBuild:
    descriptor, info = _open_regular(directory, run["name"])
    try:
        table, refs_at, offsets_at, lengths_at, digests_at, total = _run_layout(run["bits"], run["rows"], run["refs"])
        if info.st_size != total:
            raise _PageCorrupt("offset page run size mismatch")
        data = _pread_exact(descriptor, total, 0)
    finally:
        os.close(descriptor)
    header, stored, buckets = data[:_HEADER.size], data[_HEADER.size:table], data[table:refs_at]
    if (_HEADER.unpack(header) != (_RUN_MAGIC, run["bits"], 0, run["start"], run["end"], run["rows"], run["refs"])
            or stored != bytes.fromhex(run["digest"])
            or hashlib.blake2b(header + buckets, digest_size=16).digest() != stored):
        raise _PageCorrupt("offset page run header mismatch")
    raw_refs = data[refs_at:offsets_at]
    for bucket in range(1 << run["bits"]):
        first, check = _BUCKET.unpack_from(buckets, bucket * _BUCKET.size)
        after = _BUCKET.unpack_from(buckets, (bucket + 1) * _BUCKET.size)[0]
        if not first <= after <= run["refs"] or hashlib.blake2b(raw_refs[first * 8:after * 8], digest_size=8).digest() != check:
            raise _PageCorrupt("offset page bucket digest mismatch")
    return _RunBuild(run["start"], run["end"], _le_array("Q", data[offsets_at:lengths_at]),
                     _le_array("I", data[lengths_at:digests_at]), bytearray(data[digests_at:]),
                     [_le_array("Q", raw_refs)], ".scope." in run["name"])


# 函数用途: 写出一个 run 文件并把它接到清单末尾（推进覆盖水位与证明基准代次）。
def _append_run(directory, leaf, doc, build: _RunBuild, proof: list) -> int:
    projection = "scope" if build.lf_only else "universal"
    name = f"{pages_doc_name(leaf)}.{projection}.{doc['next_seq']}.run"
    meta, chunks = _encode_run(build, name)
    written = _publish(directory, name, chunks)
    doc["runs"].append(meta)
    doc["next_seq"] += 1
    doc["covered"] = build.end
    doc["generation"] = proof
    return written


# 函数用途: 序列化偏移页清单。
def _doc_bytes(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


# LLM: 宿主写者在索引追加锁内、刚发表见证之后调用（links 是它刚写出的连续见证链，末项的后代次就是当前代次）。
#   主索引偏移页的证明基准离链尾已有半个见证窗口（ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT // 2 次追加）时，沿这条链把基准
#   前移到当前代次：只改基准，不改覆盖水位与 run，于是两次读取之间的大量追加不会把证明挤出窗口、迫使整份重建。
#   清单的基准只会前移（建页者、本函数）或随整份重建换成更新的代次，所以缓存的基准若在当前 inode 上、离链尾不足半个窗口
#   （链上长度严格递增，按长度一次比较），真实基准只会更近：这种最常见的追加不做任何系统调用。其余情况才 lstat 清单
#   （身份变了就重读）、在链上定位基准；真正前移时非阻塞地取偏移页锁（有人正在建页就跳过，建页者自己会前移基准），
#   在锁内重读清单、按链核对后原子替换；任何不符都不改清单。
# 函数用途: 写者追加后按需把主索引偏移页的证明基准前移到当前代次。
def advance_primary_pages_proof(directory_path, links) -> None:
    from ...common import nofollow_fs
    from ...common.json_io import locked_json_path

    half = ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT // 2
    if not links:
        return
    current, key = links[-1][1], os.path.join(directory_path, pages_doc_name("index.jsonl"))
    cached = _WRITER_PROOFS.get(key)
    if (cached is not None and len(cached[1]) == 5 and cached[1][:2] == current[:2]
            and (len(links) < half or cached[1][2] > links[-half][0][2])):
        return
    doc_path = directory_path / pages_doc_name("index.jsonl")
    try:
        identity = index_generation(os.lstat(doc_path))
    except OSError:
        return
    if not nofollow_fs._supports_dir_fd():
        return
    try:
        if cached is None or cached[0] != identity:
            directory = os.open(directory_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW)
            try:
                loaded = _read_doc(directory, "index.jsonl")
            finally:
                os.close(directory)
            if loaded is None:
                return
            if len(_WRITER_PROOFS) >= ARTIFACT_OFFSET_MAX_ENTRIES:
                _WRITER_PROOFS.clear()
            cached = _WRITER_PROOFS[key] = (identity, tuple(loaded[0]["generation"]))
        # 基准是链上某条见证的前代次时，它落后链尾的追加次数；不在链上（已是当前代次或证明已断）记为 0。
        behind = next((len(links) - position for position, link in enumerate(links) if link[0] == cached[1]), 0)
        if behind < half:
            return
        with locked_json_path(doc_path, blocking=False):
            directory = os.open(directory_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW)
            try:
                loaded = _read_doc(directory, "index.jsonl")
                if loaded is None:
                    return
                doc = loaded[0]
                cursor = tuple(doc["generation"])
                for link in links:
                    if link[0] == cursor:
                        cursor = link[1]
                if (doc["source"] != list(current[:2]) or doc["sealed"] or cursor != current
                        or doc["generation"] == list(current)):
                    return
                doc["generation"] = list(current)
                _publish(directory, pages_doc_name("index.jsonl"), [_doc_bytes(doc)])
                # 新清单的身份与基准直接记入缓存（仍在锁内），下一次追加不必重读清单。
                _WRITER_PROOFS[key] = (index_generation(os.lstat(doc_path)), current)
            finally:
                os.close(directory)
    except (OSError, _PageCorrupt):
        return


# LLM: tool_outputs 通道休息窗内的有界预建：封存段（旧到新）再主索引，把缺页或覆盖不足的源补建，供首个查找直接使用。
#   每检查一个源（打开源叶）都计入本片的条目/字节/时间预算（至少推进一个单元），游标按封存清单代次续扫；
#   清单代次与主索引代次都没变且上一轮已扫完时，整片只做两次 lstat，不打开任何源叶；写入经 request.run_write 写门；
#   同代次构建失败的源本进程不再重试。查找失败关闭丢页（_discard）发生在本片执行期间时，本片已越过的叶可能正是被丢的，
#   所以不写回进程内进度、不报告完成；下一片经 _resume_position 核对游标越过的段后续扫。
# 函数用途: 在 tool_outputs 通道里推进 owner 工具索引偏移页的预建，返回计量与错误。
def maintain_tool_output_offset_pages(request, budget) -> dict:
    from ...common import nofollow_fs
    from ...common.json_io import locked_json_path
    from ...common.tool_output_paths import sealed_tool_output_index_paths_in, tool_output_root
    from .reader import _ARTIFACT_PAGES as pages

    report = {"items": 0, "bytes": 0, "errors": [], "pending": False, "progress": None}
    if not nofollow_fs._supports_dir_fd():
        return report
    home = request.home.owner_home_dir
    root = tool_output_root(home)
    catalog, primary = _lstat_generation(root / "index.sealed.manifest"), _lstat_generation(root / "index.jsonl")
    with pages._lock:
        progress = pages._lane.get(str(root))
        discards = pages._discards
    # 没有进程内进度时（新进程，或丢页/条目上限清掉了进度）才看通道回执游标里持久的建页进度（只在同一封存清单代次下、
    #   且游标越过的段都还有页时续扫，见 _resume_position）。
    saved = request.cursor.get("offset_pages") if progress is None else None
    if progress is None or progress[0] != catalog:
        progress = (catalog, None, 0, None)
    _, primary_done, position, leaves = progress
    if leaves is not None and position >= len(leaves) and primary_done == primary:
        return report
    try:
        directory = nofollow_fs.open_directory_beneath(home, ("blobs", "tool_outputs"), require_dir_fd=True)
    except FileNotFoundError:
        return report
    except (OSError, ValueError):
        report["errors"].append({"code": "tool_output_offset_pages_unreadable"})
        return report
    inspected = 0
    try:
        if leaves is None:
            # 名单按清单代次缓存：续扫的各片不再重读、重解析清单。
            leaves = tuple(path.name for path in sealed_tool_output_index_paths_in(root))
            position = _resume_position(directory, saved, catalog, leaves)
        while position < len(leaves):
            if inspected and budget.exhausted(inspected, report["bytes"]):
                report["pending"] = True
                break
            inspected += 1
            published = report["bytes"]
            stop = _prebuild_one(request, pages, directory, root, leaves[position], budget, report, locked_json_path)
            _note_progress(directory, leaves[position], report, published, catalog)
            if stop or report["pending"]:
                report["pending"] = True
                break
            position += 1
        if not report["pending"] and primary_done != primary:
            if primary is None or primary[2] <= ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES:
                # 直扫上限内的主索引查找时整段直扫，不需要页：不打开、不计预算。
                primary_done = primary
            elif inspected and budget.exhausted(inspected, report["bytes"]):
                report["pending"] = True
            else:
                published = report["bytes"]
                stop = _prebuild_one(request, pages, directory, root, "index.jsonl", budget, report, locked_json_path)
                _note_progress(directory, "index.jsonl", report, published, catalog)
                if stop or report["pending"]:
                    report["pending"] = True
                else:
                    primary_done = primary
    finally:
        os.close(directory)
    with pages._lock:
        if pages._discards != discards:
            report["pending"] = True
        else:
            if len(pages._lane) >= ARTIFACT_OFFSET_MAX_ENTRIES:
                pages._lane.clear()
            pages._lane[str(root)] = (catalog, primary_done, position, leaves)
    return report


# LLM: 只有这一单元真的发布了覆盖（读入字节增加）才记进度：叶名、源身份 [dev, ino]、清单的覆盖水位，以及本片看到的
#   封存清单代次（续扫位置只在同一代次下有效）；空转片、拿不到锁的片都不改变它，从同一位置重建到同一水位时值也相同，
#   供通道持久游标判断“确有进展”。
# 函数用途: 把本片最后一次真实发布的建页进度写进 report["progress"]。
def _note_progress(directory: int, leaf: str, report: dict, published: int, catalog) -> None:
    if report["bytes"] <= published:
        return
    try:
        loaded = _read_doc(directory, leaf)
    except (_PageCorrupt, OSError):
        return
    if loaded is not None:
        report["progress"] = {"leaf": leaf, "generation": list(loaded[0]["source"]), "covered": loaded[0]["covered"],
                              "catalog": None if catalog is None else list(catalog)}


# LLM: 持久游标只在“记下它时的封存清单代次”等于当前代次、且所记源叶的身份 [dev, ino] 未变时续扫（同代次快路径：
#   之前的封存段在那个代次下都已检查过）；旧版游标（没有清单代次）、压缩器发布了新封存清单（新段可见）、源被替换或
#   游标格式不对都按不匹配处理，从第一个封存段起逐个检查（每个都计入预算），新出现的段都检查过之后通道才会报告完成。
#   游标越过的段在它之后仍可能被查找失败关闭丢掉页（本进程或已退出的进程）：续扫前逐个 stat（不打开源叶）核对，
#   需要页（普通文件且超过直扫上限）却没有清单的第一个段就是起始位置，通道重新建好它之前不会报告完成。
# 函数用途: 由通道回执游标里的建页进度算出本片的起始位置（不匹配时为 0）。
def _resume_position(directory: int, saved, catalog, leaves: tuple) -> int:
    if not isinstance(saved, dict) or "catalog" not in saved:
        return 0
    if saved["catalog"] != (None if catalog is None else list(catalog)):
        return 0
    leaf = saved.get("leaf")
    if leaf != "index.jsonl" and leaf not in leaves:
        return 0
    try:
        info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return 0
    if saved.get("generation") != [info.st_dev, info.st_ino]:
        return 0
    position = len(leaves) if leaf == "index.jsonl" else leaves.index(leaf)
    for index, name in enumerate(leaves[:position]):
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES:
            try:
                os.stat(pages_doc_name(name), dir_fd=directory, follow_symlinks=False)
            except OSError:
                return index
    return position


# 函数用途: 返回路径当前的 lstat 代次（缺失或不可读为 None），只作通道“目录未变”的见证。
def _lstat_generation(path) -> tuple | None:
    try:
        return index_generation(os.lstat(path))
    except OSError:
        return None


# LLM: 封存段退休后由同一趟维护删掉它的派生页：经同一偏移页锁与在途建页者协调（建页者持锁后复核源叶仍在，
#   不会为已退休的叶重写页），删除清单、run 与临时叶；锁叶本身不删（可能有别的线程/进程正在等同一 inode，删了会让
#   两个持有者锁在不同 inode 上），每个退休段只留一个零字节锁叶。
# 函数用途: 删除已退休封存段的偏移页派生文件，返回删除的字节数。
def discard_retired_offset_pages(root, directory: int, leaves) -> int:
    from ...common.json_io import locked_json_path

    docs = [pages_doc_name(leaf) for leaf in leaves]
    if not docs:
        return 0
    names = os.listdir(directory)
    freed = 0
    for doc_name in docs:
        with locked_json_path(root / doc_name):
            for name in names:
                if name != doc_name and (not name.startswith(doc_name + ".") or name == doc_name + ".lock"):
                    continue
                try:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        os.unlink(name, dir_fd=directory)
                        freed += info.st_size
                except FileNotFoundError:
                    continue
    return freed


# 函数用途: 为通道预建一个源的偏移页（一个单元），把计量写进 report；预算已用尽而仍有工作时返回 True。
def _prebuild_one(request, pages, directory, root, leaf, budget, report, locked_json_path) -> bool:
    try:
        descriptor = os.open(leaf, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
    except OSError:
        return False
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size <= ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES):
            return False
        source = _LaneSource(root, leaf)
        version = index_generation(info)
        with pages._lock:
            if pages._rejected.get(_key(source), (None, ""))[0] == version:
                return False
        sealed = pages._sealed_digest_with_loader(directory, leaf, json.load)
        if sealed is None:
            return False
        try:
            state = pages._state(source, directory, leaf, descriptor, info, sealed)
        except _PageCorrupt:
            state = None
        if (state is not None and info.st_size - state.doc["covered"] <= ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES
                and state.doc["generation"] == list(version)):
            return False
        remaining = budget.max_bytes - report["bytes"]
        if report["items"] and (budget.remaining_ms() <= 0 or remaining <= 0 or (sealed and info.st_size > remaining)):
            report["pending"] = True
            return True
        allowance = max(remaining, ARTIFACT_OFFSET_SCAN_CHUNK_BYTES)

        def work():
            with locked_json_path(root / pages_doc_name(leaf), blocking=False):
                return _extend_locked(directory, leaf, descriptor, sealed, pages.decode, pages.references,
                                      None if sealed else allowance, allowance, budget.deadline, root / leaf)

        read, _written = request.run_write(work)
        report["items"] += 1
        report["bytes"] += read
        if info.st_size - (state.doc["covered"] if state is not None else 0) - read > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES:
            report["pending"] = True
            return True
    except BlockingIOError:
        report["pending"] = True
    except (_Unindexable, _PageCorrupt, ValueError, RecursionError) as exc:
        with pages._lock:
            pages._rejected[_key(_LaneSource(root, leaf))] = (index_generation(os.fstat(descriptor)), str(exc))
        report["errors"].append({"code": "tool_output_offset_pages_unindexable"})
    except OSError:
        report["errors"].append({"code": "tool_output_offset_pages_failed"})
    finally:
        os.close(descriptor)
    return False


@dataclass(frozen=True)
class _LaneSource:
    root: Any
    leaf: str

    @property
    def path(self):
        return self.root / self.leaf


__all__ = ["ArtifactOffsetPages", "discard_retired_offset_pages", "maintain_tool_output_offset_pages", "pages_doc_name"]
