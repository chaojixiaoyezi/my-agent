# LLM: 留存计划只读。候选索引维护显式进入同一提交锁，来源不明时保留节点并报告错误。
# 模块用途: 生成留存计划，并为留存执行入口提供候选不可变节点维护片。
from __future__ import annotations

"""Memory v2 retention 的扫描、计划和候选索引维护。"""

import errno
import hashlib
import heapq
import io
import json
import marshal
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time as time
import weakref
import zlib
from bisect import bisect_left
from collections import Counter, OrderedDict, UserDict
from collections.abc import MutableSet, Set
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from fnmatch import fnmatchcase
from functools import partial
from itertools import batched, chain, islice
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from ..audit.paths import audit_segment_day, audit_segment_paths
from ..common import cache_capacity
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.derived_record_facts import derived_run_keys, derived_terminal_expired
from ..common.json_io import locked_json_path, read_json_object_report, read_jsonl_objects_report
from ..common.log_redaction import redact_sensitive_text
from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath
from ..conversation.hamt_reachability import _Directory, _regular
from ..conversation.models import ConversationThread
from ..conversation.store_io import (
    ImmutableIndexNodeMissing,
    ImmutableJsonIndex,
    immutable_node_path,
    safe_file_stem,
)
from ..conversation.thread_ledger_segments import archive_dir_for
from ..conversation.workspace_paths import canonical_task_root, durable_work_root
from ..io.sqlite_header import scan_open_sqlite_header
from ..user_space.directory_paging import directory_page
from ..user_space.home_layout import safe_task_slug
from ..user_space.home_layout_v2 import owner_retention_view
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES
from . import candidate_node_maintenance, reference_pins, retention_scan_budget
from .candidate_ledger import (
    FORMAT,
    _validate_manifest,
    candidate_node_children,
    candidate_node_name,
    candidate_records_directory,
    prepare_candidate_node_shards,
    read_manifest,
)
from .candidate_models import MemoryCandidate, normalize_utc_now
from .candidate_pin_index import CandidatePinIndex
from .candidates import (
    _COLD_REF,
    CandidateService,
    CandidateStoreCorruptError,
    _hydrate_candidate,
    _validate_cold_envelope,
    candidate_retention_eligible,
)
from .curator_models import MemoryCuratorState
from .curator_run_log import _CURSOR_CHECKPOINT, _CURSOR_DELTA
from .reference_pins import target_pin_read, target_pin_read_enabled, watch_pin_source
from .retention_models import (
    MEMORY_RETENTION_POLICY_MISSING,
    TASK_TERMINAL_STATUSES,
    MemoryRetentionAction,
    MemoryRetentionError,
    MemoryRetentionPolicy,
    MemoryRetentionReport,
    retention_action_id,
)
from .retention_scan_budget import (
    RETENTION_SCAN_SLICE_BYTES,
    RETENTION_SCAN_SLICE_ENTRIES,
    RetentionScanBudget,
)

# 一天按 86400 秒算：保留期换算成秒的统一口径。
_DAY_SECONDS = 86_400
# 候选 JSON 节点确认不可达后至少保留 24 小时，给重新引用和事务恢复留出时间。
_CANDIDATE_NODE_GRACE_SECONDS = 24 * 60 * 60
# 过期会话回收前按后台整理游标往后探查可学习消息时，每页读取的会话行数。
_UNCURATED_PROBE_PAGE_ROWS = 16
# 同一会话最多探查的页数；读不完按“未确认读完”处理。
_UNCURATED_PROBE_MAX_PAGES_COUNT = 4
_SUBAGENT_SCRATCH_PATHS = (
    Path("inbox"),
    Path("outbox"),
    Path("compactions"),
    Path("artifacts") / "tool_outputs",
)
# 口径与 tool_output_days_after_terminal / trash_days 一致；用户嫌参数多，所以写代码常量、不新增配置项。
# 快照与工具清单的保留期：30 天（诊断和人工排查够用）。
_CONTEXT_BUNDLE_SNAPSHOT_DAYS = 30
# 日期目录里的 latest 副本永远不动：它们是"最近一份快照"的入口，删了会让排查没有起点。
_CONTEXT_BUNDLE_LATEST_PREFIX = "latest_context_bundle"
# 最后墓碑发布可能成功后才报fsync错误；此保护件在整个事务已确认后才移除。
_TRASH_COMMIT_PENDING = ".retention-pending"
# 会话家族里的 SQLite 主库及其旁车：节点库、旧用量库、去重库。
_SQLITE_MEMBER = re.compile(r"\.sqlite3(?:-wal|-shm|-journal)?\Z")
_TRASH_PURGE_PAYLOAD = ".retention-purge-payload"
_PIN_CURSOR_KEY = "pins:projection"
# 规划器须先交出真实失效原因，再重读该单元；不是工作量，也不是发布许可。
_PIN_RETRY_CHECKPOINT = object()
_PIN_BUILDS = OrderedDict()
_PIN_BUILDS_LOCK = threading.Lock()
_CURRENT_PIN_BUILDS = OrderedDict()
# 为别的owner让出槽位而停放的构建器（LRU，容量同槽位数）；同owner带同一令牌回来时原样续跑。
_PARKED_PIN_BUILDS = OrderedDict()
_EXECUTION_CURSOR_KEY = "execution:pending"
# T4-04：执行端复核共享投影的推进位置（阶段、推进步数），与规划端的投影键分开存，规划端弹出或换掉投影键都不影响它。
_EXECUTION_PIN_PROGRESS_KEY = "execution:pin_progress"
_EXECUTION_PLANS = OrderedDict()
_CANDIDATE_NODES_CURSOR_KEY = "candidate:immutable_nodes"
_CANDIDATE_NODE_MARKS = OrderedDict()
# 同一引用单元连续这么多次尝试都撞上来源变化即转为热单元：停止整份重读，只按元数据探测是否静默。
_PIN_UNIT_HOT_ATTEMPT_COUNT = 3
# 热单元全部监视路径静默满这么多秒才回到正常重读；与停滞维护的重新到期间隔一致。
_PIN_UNIT_HOT_QUIET_SECONDS = 300
# 目录单元这么多成员以内在一次调用里同步列完（名字与inode，不逐成员计预算），列表不再跨切片被并发改名打断。
_PIN_DIRECTORY_SYNC_LIST_MEMBERS = 4096
# 构建器占住槽位连续用满这么多个维护片后，别的owner被拒时才可被停放让出槽位（时间片）。
_PIN_SLOT_QUANTUM_SLICE_COUNT = 16
_PIN_MAINTENANCE_STOP = ContextVar("pin_maintenance_stop", default=None)


# LLM: 单元只缓存自己来源的贡献；代次变化只让本单元失效重读，绝不据旧贡献断言无新引用。
# 类用途: 引用投影里可独立重读的一组来源（正式记忆、候选、任务、线程、Curator运行/状态/依赖、目录成员）。
@dataclass(eq=False, slots=True)
class _PinUnit:
    key: tuple
    kind: str
    primary: tuple = ()
    observed: tuple = ()
    paths: set = field(default_factory=set)
    pins: Any = None
    extra: Any = None
    state: str = "stale"
    failures: int = 0
    read_now: Any = None
    seen: bool = True
    resolutions: tuple = ()


@dataclass(frozen=True, slots=True, eq=False)
class _PinLeaf:
    """目录清单里的文件共享父路径。用完整路径做相等比较，原 Path 也能直接查询。"""
    parent: Path
    name: str
    def __fspath__(self):
        return str(self.parent / self.name)
    __str__ = __fspath__
    def __hash__(self):
        return hash(self.parent / self.name)
    def __eq__(self, other):
        return self is other or self.parent / self.name == (Path(other) if isinstance(other, _PinLeaf) else other)
    def __getattr__(self, name):
        return getattr(self.parent / self.name, name)


class _PinSources(UserDict):
    """路径仍是原键，代次六元组和摘要一起存放，按需还原当前一项。"""
    def __getitem__(self, key):
        return marshal.loads(self.data[key], allow_code=False)
    def __setitem__(self, key, value):
        self.data[key] = marshal.dumps(value, 2)


def _pin_item_hash(kind: int, raw: bytes) -> int:
    return int.from_bytes(hashlib.sha256(bytes((kind,)) + raw).digest(), "big")


class _ThreadPins:
    """各跨页线程目录共用一份按代次隔离的临时索引，支持单页失效重扫与增量摘要，旧发布仍读原代次。"""
    def __init__(self):
        self.retired, self.gen, self.digest, self.pages, self.slots = False, 1, 0, {}, {}
        self.db = sqlite3.connect("", autocommit=True, check_same_thread=False)
        weakref.finalize(self, self.db.close)
        self.db.execute("CREATE TABLE pins(kind INTEGER,value BLOB,born INTEGER,retired INTEGER,PRIMARY KEY(kind,value,born)) WITHOUT ROWID")
        self.db.execute("CREATE INDEX pins_born ON pins(born)")
    def retire_born(self, born):
        gone = self.db.execute("SELECT kind,value FROM pins WHERE born=? AND kind<2 AND retired=?", (born, 1 << 62)).fetchall()
        self.gen += 1
        self.db.execute("UPDATE pins SET retired=? WHERE born=? AND retired>?", (self.gen, born, self.gen))
        self.digest = (self.digest - sum(_pin_item_hash(k, raw) for k, raw in gone if not self.has(k, raw, 1 << 62))) % (1 << 256)
    def has(self, kind, raw, pub):
        return bool(self.db.execute("SELECT 1 FROM pins WHERE kind=? AND value=? AND born<? AND retired>=? LIMIT 1", (kind, raw, pub, pub)).fetchone())
    def put(self, pins):
        self.gen += 1
        born = self.gen
        for batch in batched(((k, v.encode("utf-8", "surrogatepass"), born, 1 << 62) for k, s in enumerate((pins.ids, pins.paths.values, pins.paths.ancestors)) for v in s), RETENTION_SCAN_SLICE_ENTRIES):
            self.digest = (self.digest + sum(_pin_item_hash(k, raw) for k, raw, _, _ in batch if k < 2 and not self.has(k, raw, 1 << 62))) % (1 << 256)
            self.db.executemany("INSERT OR IGNORE INTO pins VALUES(?,?,?,?)", batch)
            yield 0
        return born


class _PinUnion(Set):
    """其他来源仍在原集合里。查询直接走单表主键前缀，并集、判空、计数与枚举均不展开全表。"""
    _from_iterable = staticmethod(set)
    def __init__(self, local, table, kind, pub, extra=()):
        self.local, self.table, self.kind, self.pub, self.extra = local, table, kind, pub, extra
    def __or__(self, other):
        return _PinUnion(self.local, self.table, self.kind, self.pub, (*self.extra, other)) if isinstance(other, Set) else NotImplemented
    __ror__ = __or__
    def __contains__(self, value):
        return value in self.local or any(value in s for s in self.extra) or (self.table is not None and isinstance(value, str) and self.table.has(self.kind, value.encode("utf-8", "surrogatepass"), self.pub))
    def __iter__(self):
        seen = set(self.local).union(*self.extra)
        yield from seen
        for raw, in (self.table.db.execute("SELECT DISTINCT value FROM pins WHERE kind=? AND born<? AND retired>=?", (self.kind, self.pub, self.pub)) if self.table is not None else ()):
            if (value := raw.decode("utf-8", "surrogatepass")) not in seen:
                yield value
    def __len__(self):
        base = self.table.db.execute("SELECT count(DISTINCT value) FROM pins WHERE kind=? AND born<? AND retired>=?", (self.kind, self.pub, self.pub)).fetchone()[0] if self.table is not None else 0
        return base + sum(1 for v in set(self.local).union(*self.extra) if self.table is None or not (isinstance(v, str) and self.table.has(self.kind, v.encode("utf-8", "surrogatepass"), self.pub)))
    def __bool__(self):
        return bool(self.local) or any(map(bool, self.extra)) or (self.table is not None and bool(self.table.db.execute("SELECT 1 FROM pins WHERE kind=? AND born<? AND retired>=? LIMIT 1", (self.kind, self.pub, self.pub)).fetchone()))


class _PinIds(Set):
    """按集合原有的哈希分桶，桶内保留完整 UTF-8。FF 不会出现在编码内，故匹配两端不会误中子串。"""
    _from_iterable = staticmethod(set)
    def __init__(self, size):
        self.buckets = [b"\xff"] * max(1, size)
        self.count = 0
    def __or__(self, other):
        return _PinUnion(self, None, 0, 0, (other,)) if isinstance(other, Set) else NotImplemented
    __ror__ = __or__
    def __len__(self):
        return self.count
    def __iter__(self):
        return (raw.decode("utf-8", "surrogatepass") for bucket in self.buckets for raw in bucket.split(b"\xff")[1:-1])
    def __contains__(self, value):
        return isinstance(value, str) and (b"\xff" + value.encode("utf-8", "surrogatepass") + b"\xff"
                                          in self.buckets[hash(value) % len(self.buckets)])
    def update(self, values):
        for value in values:
            if value not in self:
                self.buckets[hash(value) % len(self.buckets)] += value.encode("utf-8", "surrogatepass") + b"\xff"
                self.count += 1


def _merge_pins(home, contributions):
    contributions = tuple(contributions)
    size = sum(len(c) if isinstance(c, bytes) else len(c.ids) for c in contributions)
    pins = _RetentionPins(home, ids=_PinIds(size // 512))
    for item in contributions:
        ids, paths = marshal.loads(zlib.decompress(item), allow_code=False) if isinstance(item, bytes) else (item.ids, item.paths)
        pins.paths.update(paths)
        pins.ids.update(ids)
    return pins


@dataclass(frozen=True, slots=True)
class _CandidateNodeProof:
    """一轮完整回收在 observed_at 时刻证明的可达集合；reachable 是按分片按需读回的已提交日志视图。"""
    observed_at: float
    file_clock_ns: int
    reachable: candidate_node_maintenance.ShardedMarks | None
    epoch: str = ""
    marked: int = 0
    digest: str = ""


@dataclass(slots=True)
class _CandidateNodeMark:
    """一个回收周期：标记集合覆盖周期内并入的每个头，清扫只在当前头已并入且前沿为空时进行。

    merged 表示周期内并入过不止一个头；只见过一个头的周期，其集合正是当前树，完成后可原样续用。
    marks 是已提交标记的分片视图（含本片尚未落盘的 fresh 标记）；淘汰或重启后只按需读回用到的分片。
    """
    records: tuple
    epoch: str
    head: list | None = None
    merged: bool = False
    pending: list = field(default_factory=list)
    queued: set[str] = field(default_factory=set)
    fresh: list = field(default_factory=list)
    marked: int = 0
    previous: _CandidateNodeProof | None = None
    root_page: dict = field(default_factory=dict)
    shard_prefix: str = ""
    shard_page: dict = field(default_factory=dict)
    committed: tuple | None = None
    marks: Any = None

    def __post_init__(self):
        if self.marks is None:
            self.marks = candidate_node_maintenance.ShardedMarks(self.epoch)


def _candidate_page_capacity(budget):
    return min(RETENTION_SCAN_SLICE_ENTRIES, budget.max_entries - budget.entries)


def _load_candidate_page(directory, page, budget, *, extend=False):
    """用原生目录续点读取一页，未处理的名字保存在当前切片状态。"""
    names = page.setdefault("names", [])
    if type(names) is not list or len(names) > RETENTION_SCAN_SLICE_ENTRIES or any(type(name) is not str for name in names):
        raise ValueError("candidate scan cursor names must be a bounded list of strings")
    limit = _candidate_page_capacity(budget) - len(names)
    if (not names or extend) and limit > 0 and not page.get("complete") and not budget.exhausted():
        checkpoint = page.get("checkpoint", {})
        if not isinstance(checkpoint, dict):
            raise ValueError("candidate directory checkpoint must be an object")
        additional, checkpoint, complete = directory_page(
            directory.parent, (directory.name,), checkpoint, limit, require_dir_fd=False,
        )
        additional.reverse()
        names = additional + names
        page.pop("membership", None)
        page.update(names=names, checkpoint=checkpoint, complete=complete)
        if not names:
            budget.charge(entries=max(1, checkpoint.get("last_scanned", 0)))
    return names


def _candidate_page(directory, page, budget):
    names = _load_candidate_page(directory, page, budget)
    while names and not budget.exhausted():
        budget.charge(entries=1)
        yield names.pop()


def _candidate_page_done(page):
    return page.get("complete") and not page.get("names")


def _move_legacy_candidate_node(directory, name, budget):
    shard = immutable_node_path(directory, name)
    with _Directory(directory) as source:
        try:
            info = source.stamp(name)
        except FileNotFoundError:
            return False
        if not _regular(info):
            raise OSError("candidate node must be a single-link regular file")
        prepare_candidate_node_shards(directory, (shard,))
        with _Directory(shard.parent) as target:
            try:
                other = target.stamp(name)
            except FileNotFoundError:
                source.rename(name, target, name)
                if target.fd is not None:
                    os.fsync(target.fd)
            else:
                if not _regular(other) or info.st_size != other.st_size:
                    raise OSError("candidate shard and legacy file have different metadata")
                if info.st_size * 2 > budget.max_bytes:
                    raise OSError("candidate duplicate exceeds the retention scan byte budget")
                if info.st_size * 2 > budget.max_bytes - budget.size:
                    return None
                raw = read_bytes_beneath(directory, (name,), max_bytes=info.st_size)
                duplicate = read_bytes_beneath(directory, (shard.parent.name, name), max_bytes=info.st_size)
                budget.charge(size=info.st_size * 2)
                if raw is None or raw != duplicate or hashlib.sha256(raw).hexdigest() != name[:-5]:
                    raise OSError("candidate shard and legacy file have different content or an invalid digest")
                source.unlink(name)
        if source.fd is not None:
            os.fsync(source.fd)
    return True


def _candidate_authority(home, path, directory):
    with _Directory(directory) as source:
        if source.fd is not None:
            records = os.fstat(source.fd)
        else:
            records = source.path.lstat()
        try:
            head = path.lstat()
        except FileNotFoundError:
            head = None
        if head is not None and not _regular(head):
            raise OSError("candidate head must be a single-link regular file")
    transaction_dir = Path(home.owner_memory_curator_dir) / "transactions"
    try:
        with _Directory(transaction_dir) as transactions, closing(transactions.names()) as names:
            # 存有恢复材料时整代保护。持锁的事务不可能与扫描同进，相同锁也保护恢复前像。
            if next(names, None) is not None:
                return None
            txn = os.fstat(transactions.fd) if transactions.fd is not None else transaction_dir.lstat()
    except FileNotFoundError:
        txn = None
    generation = ((records.st_dev, records.st_ino), *(
        _file_identity(info) if info is not None else None for info in (head, txn)
    ))
    # 头或恢复目录被移除也是引用变更，用真实父目录时钟作保守上界。
    memory = path.parent.lstat()
    if txn is None:
        try:
            txn = transaction_dir.parent.lstat()
        except FileNotFoundError:
            txn = memory
    changed_ns = max(max(info.st_ctime_ns, info.st_mtime_ns) for info in (head or memory, txn))
    return generation, changed_ns


def _remember_candidate_mark(path, mark):
    with _PIN_BUILDS_LOCK:
        _CANDIDATE_NODE_MARKS[path] = mark
        _CANDIDATE_NODE_MARKS.move_to_end(path)
        while len(_CANDIDATE_NODE_MARKS) > _pin_capacity():
            _CANDIDATE_NODE_MARKS.popitem(last=False)


def _push_candidate_reference(mark, reference):
    """前沿只收未标记、未排队的节点；引用形状按读取时的同一规则先核对，保证可无损写入游标。"""
    ref = reference["ref"]
    name = ref["ref"]
    if name in mark.queued or (isinstance(name, str) and name in mark.marks.shards.get(name[:2], ())):
        return
    if (not isinstance(name, str) or not candidate_node_name(name) or name != f"{ref['sha256']}.json"
            or type(ref["byte_length"]) is not int):
        raise OSError("immutable index reference is invalid")
    mark.pending.append(reference)
    mark.queued.add(name)


def _pending_reference(text):
    digest, separator, size = text.partition(":") if isinstance(text, str) else ("", "", "")
    if (not separator or not candidate_node_name(digest + ".json")
            or not (size.isascii() and size.isdigit()) or int(size) <= 0):
        raise ValueError("candidate scan cursor frontier is invalid")
    return {"ref": {"sha256": digest, "byte_length": int(size), "ref": digest + ".json"}, "maximum": None}


def _candidate_mark_cursor(mark):
    """游标快照只含已追加到日志的标记；前沿与清扫位置和该前缀一一对应。"""
    state = {
        "epoch": mark.epoch, "records": list(mark.records), "head": mark.head, "merged": mark.merged,
        "marked": mark.marked, "digest": mark.marks.digest,
        "pending": [f"{reference['ref']['sha256']}:{reference['ref']['byte_length']}" for reference in mark.pending],
        "root_page": deepcopy(mark.root_page), "shard_prefix": mark.shard_prefix, "shard_page": deepcopy(mark.shard_page),
    }
    proof = mark.previous
    return state, None if proof is None else {
        "epoch": proof.epoch, "marked": proof.marked, "digest": proof.digest,
        "observed_at": proof.observed_at, "file_clock_ns": proof.file_clock_ns,
    }


def _resume_candidate_proof(entry):
    if not isinstance(entry, dict):
        return None
    epoch, marked, digest = entry.get("epoch"), entry.get("marked"), entry.get("digest")
    observed, clock = entry.get("observed_at"), entry.get("file_clock_ns")
    if not (candidate_node_maintenance.valid_epoch(epoch) and type(marked) is int and marked >= 0
            and candidate_node_maintenance.valid_digest(digest) and type(observed) in (int, float)
            and math.isfinite(observed) and type(clock) is int and clock >= 0):
        return None
    return _CandidateNodeProof(float(observed), clock, candidate_node_maintenance.ShardedMarks(epoch, digest),
                               epoch, marked, digest)


def _resume_candidate_mark(entry, proof, records):
    """只采用形状完整、属于当前记录目录的已提交快照；其余从当前头重新标记，旧证明仅在同一目录时保留。"""
    if not isinstance(entry, dict) or entry.get("records") != list(records):
        return _CandidateNodeMark(records, secrets.token_hex(16))
    previous = _resume_candidate_proof(proof)
    fresh = _CandidateNodeMark(records, secrets.token_hex(16), previous=previous)
    epoch, marked, digest, head = entry.get("epoch"), entry.get("marked"), entry.get("digest"), entry.get("head")
    prefix, pending, merged = entry.get("shard_prefix"), entry.get("pending"), entry.get("merged")
    if not (candidate_node_maintenance.valid_epoch(epoch) and type(marked) is int and marked >= 0
            and candidate_node_maintenance.valid_digest(digest)
            and (head is None or (type(head) is list and head and all(type(value) is int for value in head)))
            and type(merged) is bool and type(pending) is list and isinstance(entry.get("root_page"), dict)
            and isinstance(entry.get("shard_page"), dict) and type(prefix) is str
            and (prefix == "" or (len(prefix) == 2 and all(ch in "0123456789abcdef" for ch in prefix)))):
        return fresh
    try:
        references = [_pending_reference(text) for text in pending]
    except ValueError:
        return fresh
    mark = _CandidateNodeMark(records, epoch, head=head, merged=merged, pending=references, marked=marked,
                              previous=previous, root_page=deepcopy(entry["root_page"]), shard_prefix=prefix,
                              shard_page=deepcopy(entry["shard_page"]),
                              marks=candidate_node_maintenance.ShardedMarks(epoch, digest))
    mark.queued = {reference["ref"]["ref"] for reference in references}
    return mark


def _candidate_mark(path, generation, progress):
    """优先续用与已提交游标一致的驻留状态；淘汰或重启后从游标重建分片视图，分片在用到时才读回核对。"""
    records = generation[0]
    committed = (progress.get("mark"), progress.get("proof"))
    with _PIN_BUILDS_LOCK:
        mark = _CANDIDATE_NODE_MARKS.get(path)
        if mark is not None and (mark.records != records or mark.committed != committed):
            mark = None
    if mark is None:
        mark = _resume_candidate_mark(committed[0], committed[1], records)
        mark.committed = deepcopy(committed)
    _remember_candidate_mark(path, mark)
    return mark


def _incorporate_candidate_head(path, generation, mark):
    """新头只并入当前周期的前沿，已标记子树保持有效；返回 False 表示头是旧 JSONL 格式。"""
    head = list(generation[1]) if generation[1] is not None else None
    if mark.head == head:
        return True
    header = read_manifest(path)
    if header is None and generation[1] is not None:
        # 旧 JSONL 可继续读。只有明确的索引清单或确认证明不存在的头可授权扫除节点。
        return False
    if header is not None and header["root"] is not None:
        _push_candidate_reference(mark, header["root"])
    if mark.shard_prefix and mark.shard_page.get("names") and "membership" not in mark.shard_page:
        # 两拍间正常发布实测当前分片新增 1 个名字，继续旧 native 尾部读到 0；未证明队列从分片头重列。
        mark.shard_page.clear()
    mark.merged = mark.merged or mark.head is not None
    mark.head = head
    return True


def _mark_candidate_references(home, index, mark, budget):
    """每个引用先读回其分片再判重；分片读不下本片剩余字节时停在原引用，下一片片首必定读回。"""
    while mark.pending and not budget.exhausted():
        reference = mark.pending[-1]
        name, size = reference["ref"]["ref"], reference["ref"]["byte_length"]
        if not mark.marks.ensure(home, name[:2], budget):
            return
        marked = mark.marks.shards[name[:2]]
        if name in marked:
            budget.charge(entries=1)
            mark.pending.pop()
            mark.queued.discard(name)
            continue
        if type(size) is not int or not 0 < size <= budget.max_bytes:
            raise ValueError("candidate node reference length exceeds the retention scan budget")
        if size > budget.max_bytes - budget.size:
            return
        node = index._load(reference)
        budget.charge(entries=1, size=size)
        mark.pending.pop()
        mark.queued.discard(name)
        marked.add(name)
        mark.fresh.append(name)
        for child in candidate_node_children(node):
            _push_candidate_reference(mark, child)


def _replacement_candidate_mark(mark):
    # 日志缺失、截短或摘要不符：只丢弃本周期进度，不能用不完整集合授权删除；旧证明照常保留。
    replacement = _CandidateNodeMark(mark.records, secrets.token_hex(16), previous=mark.previous)
    replacement.committed = mark.committed
    return replacement


def _commit_candidate_mark(home, path, mark, progress, errors):
    """先把本片新标记按分片追加，再写出内容寻址的分片索引，最后把对应快照放进游标；任一写入失败时游标保持上次已提交状态。"""
    if mark.fresh:
        grouped = {}
        for name in mark.fresh:
            grouped.setdefault(name[:2], []).append(name)
        marks = mark.marks
        appends = {shard: (marks.index[int(shard, 16)][0], candidate_node_maintenance.encode_marks(names))
                   for shard, names in grouped.items()}
        try:
            missing = candidate_node_maintenance.append_marks(home, mark.epoch, appends)
            if not missing:
                index, hashers = list(marks.index), {}
                for shard, (count, payload) in appends.items():
                    hasher = hashers[shard] = marks.hashers[shard].copy()
                    hasher.update(payload)
                    index[int(shard, 16)] = (count + len(grouped[shard]), hasher.digest())
                digest = candidate_node_maintenance.write_index(home, mark.epoch, index)
        except OSError as exc:
            errors.append(_candidate_node_issue("保存检查点", candidate_node_maintenance.workspace(home), exc))
            _remember_candidate_mark(path, mark)
            return
        if missing:
            # 已提交前缀被移除：内存集合仍正确但无法再续写，改从当前头开始新周期。
            mark = _replacement_candidate_mark(mark)
        else:
            marks.index, marks.digest = index, digest
            marks.hashers.update(hashers)
            mark.marked += len(mark.fresh)
            mark.fresh.clear()
    mark.committed = _candidate_mark_cursor(mark)
    progress["mark"], proof = deepcopy(mark.committed)
    if proof is None:
        progress.pop("proof", None)
    else:
        progress["proof"] = proof
    _remember_candidate_mark(path, mark)


def _candidate_page_membership(home, mark, shard, page, names, now, budget):
    """Bind both membership lookups to the head, generations, shard and exact queued names."""
    prior = mark.previous
    earlier = (prior.reachable
               if prior is not None and prior.observed_at <= now - _CANDIDATE_NODE_GRACE_SECONDS else None)
    generation = [mark.head, mark.epoch, mark.marks.digest, shard,
                  None if earlier is None else [earlier.epoch, earlier.digest]]
    state = page.get("membership")
    if (not isinstance(state, dict) or state.get("generation") != generation
            or not names.issubset(state.get("names", ()))):
        state = page["membership"] = {"generation": generation, "names": sorted(names), "current": {}, "previous": {}}
    # Retain the original sample on retries, even after part of the directory page was swept.
    sample = set(state["names"])
    current = mark.marks.membership(home, shard, sample, budget, state["current"])
    if current is None:
        return None
    previous = None
    if earlier is not None:
        try:
            if [earlier.epoch, earlier.digest] == generation[1:3]:
                previous = current
            else:
                previous = earlier.membership(home, shard, sample, budget, state["previous"])
            if previous is None:
                return None
        except candidate_node_maintenance.MarkCheckpointUnavailable:
            mark.previous = None
    return current, previous


def _retire_candidate_checkpoints(home, path, progress, budget, errors):
    """保留已提交游标与驻留状态引用的周期分片及其索引，其余是被取代的周期或未发表的尝试。"""
    keep = set()
    for key in ("mark", "proof"):
        item = progress.get(key)
        if isinstance(item, dict) and isinstance(item.get("epoch"), str):
            keep.update((item["epoch"], f"{item['epoch']}.{item.get('digest')}"))
    with _PIN_BUILDS_LOCK:
        resident = _CANDIDATE_NODE_MARKS.get(path)
    if resident is not None:
        keep.update((resident.epoch, f"{resident.epoch}.{resident.marks.digest}"))
        if resident.previous is not None:
            keep.update((resident.previous.epoch, f"{resident.previous.epoch}.{resident.previous.digest}"))
    try:
        candidate_node_maintenance.retire_marks(home, keep, budget)
    except OSError as exc:
        errors.append(_candidate_node_issue("清理检查点", candidate_node_maintenance.workspace(home), exc))


def _sweep_candidate_node(directory, name, mark, membership, now, authority_ns):
    current, previous = membership
    if name in current:
        return False
    with _Directory(directory) as source:
        try:
            info = source.stamp(name)
        except FileNotFoundError:
            return False
        if not _regular(info):
            raise OSError("unreferenced candidate node must be a single-link regular file")
        file_ns = max(info.st_mtime_ns, info.st_ctime_ns)
        cutoff = now - _CANDIDATE_NODE_GRACE_SECONDS
        proof = mark.previous
        # 较新的无关清单不会重置旧孤儿的宽限。重新采用的节点必经新写或更新时间。
        old_enough = max(file_ns, authority_ns) / 1e9 <= cutoff or (
            previous is not None and name not in previous and file_ns < proof.file_clock_ns
        )
        if not old_enough:
            return False
        source.unlink(name)
        if source.fd is not None:
            os.fsync(source.fd)
    return True


def _candidate_node_issue(stage, path, exc):
    reason = redact_sensitive_text(str(exc))
    return MemoryRetentionError(
        "MEMORY_RETENTION_SCAN_UNREADABLE", str(path),
        f"候选索引{stage}失败（{type(exc).__name__}：{reason}）。本次可能已处理前序条目。"
        "请检查此路径及清单引用，修复后重新运行保留维护。",
    )


def _sweep_candidate_nodes(home, directory, mark, budget, now, authority_ns, progress, errors):
    while not budget.exhausted():
        prefix = mark.shard_prefix
        current = directory / prefix
        page = mark.shard_page if prefix else mark.root_page
        new_shard = bool(prefix) and not page
        available = _candidate_page_capacity(budget)
        try:
            # 只补尚未做成员证明的队列；已开的证明始终绑定原来的准确样本。
            names = _load_candidate_page(current, page, budget, extend=bool(prefix) and "membership" not in page)
        except OSError as exc:
            if not prefix:
                raise
            errors.append(_candidate_node_issue("枚举", current, exc))
            page.update(names=[], complete=True)
            names = []
        if (new_shard and not page.get("complete") and names
                and len(names) == available < min(RETENTION_SCAN_SLICE_ENTRIES, budget.max_entries)):
            # 128 条实测尾页只容一项时，两片各读同一 .index/.marks；已列的名字留到下一片合成一个样本。
            budget.charge(entries=len(names))
            return False
        membership = None
        if prefix:
            sample = {name for name in names if name.startswith(prefix) and candidate_node_name(name)}
            if sample:
                membership = _candidate_page_membership(home, mark, prefix, page, sample, now, budget)
                if membership is None:
                    return False
        while names and not budget.exhausted():
            name = names[-1]
            if candidate_node_name(name) and name.startswith(prefix):
                if not prefix:
                    membership = _candidate_page_membership(home, mark, name[:2], page, {name}, now, budget)
                    if membership is None or budget.exhausted():
                        return False
                try:
                    progress["removed"] += _sweep_candidate_node(current, name, mark, membership, now, authority_ns)
                except OSError as exc:
                    errors.append(_candidate_node_issue("回收", current / name, exc))
            names.pop()
            budget.charge(entries=1)
            if not prefix and len(name) == 2 and all(ch in "0123456789abcdef" for ch in name):
                mark.shard_prefix = name
                break
        if prefix and _candidate_page_done(page):
            mark.shard_prefix = ""
            mark.shard_page = {}
        elif not mark.shard_prefix and _candidate_page_done(page):
            return True
    return False


def _advance_candidate_nodes(home, path, directory, now, budget, progress, errors):
    authority = _candidate_authority(home, path, directory)
    if authority is None:
        progress["status"] = "transaction_pending"
        return False
    generation, changed_ns = authority
    _retire_candidate_checkpoints(home, path, progress, budget, errors)
    migration = progress["migration"]
    while not budget.exhausted() and not _candidate_page_done(migration):
        with closing(_candidate_page(directory, migration, budget)) as names:
            for name in names:
                if candidate_node_name(name):
                    try:
                        moved = _move_legacy_candidate_node(directory, name, budget)
                    except OSError as exc:
                        errors.append(_candidate_node_issue("迁移", directory / name, exc))
                        continue
                    if moved is None:
                        migration["names"].append(name)
                        return True
                    progress["migrated"] += moved
    if budget.exhausted():
        return True
    mark = _candidate_mark(path, generation, progress)
    if not _incorporate_candidate_head(path, generation, mark):
        progress["status"] = "legacy_head"
        return False
    index = ImmutableJsonIndex(path.parent, (directory.name,))
    try:
        _mark_candidate_references(home, index, mark, budget)
        # 删除前当前头必须已并入且前沿为空；同一提交锁保证本片内头不会再变。
        swept = not mark.pending and _sweep_candidate_nodes(
            home, directory, mark, budget, now, changed_ns, progress, errors)
    except candidate_node_maintenance.MarkCheckpointUnavailable:
        mark = _replacement_candidate_mark(mark)
        swept = False
    if not swept:
        _commit_candidate_mark(home, path, mark, progress, errors)
        return True
    _commit_candidate_mark(home, path, mark, progress, errors)
    if mark.fresh:
        return True  # 本周期标记尚未落盘，完成前先在下一片重试追加。
    if mark.previous is None or now - mark.previous.observed_at >= _CANDIDATE_NODE_GRACE_SECONDS:
        # 证明的文件时钟取本片权威变更时间（文件系统时钟）：其后的重新采用必然不早于它。
        # 集合取冻结副本：续用的周期以后并入新头时不能改变证明时刻的集合。
        mark.previous = _CandidateNodeProof(now, changed_ns, mark.marks.frozen(), mark.epoch, mark.marked,
                                            mark.marks.digest)
    if mark.merged:
        # 并集含被取代的旧节点，下一周期须从当前头重新标记，它们才能被回收。
        following = _CandidateNodeMark(mark.records, secrets.token_hex(16), previous=mark.previous)
    else:
        # 只见过一个头：集合正是当前树，续用同一周期与日志，下一轮只需从头清扫。
        following = mark
        following.root_page, following.shard_prefix, following.shard_page = {}, "", {}
    _commit_candidate_mark(home, path, following, progress, errors)
    return False


def _candidate_node_progress(previous):
    if (isinstance(previous, dict) and previous.get("status") == "partial"
            and isinstance(previous.get("migration"), dict)
            and all(type(previous.get(key)) is int and previous[key] >= 0 for key in ("migrated", "removed"))):
        return deepcopy(previous)
    progress = {"status": "partial", "migration": {}, "migrated": 0, "removed": 0}
    # 回收周期与证明跨越迁移轮次、事务暂停和单片错误；只有记录目录身份变化才作废。
    if isinstance(previous, dict):
        progress.update({key: deepcopy(previous[key]) for key in ("mark", "proof") if key in previous})
    return progress


def _candidate_io_retryable(exc):
    return exc.errno in {
        errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.EIO, errno.EMFILE, errno.ENFILE,
        errno.ENOENT, errno.ENOSPC, errno.ETIMEDOUT, getattr(errno, "EDQUOT", -1), getattr(errno, "ESTALE", -1),
    }


def advance_candidate_node_maintenance(home, *, now, config, scan_cursor):
    """同一候选提交锁内运行一片迁移、标记及回收；游标走已有保留状态文件，标记检查点只是其可丢弃附件。"""
    path = Path(home.owner_memory_candidates_jsonl)
    directory = candidate_records_directory(path)
    cursor = dict(scan_cursor)
    previous = cursor.get(_CANDIDATE_NODES_CURSOR_KEY)
    progress = _candidate_node_progress(previous)
    errors = []
    budget = RetentionScanBudget.default(config)
    try:
        directory.lstat()
    except FileNotFoundError:
        with _PIN_BUILDS_LOCK:
            _CANDIDATE_NODE_MARKS.pop(path, None)
        cursor.pop(_CANDIDATE_NODES_CURSOR_KEY, None)
        try:
            pending = candidate_node_maintenance.retire_marks(home, (), budget)
        except OSError as exc:
            retry = _candidate_io_retryable(exc)
            cursor[_CANDIDATE_NODES_CURSOR_KEY] = {"status": "cleanup" if retry else "incomplete"}
            return cursor, retry, (_candidate_node_issue("清理检查点", candidate_node_maintenance.workspace(home), exc),)
        if pending:
            cursor[_CANDIDATE_NODES_CURSOR_KEY] = {"status": "cleanup"}
        return cursor, pending, ()
    except OSError as exc:
        retry = _candidate_io_retryable(exc)
        if not retry:
            progress["status"] = "incomplete"
        cursor[_CANDIDATE_NODES_CURSOR_KEY] = progress
        return cursor, retry, (_candidate_node_issue("检查目录", directory, exc),)
    try:
        with locked_json_path(path, blocking=False):
            partial = _advance_candidate_nodes(home, path, directory, now.timestamp(), budget, progress, errors)
    except BlockingIOError:
        partial = True
    except (CandidateStoreCorruptError, OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        with _PIN_BUILDS_LOCK:
            _CANDIDATE_NODE_MARKS.pop(path, None)
        errors.append(_candidate_node_issue("标记或续扫", directory, exc))
        partial = isinstance(exc, OSError) and _candidate_io_retryable(exc)
        if partial:
            # 未确认的本片计量不发表，复用上一持久化检查点重验已写入的物理事实。
            progress = _candidate_node_progress(previous)
        else:
            progress["status"] = "incomplete"
    if not partial:
        with _PIN_BUILDS_LOCK:
            _CANDIDATE_NODE_MARKS.pop(path, None)
        progress.pop("migration", None)
        if progress["status"] == "partial":
            progress["status"] = "complete"
    cursor[_CANDIDATE_NODES_CURSOR_KEY] = progress
    return cursor, partial, tuple(errors)


# LLM: plan纯读取；预算覆盖引用投影与会话/快照发现，输入游标深复制，错误及策略指纹门保持。
# 函数用途: 规划临时数据与完整会话的安全回收，可显式分片并返回续点。
def build_retention_plan(
    *,
    home: object,
    candidates: CandidateService,
    conversation_roots: tuple[Path, ...] = (),
    now: datetime | None = None,
    scan_budget: RetentionScanBudget | None = None,
    scan_cursor: dict | None = None,
    config: object | None = None,
    checkpoint_pin_changes: bool = True,
) -> MemoryRetentionReport:
    # 只有显式带预算和续点的扫描才可在来源变化处额外交回控制；普通计划只受原预算限制。
    checkpoint = checkpoint_pin_changes and scan_budget is not None and scan_cursor is not None
    if scan_budget is None:
        scan_budget = RetentionScanBudget.default(config)
        # 普通dry-run也沿同一有界主链路；未提供游标时仅借用同owner活跃投影的私有续点。
        if scan_cursor is None:
            with _PIN_BUILDS_LOCK:
                resident = _PIN_BUILDS.get(Path(home.owner_home_dir))
                execution = _EXECUTION_PLANS.get(Path(home.owner_home_dir))
                scan_cursor = deepcopy(execution[1].scan_cursor if execution is not None else
                                       resident.context.scan_cursor if resident is not None else {})
    remaining = max(0.0, scan_budget.deadline - retention_scan_budget.time.monotonic()) if scan_budget is not None else None
    current = normalize_utc_now(now)
    policy_path = Path(home.owner_retention_json)
    policy, policy_error = _load_policy(policy_path)
    fingerprint = file_fingerprint(policy_path)
    if not valid_fingerprint(fingerprint) and policy_error is None:
        policy_error = _state_error("MEMORY_RETENTION_POLICY_UNREADABLE", policy_path)
    if policy_error is not None or policy is None:
        return MemoryRetentionReport(
            applied=False,
            actions=(),
            errors=((policy_error,) if policy_error is not None else ()),
            policy_fingerprint=fingerprint,
        )
    if policy.legal_hold:
        return MemoryRetentionReport(
            applied=False,
            actions=(),
            legal_hold=True,
            policy_fingerprint=fingerprint,
        )
    roots = tuple(dict.fromkeys((*(Path(root).expanduser().absolute() for root in conversation_roots),
                                 Path(home.owner_home_dir) / "conversations")))
    if any(root == Path(root.anchor) for root in roots):
        return MemoryRetentionReport(applied=False, actions=(), policy_fingerprint=fingerprint,
                                     errors=(_pin_source_error(ValueError("unsafe conversation root")),))
    context = _RetentionScanContext(
        home=home,
        candidates=candidates,
        policy=policy,
        conversation_roots=roots,
        now=current,
        scan_budget=scan_budget,
        scan_cursor=deepcopy(scan_cursor) if scan_budget is not None and isinstance(scan_cursor, dict) else {},
        config=config,
        checkpoint_pin_changes=checkpoint,
    )
    context.policy_fingerprint = fingerprint
    context.requested_roots = tuple(dict.fromkeys((*(Path(root).absolute() for root in conversation_roots),
                                                   Path(home.owner_home_dir) / "conversations")))
    # 策略、根发现和游标准备属于固定前奏；只给实际条目扫描保留调用入口剩余的时间，不重置条目/字节账。
    if scan_budget is not None:
        scan_budget.deadline = retention_scan_budget.time.monotonic() + remaining
    from ..user_space import kept_files

    with kept_files.readonly_probe_scope(Path(home.owner_home_dir)):
        actions = _validated_actions(_collect_retention_actions(context), context.errors)
    unique = {action.action_id: action for action in actions}
    ordered = tuple(sorted(unique.values(), key=lambda item: (item.category, str(item.path))))
    repairs = tuple(context.workspace_repairs)
    context.workspace_repairs.clear()
    return MemoryRetentionReport(
        applied=False,
        actions=ordered,
        errors=tuple(context.errors),
        policy_fingerprint=fingerprint,
        scan_partial=context.scan_partial,
        scan_cursor=context.scan_cursor,
        uncurated_threads=context.uncurated_threads,
        held_conversations=dict(context.held_conversations),
        workspace_repairs=repairs,
        curator_switch=context.curator_facts[0] if context.curator_facts is not None else None,
    )


# LLM: 同次上下文共享策略、错误及可选预算；游标属于本次私有副本，scanner永不落盘。
# 类用途: 汇总一次只读 retention 计划所需的 owner、策略、会话根和扫描时间。
@dataclass
class _RetentionScanContext:
    home: object
    candidates: CandidateService
    policy: MemoryRetentionPolicy
    conversation_roots: tuple[Path, ...]
    now: datetime
    errors: list[MemoryRetentionError] = field(default_factory=list)
    scan_budget: RetentionScanBudget | None = None
    scan_cursor: dict = field(default_factory=dict)
    scan_partial: bool = False
    config: object = None
    discovery_context: object = None
    discovery_actions: list = field(default_factory=list)
    workspace_repairs: dict[tuple[Path, str, str], None] = field(default_factory=dict)
    pin_projection: object = None
    requested_roots: tuple[Path, ...] | None = None
    policy_fingerprint: str = ""
    checkpoint_pin_changes: bool = False
    # 过期会话是否已被后台整理读完的判定材料（提取是否开启、逐会话游标、排除名单），首次用到时读一次，本轮共用。
    curator_facts: tuple | None = None
    curator_pins: _RetentionPins | None = None
    retry_scan_path: Path | None = None
    # 本轮过期但整理游标之后仍有可学习消息（或读不完/读不出）的会话数，进报告 uncurated_threads。
    uncurated_threads: int = 0
    held_conversations: Counter = field(default_factory=Counter)
    # 只读打开的会话库，按会话根缓存，供探查整理游标之后的消息。
    conversation_stores: dict = field(default_factory=dict)
    discovered_threads: int = 0

    # LLM: 法律保留任务 ID 从已解析策略转成统一集合，供所有扫描器按精确身份复用。
    # 函数用途: 返回禁止清理的任务编号集合。
    @property
    def held_task_ids(self) -> frozenset[str]:
        return frozenset(self.policy.legal_hold_task_ids)


# LLM: 先完成可续引用构建/复核，再执行发现；预算暂停不生成删除动作，执行端仍按原严格来源复核。
# 函数用途: 按任务保护关系组合会话、候选、运行记录、回收站与过期快照/工具清单的清理动作。
def _collect_retention_actions(context: _RetentionScanContext) -> list[MemoryRetentionAction]:
    resumed = _resume_execution_actions(context)
    if resumed is not None:
        return resumed
    protection = None
    pin_errors: list[MemoryRetentionError] = []
    if context.scan_budget is not None:
        # 公开scan_budget仍计量原发现窗口；引用流沿同一配置和截止时间独立续进，不能重置发现计量。
        entries = getattr(context.config, "retention_scan_slice_entries", RETENTION_SCAN_SLICE_ENTRIES)
        size = getattr(context.config, "retention_scan_slice_bytes", RETENTION_SCAN_SLICE_BYTES)
        if type(entries) is not int or entries <= 0 or type(size) is not int or size <= 0:
            raise ValueError("invalid_retention_scan_budget")
        # 显式调用预算也是上界，不能被配置默认128条/8MiB扩大；发现与引用各自保存进度。
        entries = min(entries, context.scan_budget.max_entries)
        size = min(size, context.scan_budget.max_bytes)
        pin_context = replace(context, scan_budget=RetentionScanBudget(entries, size, context.scan_budget.deadline),
                              discovery_context=context, errors=[])
        protection, continuation = _budgeted_pin_projection(pin_context)
        pin_errors = pin_context.errors
        context.scan_partial |= pin_context.scan_partial
        context.pin_projection = pin_context.pin_projection
        if protection is None:
            context.errors.extend(pin_errors)
            return []
        if continuation:
            context.errors.extend(pin_errors)
            discovered = [action for action in context.discovery_actions if _reference_action_allowed(protection, action)]
            # 恢复动作只按完整发布的Curator事实规划；单元未决时整份视图不完整，执行端也不会放行。
            if protection[1] and not _discovery_pending(context.scan_cursor):
                discovered.extend(_curator_restore_actions(protection[0], context.errors))
            return discovered if _finish_pin_cycle(context) else []
    discovered = context.discovery_actions
    if protection is None:
        protection = current_retention_pins(context.home, context.conversation_roots, pin_errors, now=context.now)
    task_actions, selected_task_roots = _task_actions(
        home=context.home,
        policy=context.policy,
        held_task_ids=context.held_task_ids,
        now=context.now,
        errors=context.errors,
        protection=protection,
    )
    actions = list(task_actions)
    actions.extend(_task_tmp_actions(context, selected_task_roots, protection))
    actions.extend(_run_scratch_actions(context, selected_task_roots, protection))
    actions.extend(_protected_runtime_actions(context, selected_task_roots, protection))
    # 保留原类别错误顺序：任务权威错误在前，统一来源错误只发表一次。
    context.errors.extend(pin_errors)
    if protection[1] and (context.pin_projection is None or context.pin_projection.discovery_done):
        actions.extend(_curator_restore_actions(protection[0], context.errors))
    actions.extend(_aged_file_actions(context, selected_task_roots, protection))
    actions.extend(_context_bundle_actions(context) if context.scan_budget is None else discovered)
    actions.extend(
        _trash_actions(
            home=context.home,
            days=context.policy.trash_days,
            now=context.now,
            errors=context.errors,
            conversation_roots=context.conversation_roots,
            protection=protection,
        )
    )
    actions = [action for action in actions if _reference_action_allowed(protection, action)]
    return actions if _finish_pin_cycle(context) else []



def discard_future_execution_plan(owner):
    """回拨后不续办旧时钟授权的删除；没有对应热计划的持久令牌由正常规划入口重新扫描。"""
    with _PIN_BUILDS_LOCK:
        _EXECUTION_PLANS.pop(Path(owner), None)


def _resume_execution_actions(context):
    """执行未开始的原动作先续办；下一片不能用重新规划抹掉其引用核验进度。"""
    owner = Path(context.home.owner_home_dir)
    cursor = context.scan_cursor.get(_EXECUTION_CURSOR_KEY)
    # 候选节点维护自行推进其游标项；保存的执行续点只带旧副本，不能把它回退到更早的检查点。
    candidate_nodes = {key: value for key, value in context.scan_cursor.items() if key == _CANDIDATE_NODES_CURSOR_KEY}
    with _PIN_BUILDS_LOCK:
        pending = _EXECUTION_PLANS.get(owner)
        if pending is not None:
            token, plan, roots, chunk = pending
            current = _CURRENT_PIN_BUILDS.get(owner)
            # 热单元静默前依赖引用的待办不可能通过；丢弃待办让重新规划继续推进不依赖引用的类别。
            if (cursor != token or (current is not None and current.hot_count)
                    or plan.policy_fingerprint != context.policy_fingerprint
                    or roots != context.requested_roots or chunk != getattr(context.config,
                        "memory_reference_pin_chunk_bytes", reference_pins._PIN_SOURCE_CHUNK_BYTES)):
                _EXECUTION_PLANS.pop(owner)
                pending = None
            else:
                _EXECUTION_PLANS.move_to_end(owner)
    if pending is None:
        if cursor is not None:
            # 临时阶段被淘汰/进程重启只允许保守重扫，不能把丢掉的待办宣告完成。
            context.scan_cursor.clear()
            context.scan_cursor.update(candidate_nodes)
        return None
    context.scan_cursor = deepcopy(plan.scan_cursor)
    context.scan_cursor.pop(_CANDIDATE_NODES_CURSOR_KEY, None)
    context.scan_cursor.update(candidate_nodes)
    context.scan_partial = plan.scan_partial
    context.errors.extend(plan.errors)
    return list(plan.actions)


def record_retention_removals(home, action, result, *, member=None):
    """仅登记真实成功且已消失的原路径，后续目录证明仍须精确核对成员差分。

    member 是执行前对 action.path 的 lstat 身份 (名字, inode)：目标本身不是来源（任务根、回收容器）时，
    据此登记为其已登记来源父目录的删除；会话回收另登记本动作新建的回收容器与退休账追加，接受前仍须核验。
    """
    if result.status not in {"trashed", "deleted"}:
        return
    owner = Path(home.owner_home_dir)
    with _PIN_BUILDS_LOCK:
        snapshot = _CURRENT_PIN_BUILDS.get(owner)
    if snapshot is None or not snapshot.lock.acquire(blocking=False):
        return
    try:
        if snapshot.closed:
            return
        paths = action.related_paths if action.category == "conversation" else (action.path,)
        for path in paths:
            _register_removed(snapshot, path, member if path == action.path else None)
        if action.category == "conversation" and result.status == "trashed":
            snapshot._record_trash_container(action)
    finally:
        snapshot.lock.release()


def _register_removed(snapshot, path, member):
    old = snapshot.sources.get(path)
    if old is None and member is not None:
        parent = snapshot.sources.get(path.parent)
        unit = snapshot.units.get(("dir", path.parent))
        if parent and unit and isinstance(unit.extra, _ThreadPins):
            stamp = parent[0]
            # 只接受动作前同代且恰好删除一行。并发增改仍会使下一次实查失配。
            if stamp[3][0] == member[1]:
                snapshot.sources[path.parent] = ((*stamp[:3], (member[1] + 1, stamp[3][1]), 0, 0), None)
                unit.extra.retired = True
            return
        # 混合inventory目录只计相关成员、线程目录只计.json成员：不计入摘要的成员不登记，保持原代次门。
        if (parent is None or parent[0] is None or parent[1] is None or not stat.S_ISDIR(parent[0][2])
                or path.parent in snapshot.inventory
                or path.parent in snapshot.thread_directories and not path.name.endswith(".json")
                or snapshot._stamp(path) is not None):
            return
        snapshot.removed_roots.add(path)
        snapshot.directory_removals.setdefault(path.parent, set()).add(member)
        return
    if old is None or old[0] is None or snapshot._stamp(path) is not None:
        return
    snapshot.removed_roots.add(path)
    parent = path.parent
    if parent in snapshot.sources:
        snapshot.directory_removals.setdefault(parent, set()).add((path.name, old[0][1]))


# 12-18 忙户打包：运行页把已结算运行整目录移出 runs/<日>，与留存自己的删除同样登记给本户的引用视图——正在跨拍
#   建的（_PIN_BUILDS）、停放的（_PARKED_PIN_BUILDS）和执行端已发布的（_CURRENT_PIN_BUILDS）各登记一次。视图复核
#   runs/<日> 时只接受“原集合减已登记的移走”，所以这一步不再让该单元失效转热（原停摆），运行页也不必等扫描完（忙户上
#   扫描可能一直完不成）。member 是移走前的 (名字, inode)。某个视图正被另一线程持有时不登记它，它按原样复核。
def record_moved_run_directory(owner_home, path, member):
    owner = Path(owner_home)
    with _PIN_BUILDS_LOCK:
        snapshots = {id(snapshot): snapshot for snapshot in (
            _PIN_BUILDS.get(owner), _PARKED_PIN_BUILDS.get(owner), _CURRENT_PIN_BUILDS.get(owner)) if snapshot is not None}
    for snapshot in snapshots.values():
        if not snapshot.lock.acquire(blocking=False):
            continue
        try:
            if not snapshot.closed:
                _register_removed(snapshot, Path(path), member)
        finally:
            snapshot.lock.release()


def retain_execution_actions(home, plan, results, *, roots=(), config=None):
    """只保留明确未执行及尚未到达的动作；权限、策略和真实目标仍由执行器逐次复核。"""
    handled = {action.action_id for action in results if action.status != "not_started"}
    pending = tuple(action for action in plan.actions if action.action_id not in handled)
    owner = Path(home.owner_home_dir)
    cursor = deepcopy(plan.scan_cursor)
    with _PIN_BUILDS_LOCK:
        previous = _EXECUTION_PLANS.pop(owner, None)
        # S2-3i：待办续办期间规划端只交回规划时存下的游标，执行端复核共享投影的推进不在其中，维护进度摘要连续相同
        #   就判停滞、每 300 秒才续一次。把同一投影的实时阶段与推进步数写回游标：复核推进了摘要随之变化，没推进则不变。
        #   T4-04：规划端在单片/末片发现完成后已弹出投影键、执行端换了投影（token 不同）时，回写投影键落空，复核推进了
        #   摘要也不变；推进位置因此另写进独立的执行端进度键。该键不带 token：执行端反复重建、每次停在同一处时摘要
        #   不变，停滞门照旧降频。锁忙或投影已关时两处都保留上次写下的值（本次拿不到推进证据）。
        progress = _shared_pin_progress(_CURRENT_PIN_BUILDS.get(owner)) if pending else None
        if progress is not None:
            shared_token, phase, steps = progress
            pins = cursor.get(_PIN_CURSOR_KEY)
            if isinstance(pins, dict) and pins.get("token") == shared_token:
                cursor[_PIN_CURSOR_KEY] = {**pins, "phase": phase, "steps": steps}
            cursor[_EXECUTION_PIN_PROGRESS_KEY] = {"phase": phase, "steps": steps}
        if pending:
            token = previous[0] if previous is not None else secrets.token_hex(16)
            cursor[_EXECUTION_CURSOR_KEY] = token
            continuation = replace(plan, actions=pending, scan_cursor=cursor)
            canonical_roots = tuple(dict.fromkeys((*(Path(root).absolute() for root in roots), owner / "conversations")))
            _EXECUTION_PLANS[owner] = (token, continuation, canonical_roots, getattr(config,
                "memory_reference_pin_chunk_bytes", reference_pins._PIN_SOURCE_CHUNK_BYTES))
            while len(_EXECUTION_PLANS) > _pin_capacity():
                _EXECUTION_PLANS.popitem(last=False)
        else:
            cursor.pop(_EXECUTION_CURSOR_KEY, None)
            cursor.pop(_EXECUTION_PIN_PROGRESS_KEY, None)
    return cursor, bool(pending)


# LLM: T4-04（Neon P2-6）：阶段与推进步数在投影锁下成对读取。锁被别的切片占着时不排队等（维护线程不持锁等待别的扫描
#   切片；调用方此时持 _PIN_BUILDS_LOCK，而投影锁在前的既有顺序是先投影锁、后表锁，只能试锁），返回 None。
# 函数用途: 非阻塞地读出共享投影的 (token, 阶段, 推进步数)；没有投影、投影已关闭或锁忙时返回 None。
def _shared_pin_progress(shared):
    if shared is None or not shared.lock.acquire(blocking=False):
        return None
    try:
        return None if shared.closed else (shared.token, shared.phase, shared.progress_steps)
    finally:
        shared.lock.release()


def _reference_action_allowed(protection, action):
    if action.category not in {"conversation", "completed_task", "tool_output", "subagent_scratch"}:
        return True
    pins, complete = protection
    if action.category == "conversation" and (not pins.curator_complete or action.record_id in pins.curator_threads):
        return False
    return (complete and action.record_id not in pins.ids and action.path.name not in pins.ids
            and not any(pins.paths.overlaps(path.resolve(strict=False))
                        for path in (action.path, *action.related_paths)))


# LLM: 正常续点表示未完周期；错误重试不独占周期，健康域完成后可再开新周期，停用域清掉旧续点。
# 函数用途: 在原未预算化扫描前完成会话与快照的共享有界发现。
def _budgeted_discovery_actions(context: _RetentionScanContext) -> list[MemoryRetentionAction]:
    snapshot = Path(context.home.owner_home_dir) / "memory_archive/snapshots/context_bundles"
    snapshot_key = _scan_cursor_key(context.home, "snapshot", snapshot)
    root_keys = {_scan_cursor_key(context.home, "conversation", root): root for root in context.conversation_roots
                 if context.policy.conversation_days > 0}
    known = {*root_keys, snapshot_key}
    for key in tuple(context.scan_cursor):
        if isinstance(key, str) and key.startswith(("conversation:", "snapshot:")) and key not in known:
            context.scan_cursor.pop(key)
    pending = {key for key in known.intersection(context.scan_cursor)
               if not isinstance(context.scan_cursor[key], dict) or context.scan_cursor[key].get("retry") is not True}
    roots = tuple(root for key, root in root_keys.items() if not pending or key in pending)
    actions = _conversation_actions(home=context.home, policy=context.policy,
        held_task_ids=context.held_task_ids, roots=roots,
        now=context.now, errors=context.errors, context=context)
    if not pending or snapshot_key in pending:
        actions.extend(_context_bundle_actions(context))
    return actions


class _PinProjection(reference_pins.ReferencePinSnapshot):
    """同一维护周期的引用投影。重启后按原变更号续读已提交线程页，其余来源重新验证。"""

    def __init__(self, context):
        super().__init__(context.home, context.conversation_roots, context.now, current_retention_pins,
                         config=context.config)
        from ..user_space import kept_files

        self.kept_files = kept_files
        self.thread_pins = _ThreadPins()
        self.sources = _PinSources()
        self.thread_directories = {root / "threads" for root in self.roots}
        self.checkpoint = Path(context.home.owner_compact_dir) / "conversations"
        self.requested_roots = context.conversation_roots if context.requested_roots is None else context.requested_roots
        # Published by replacement, never patched in place. This immutable set
        # is a routing hint only; sharing requires a fresh, complete commit below.
        self.covered_roots = frozenset()
        self.committed_workspace_roots = (None, ())
        self.token = secrets.token_hex(16)
        self.page_epoch, self.page_slot = self.token, 0
        self.lock = threading.Lock()
        self.settled = False
        self.steps = self._build(context.policy)
        self.budget = context.scan_budget
        self.phase = "build"
        self.progress_steps = 0
        self.slices = 0
        self.paused = False
        self.published = False
        self.index_revisions = []
        self.post_scopes = {}
        self.removed_roots = set()
        self.directory_removals = {}
        # 本执行自产、待接受的目录新增成员（父目录 -> {(名字, inode)}）；与删除同一精确差分门。
        self.directory_additions = {}
        # 待同步读墓碑并判Curator依赖的自产会话回收容器，及退休账（路径 -> 本动作应追加的那一行）。
        self.trash_additions = set()
        self.journal_appends = {}
        # 已接受的自产容器墓碑：未以沉降代次核过前，批内每次提交扫都须在本pass同步复读正文。
        self.trash_tombstones = set()
        self.metadata_checks = {}
        self.verified_leaves = set()
        self.source_children = {}
        self.task_state_parents = set()
        self.retry_units = set()
        self.inventory_discovered = False
        self.context = context
        self.discovery_done = context.discovery_context is None
        self.queued_actions = {}
        self.candidate_index = None
        self.candidate_actions = []
        self.candidate_errors = []
        self.closed = False
        # 各来源按单元独立重读；source_units记录每个来源属于哪些单元，未登记的来源属于全局前奏。
        self.units = {}
        self.source_units = {}
        self.reading_unit = None
        # 只在目录单元同步推进成员流期间为真：取满页长，不按剩余条目预算缩页。
        self.full_pages = False
        self.retired = []
        self.last_change = None
        self._change_unreported = False
        self.validated = 0
        self.pacing_invalidations = OrderedDict()
        self.pacing_settled = 0
        self.pacing_directories = {}
        self.pacing_members = 0
        self.pacing_files = {}
        self.pacing_file_bytes = 0
        self.pacing_file_records = 0
        self.hot_count = 0
        self.assembled = None
        # 本投影最近一次完整发布所属的执行批令牌；同批后续动作删除前只做stat提交扫即复用发布结果。
        self.verified_batch = None
        # 只用于分类目录成员，不解析链接目标；真正来源及其祖先仍须严格验证。
        from .generation_manifest import MemoryGenerationStore

        store = MemoryGenerationStore(Path(context.home.owner_memory_long_term_jsonl))
        self.formal_paths = (store.path, store.manifest_path, store.tombstones.path)
        self.pin_roots = {store.path, store.manifest_path, store.directory, store.tombstones.path,
            Path(context.home.owner_retention_json),
            Path(context.home.owner_workspace_dir) / "runtime/workspaces",
            Path(context.home.owner_memory_candidates_jsonl),
            candidate_records_directory(Path(context.home.owner_memory_candidates_jsonl)),
            Path(context.home.owner_memory_candidates_jsonl).parent / "candidates_archive",
            Path(context.home.owner_memory_curator_runs_dir), Path(context.home.owner_memory_curator_runs_dir).parent / "state.json",
            Path(context.home.owner_compact_dir) / "conversations", *_recovery_roots(context.home),
            Path(context.home.owner_audit_dir),
            Path(context.home.owner_data_dir) / "retention" / "retired_threads.jsonl",
            *(root / "threads" for root in self.roots)}
        self.pin_ancestors = set()
        for root in self.pin_roots:
            self._remember_pin_ancestors(root)
        self.workspace_inventory = Path(context.home.owner_workspace_dir) / "runtime/workspaces"
        self.inventory = {Path(context.home.owner_home_dir), self.workspace_inventory}
        self.local_store_round: Any = None

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.local_store_round = None
            try:
                self.steps.close()
            finally:
                try:
                    reference_pins._close_source_descriptors(self.contents["fds"])
                finally:
                    # 关闭表示该周期已退休；断开context回边和临时正文，返回给调用者的pins集合不清空。
                    self.context = None
                    self.value = self.pending = None
                    self.sources.data.clear()
                    self.contents["files"].clear()
                    self.contents["bytes"] = 0
                    for key in ("digest_bytes", "verified", "recheck"):
                        self.contents[key].clear()
                    self.candidate_index = None
                    for group in (
                        self.queued_actions, self.candidate_actions, self.candidate_errors, self.post_scopes,
                        self.pacing_invalidations, self.pacing_directories, self.pacing_files, self.removed_roots,
                        self.directory_removals, self.directory_additions, self.trash_additions, self.journal_appends,
                        self.trash_tombstones, self.metadata_checks, self.verified_leaves, self.source_children,
                        self.task_state_parents, self.retry_units, self.thread_directories, self.index_revisions,
                        self.units, self.source_units, self.retired, self.pin_roots, self.pin_ancestors, self.inventory,
                    ):
                        group.clear()
                    self.reading_unit = self.assembled = None

    def _current(self, errors, *, target=None):
        if self.closed:
            raise OSError("pin projection is closed")
        discovery = self.context.discovery_context
        # 继承快照的current作用域和pending发布门；迭代器保留解析位置，绝不把partial当作空pins。
        while self.value is None and not self.budget.exhausted():
            try:
                entries = next(self.steps)
            except StopIteration:
                if not self.settled:
                    # 生成器被未列出的异常打断后已结束：pending 里只是上次发布的旧结果，不能当完整视图发布。
                    raise OSError("pin projection steps ended before settling") from None
                self.value, self.pending = self.pending[0], None
                self.phase = "discovery"
                self.published = True
                # 跨片建成的线程引用先交给执行端，会话发现从下一片开始。
                if self.paused and isinstance(self.value[0].ids, _PinUnion):
                    return self.value
                break
            if entries is _PIN_RETRY_CHECKPOINT:
                break
            self.progress_steps += 1
            self.budget.charge(entries=1 if entries is None else entries)
        if self.value is None:
            self.paused = True
        elif discovery is not None:
            discovery.conversation_roots = self.roots
            discovery.curator_pins = self.value[0]
            if not self.discovery_done:
                for action in _budgeted_discovery_actions(discovery):
                    self.queued_actions[action.action_id] = action
                self.pacing_members += discovery.discovered_threads
                self.discovery_done = not _discovery_pending(discovery.scan_cursor)
            discovery.discovery_actions = list(self.queued_actions.values())
            self.queued_actions.clear()
        return self.value

    def _remember_pin_ancestors(self, path):
        # 深层 owner 下各权威目录共享绝大部分前缀；遇到已登记的父级就已覆盖其余祖先。
        while path not in self.pin_ancestors:
            self.pin_ancestors.add(path)
            path = path.parent

    def _filter_inventory(self, directory):
        # 同一层的所有子项有相同的父链。仅混合目录且不在独立来源根下时，才按子项是否通往来源筛选。
        return directory in self.inventory and not any(
            parent in self.pin_roots and parent not in self.inventory for parent in directory.parents
        )

    def _check_parents(self, path, confirmed=None):
        owner = Path(self.home.owner_home_dir)
        anchor = owner if path.is_relative_to(owner) else next(
            (root for root in self.roots if path.is_relative_to(root)), None)
        if anchor is None:
            raise OSError(22, "pin source is outside canonical roots", str(path))
        parent = path if path == anchor else path.parent
        pending = []
        while confirmed is None or parent not in confirmed:
            pending.append(parent)
            if parent == anchor:
                break
            parent = parent.parent
        for parent in reversed(pending):
            try:
                parent_mode = parent.stat(follow_symlinks=False).st_mode
            except FileNotFoundError:
                if self.kept_files.active_ref(path) is not None or self.kept_files.active_dir(path) is not None:
                    continue
                raise
            if not stat.S_ISDIR(parent_mode):
                raise OSError(22, "unsafe pin source ancestor", str(parent))
            if confirmed is not None:
                confirmed.add(parent)

    def _stamp(self, path):
        if path.parent in self.thread_directories and self.kept_files.active_ref(path):
            try:
                return reference_pins._metadata_stamp(replace(self.kept_files.stat(path), st_mtime_ns=0))
            except FileNotFoundError:  # absent: 会话回收后，已移走的叶代次为空。
                return None
        if path in self.thread_directories and (managed := self.kept_files.active_dir(path)):
            root, family = managed
            self.kept_files.verify_directory_path(root, path)
            # 不能从只读探针借用本拍早先的变更号。库被换掉、新增和原地改写都要重新证明。
            info = self.kept_files.db_path_for_root(root, family.scope).lstat()
            with self.kept_files.read_leaf(root, family.scope) as db:
                row = db.execute("SELECT changes,switched_ns FROM kept_families WHERE family=? AND enabled=1",
                                 (family.name,)).fetchone()
            if row is None:
                raise _PinReadChanged(11, "thread family switched while reading", str(path))
            return (info.st_dev, info.st_ino, stat.S_IFDIR, tuple(row), 0, 0)
        try:
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise OSError(22, "pin source is not a private regular file", str(path))
            stamp = reference_pins._metadata_stamp(info)
        except FileNotFoundError:
            return None
        if path in self.task_state_parents and stat.S_ISDIR(stamp[2]):
            # 任务引用唯一来源是 state.json。父目录只绑定 inode/权限，侧车变动不废弃已核状态。
            return (*stamp[:3], 0, 0, 0)
        if path in self.inventory and stat.S_ISDIR(stamp[2]):
            # 混合目录的mtime/ctime会被无关WAL、锁、维护回执持续改动；引用代次只认目录身份、
            # 类型权限与下方相关成员摘要。独立维护不得反复抹掉已经完成的引用扫描进度。
            return (*stamp[:3], 0, 0, 0)
        return stamp

    def _remember(self, path, stamp, digest):
        observed = (stamp, digest)
        if path in self.sources and self.sources[path] != observed:
            raise _PinReadChanged(11, "pin source changed while reading", str(path))
        if path not in self.sources:
            self.source_children.setdefault(path.parent, set()).add(path)
        self.sources[path] = observed
        if self.reading_unit is not None and path not in self.reading_unit.paths:
            self.reading_unit.paths.add(path)
            self.source_units[path] = (*self.source_units.get(path, ()), self.reading_unit.key)

    def _forget_source(self, path):
        self.sources.pop(path, None)
        self.task_state_parents.discard(path)
        self.post_scopes.pop(path, None)
        self.metadata_checks.pop(path, None)
        self.verified_leaves.discard(path)
        self.directory_removals.pop(path, None)
        self.directory_additions.pop(path, None)
        self.journal_appends.pop(path, None)
        self.trash_tombstones.discard(path)
        if self.trash_additions:
            self.trash_additions = {container for container in self.trash_additions if container.parent != path}
        if self.removed_roots:
            self.removed_roots = {root for root in self.removed_roots if root != path and root.parent != path}
        for key in self.source_units.pop(path, ()):
            unit = self.units.get(key)
            if unit is not None:
                if isinstance(unit.paths, tuple):
                    unit.paths = set(unit.paths)
                unit.paths.discard(path)
        siblings = self.source_children.get(path.parent)
        if siblings is not None:
            siblings.discard(path)
            if not siblings:
                self.source_children.pop(path.parent, None)

    def _chunks(self, path, *, required=False, verifying=False, bind_stamp=None):
        try:
            self._check_parents(path)
        except FileNotFoundError:
            self._remember(path, None, None)
            if required:
                raise
            return
        stamp = self._stamp(path)
        if stamp is None:
            self._remember(path, None, None)
            if required:
                raise FileNotFoundError(2, "pin source missing", str(path))
            return
        if not stat.S_ISREG(stamp[2]):
            raise OSError(22, "pin source is not a regular file", str(path))
        if bind_stamp is not None:
            bind_stamp(stamp)
        digest = hashlib.sha256()
        scope = None
        verified = self.contents["pass_token"]
        offset = 0
        checked = False
        while True:
            current_scope = "settled" if reference_pins._is_settled(stamp) else self.contents["pass_token"]
            if verifying and scope is not None and scope != current_scope:
                offset = 0
                digest = hashlib.sha256()
                checked = False
            scope = current_scope
            if checked and offset == stamp[3]:
                # 同一片内文件和父目录刚在读后复核过。跨片必须重新验路径。
                if verified is self.contents["pass_token"]:
                    break
                self._check_parents(path)
                leaf = path.stat(follow_symlinks=False)
                if leaf.st_nlink != 1 or reference_pins._metadata_stamp(leaf) != stamp:
                    raise _PinReadChanged(11, "pin source changed before completion", str(path))
                break
            window = min(stamp[3] - offset, self.budget.max_bytes - self.budget.size,
                         reference_pins._MAX_PIN_SOURCE_DIGEST_BYTES)
            if window <= 0 and offset != stamp[3]:
                yield b""
                continue
            if verified is not self.contents["pass_token"]:
                self._check_parents(path)
            with closing(_fingerprint_source(path)) as source:
                opened = os.fstat(source.fileno())
                if opened.st_nlink != 1:
                    raise OSError(22, "pin source is not a private regular file", str(path))
                if reference_pins._metadata_stamp(opened) != stamp:
                    raise _PinReadChanged(11, "pin source changed before reading", str(path))
                source.seek(offset)
                # 一次打开读完本片的小窗口；每个底层 read 仍遵守配置，绝不跨暂停持有 FD。
                parts = []
                received = 0
                while received < window:
                    raw = source.read1(min(window - received, self.contents["chunk_bytes"]))
                    self.budget.charge(size=len(raw))
                    if not raw:
                        raise _PinReadChanged(11, "pin source ended before its verified size", str(path))
                    parts.append(raw)
                    received += len(raw)
                    if (received < window and retention_scan_budget.time.monotonic()
                            >= getattr(self.budget, "deadline", float("inf"))):
                        break
                after = os.fstat(source.fileno())
                if (after.st_nlink != 1 or reference_pins._metadata_stamp(after) != stamp
                        or self._stamp(path) != stamp):
                    raise _PinReadChanged(11, "pin source changed while reading", str(path))
                self._check_parents(path)
                verified = self.contents["pass_token"]
            checked = True
            if not received:
                break
            offset += received
            block = b"".join(parts)
            del parts
            digest.update(block)
            self._remember_file_position(path, verifying, stamp, offset)
            yield block
        self._remember(path, stamp, digest.digest())
        self._remember_file_position(path, verifying, stamp, offset, complete=True)
        if verifying:
            self._remember_scope(path, scope)

    def _read(self, path):
        if path.parent in self.thread_directories and self.kept_files.active_ref(path):
            return (yield from self._kept_thread_body(path))
        chunks = []
        for raw in self._chunks(path):
            chunks.append(raw)
            yield
        if not chunks:  # 空文件和缺失也计一次，非空块已计过。
            yield
        return b"".join(chunks) if self.sources[path][0] is not None else None

    def _immutable_bytes(self, directory, reference, suffix):
        digest, size, name = reference["sha256"], reference["byte_length"], reference["ref"]
        if (type(digest) is not str or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest)
                or type(size) is not int or size <= 0 or name != digest + suffix):
            raise ValueError("candidate immutable reference is invalid")
        flat = directory / name
        shard = immutable_node_path(directory, name) if suffix == ".json" else None
        # 第二次分片探测覆盖后台改名落在前两次探测之间的窗口。
        for path in (shard, flat, shard) if shard is not None else (flat,):
            try:
                raw = yield from self._read(path)
            except (FileNotFoundError, _PinReadChanged):
                if shard is None or path != flat or self._stamp(path) is not None:
                    raise
                raw = None
            # 内容寻址对象由唯一清单封印；包括缺失的旧位置在内，均不进入逐动作复核集合。
            self._forget_source(path)
            if raw is not None:
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                    raise OSError(22, "candidate immutable source length or digest mismatches", str(path))
                return raw
        shard_directory = self._stamp(shard.parent) if shard is not None else None
        missing = shard if shard_directory is not None and stat.S_ISDIR(shard_directory[2]) else flat
        raise ImmutableIndexNodeMissing(2, "immutable index node is missing", str(missing))

    def _candidate_rows(self, path):
        try:
            yield from self._candidate_rows_unchecked(path)
        except FileNotFoundError as exc:
            # Replacement can immediately remove an obsolete row. Only a different
            # canonical head makes this a retry; a missing current leaf remains fatal.
            source = self.sources.get(path)
            if source and source[0] != self._stamp(path):
                raise _PinReadChanged(11, "candidate generation changed", str(path)) from exc
            raise
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            # 候选账的格式/协议损坏仍沿原整份拒绝合同；缺叶等I/O原因保留独立pin诊断。
            raise _CandidatePinSourceUnreadable(22, "candidate ledger is unreadable", str(path)) from exc

    def _candidate_rows_unchecked(self, path):
        from .candidates import _parse_candidate_line

        with closing(self._rows(path)) as stream:
            first = None
            for row in stream:
                if row is None:
                    yield None
                    continue
                first = row
                break
            if first is None:
                self.candidate_index = None
                return
            if first.get("candidate_ledger") != FORMAT:
                self.candidate_index = None
                yield first
                yield from stream
                return
            header = _validate_manifest(first)
            for row in stream:
                if row is not None:
                    raise ValueError("candidate manifest contains extra records")
                yield None
        directory = candidate_records_directory(path)
        if self.candidate_index is None:
            self.candidate_index = CandidatePinIndex()
        index = self.candidate_index
        yield from index.refresh(self._immutable_bytes, directory, header)
        for position in sorted(index.pending):
            if position >= index.count:
                index.discard(position)
                yield None
                continue
            identifier, reference = index.lookup(position)
            raw = yield from self._immutable_bytes(directory, reference, ".row")
            candidate = _parse_candidate_line(raw.decode("utf-8"), preserve_raw=False)
            if candidate.candidate_id != identifier:
                raise ValueError("candidate identity index mismatches")
            index.position = position
            yield candidate

    def _rows(self, path, *, required=False, jsonl=None, strict_lines=False, allow_torn_tail=False):
        if not (path.suffix == ".jsonl" if jsonl is None else jsonl):
            raw = yield from self._read(path)
            if raw is None:
                if required:
                    raise FileNotFoundError(2, "pin source missing", str(path))
                return
            # 复用唯一对象解析入口；输入是刚经nofollow分片读取并绑定代次的原字节，不再重复读盘。
            self.contents["object_input"] = (path, raw)
            try:
                row = _pin_object(path)
            finally:
                self.contents.pop("object_input", None)
            yield row
            return
        pending = bytearray()
        observed_stamp = []
        records = 0
        for raw in self._chunks(path, required=required, bind_stamp=observed_stamp.append):
            pending.extend(raw)
            yield None
            start = 0
            while (end := pending.find(b"\n", start)) >= 0:
                line = pending[start:end]
                start = end + 1
                if line and (strict_lines or line.strip()):
                    row = json.loads(line.decode("utf-8"))
                    if not isinstance(row, dict):
                        raise ValueError("pin source contains non-object rows")
                    records += 1
                    self._remember_file_record(path, observed_stamp[0], records)
                    del line
                    yield row
                    del row
            del pending[:start]
        if pending and (strict_lines or pending.strip()):
            try:
                row = json.loads(pending.decode("utf-8"))
                if not isinstance(row, dict):
                    raise ValueError("pin source contains non-object rows")
            except (ValueError, RecursionError):
                if not allow_torn_tail:
                    raise
            else:
                self._remember_file_record(path, observed_stamp[0], records + 1)
                yield row

    def _verify_directory_leaf(self, path, member):
        expected = self.sources.get(path)
        if (not self.published or expected is None or expected[0] is None
                or not stat.S_ISREG(member.st_mode) or self.post_scopes.get(path) != "settled"
                or not reference_pins._is_settled(expected[0])):
            return
        # 与目录页真实stat处于同一调用栈；在交出预算续点前完成此冷叶的比较，不能留旧观测等未来签收。
        if reference_pins._metadata_stamp(member) != expected[0]:
            # 单元来源只让所属单元失效重读，目录核验继续；全局来源仍整份重启。
            if not self._unit_changed(path):
                raise _PinReadChanged(11, "pin source generation changed", str(path))
            return
        self.verified_leaves.add(path)

    def _entries(self, path, *, verifying=False, first_kept=None):
        try:
            if not first_kept:
                self._check_parents(path)
        except FileNotFoundError:
            self._remember(path, None, None)
            return
        stamp, first_page = first_kept or (self._stamp(path), None)
        if stamp is None:
            self._remember(path, None, None)
            return
        if not stat.S_ISDIR(stamp[2]):
            raise OSError(22, "pin discovery root is not a directory", str(path))
        # 页先关闭原生目录FD再交出成员；partial快照只保留有界名字和原生续点。
        total = count = 0
        filtered = self._filter_inventory(path)
        scope = "settled" if reference_pins._is_settled(stamp) else self.contents["pass_token"]
        # Only an ordinary directory has a clock which seals the complete child-set
        # digest below. Mixed inventories always repeat the actual membership check.
        cold_listing = scope == "settled" and path not in self.inventory and path not in self.task_state_parents
        with closing(self._directory_members(path, stamp, verifying=verifying, first_page=first_page)) as members:
            for name, member in members:
                if name is None:
                    yield None, False
                    continue
                scope = "settled" if reference_pins._is_settled(stamp) else self.contents["pass_token"]
                cold_listing &= scope == "settled"
                child = path / name
                if verifying:
                    self.metadata_checks[child] = (reference_pins._metadata_stamp(member), self.contents["pass_token"])
                    self._verify_directory_leaf(child, member)
                selected = (not filtered or child in self.pin_ancestors
                            or path == self.workspace_inventory and stat.S_ISDIR(member.st_mode))
                if selected:
                    total = (total + int.from_bytes(hashlib.sha256(
                        os.fsencode(name) + b"\0" + str(member.st_ino).encode()).digest(), "big")) % (1 << 256)
                    count += 1
                if not (stat.S_ISREG(member.st_mode) or stat.S_ISDIR(member.st_mode)):
                    if not selected:
                        yield child, False
                        continue
                    raise OSError(22, "unsafe pin discovery member", str(path / name))
                yield child, stat.S_ISDIR(member.st_mode)
        if self._stamp(path) != stamp:
            raise _PinReadChanged(11, "pin directory changed", str(path))
        if verifying and path not in self.sources:
            return  # 成员叶已让本目录所属单元失效；目录随单元重读，不能作为无主来源重新登记。
        removals = self.directory_removals.get(path)
        additions = self.directory_additions.get(path)
        if verifying and (removals or additions):
            # 自产回收容器须先完成墓碑读取与Curator依赖判定，未判定的新增成员不能随目录新代次被接受。
            if any(path / name in self.trash_additions for name, _inode in additions or ()):
                raise _PinReadChanged(11, "pin directory has unverified additions", str(path))
            previous_stamp, previous_digest = self.sources[path]
            expected_total, expected_count = previous_digest
            for name, inode in removals or ():
                expected_total = (expected_total - int.from_bytes(hashlib.sha256(
                    os.fsencode(name) + b"\0" + str(inode).encode()).digest(), "big")) % (1 << 256)
                expected_count -= 1
            for name, inode in additions or ():
                expected_total = (expected_total + int.from_bytes(hashlib.sha256(
                    os.fsencode(name) + b"\0" + str(inode).encode()).digest(), "big")) % (1 << 256)
                expected_count += 1
            if previous_stamp[:3] != stamp[:3] or (total, count) != (expected_total, expected_count):
                raise _PinReadChanged(11, "pin directory has changes beyond completed removals and additions", str(path))
            # 只有实际成员摘要准确等于原集合减本次已完成删除、加本次已核新增，才接受目录的新代次。
            self.sources[path] = (stamp, (total, count))
            self.directory_removals.pop(path, None)
            self.directory_additions.pop(path, None)
        else:
            self._remember(path, stamp, (total, count))
        if verifying:
            self._remember_scope(path, scope or self.contents["pass_token"])
        elif cold_listing and reference_pins._is_settled(stamp):
            self.post_scopes[path] = "settled"

    def _remember_scope(self, path, scope):
        if scope == "settled" and self.post_scopes.get(path) != scope:
            self.pacing_settled += 1
        self.post_scopes[path] = scope

    def _remember_directory_position(self, path, verifying, seen, *, complete=False):
        key = (path, verifying)
        previous, finished = self.pacing_directories.get(key, (0, False))
        if not finished:
            high_water = max(previous, seen)
            self.pacing_directories[key] = (high_water, complete)
            self.pacing_members += high_water - previous

    def _remember_file_position(self, path, verifying, stamp, offset, *, complete=False):
        key = (path, verifying)
        unit = self.reading_unit
        settled = (unit and (unit.read_now is not None or unit.failures)) or path in self.post_scopes
        original, previous, finished, decoded = self.pacing_files.get(key, (stamp, 0, settled, 0))
        # 重读前缀、转入沉降后的重验和自产追加均不能增加已观察来源的扫描水位。
        if original == stamp and not finished:
            high_water = max(previous, offset)
            self.pacing_files[key] = (stamp, high_water, complete, decoded)
            self.pacing_file_bytes += high_water - previous
        if complete:
            self.pacing_files.pop(key, None)

    def _remember_file_record(self, path, stamp, position):
        key = (path, False)
        original, offset, finished, decoded = self.pacing_files.get(key, (None, 0, True, 0))
        # 一次读取的多片 JSONL 可持续消费缓冲记录。重读原位置或新代次不抬高本次水位。
        if original == stamp and position > decoded:
            self.pacing_files[key] = (original, offset, finished, position)
            self.pacing_file_records += position - decoded

    def _directory_page_limit(self):
        if self.full_pages:
            return RETENTION_SCAN_SLICE_ENTRIES
        return max(1, min(RETENTION_SCAN_SLICE_ENTRIES, self.budget.max_entries - self.budget.entries))

    def _directory_members(self, path, stamp, *, verifying=False, first_page=None):
        from ..user_space.directory_paging import _native_directory_supported, directory_page

        if path in self.thread_directories and isinstance(stamp[3], tuple):
            names, complete = first_page or _kept_directory_page(path, "*.json", after="", limit=RETENTION_SCAN_SLICE_ENTRIES)
            if not complete:
                raise _PinReadChanged(11, "thread directory grew past one page", str(path))
            try:
                for name in names:
                    yield name, replace(self.kept_files.stat(path / name), st_mtime_ns=0)
            except FileNotFoundError as exc:
                raise _PinReadChanged(11, "thread disappeared during listing", str(path)) from exc
            return
        filtered = path != self.workspace_inventory and self._filter_inventory(path)
        if _native_directory_supported():
            cursor, complete = {}, False
            seen = 0
            while not complete:
                self._check_parents(path)
                if self._stamp(path) != stamp:
                    raise _PinReadChanged(11, "pin directory changed", str(path))
                names, cursor, complete = directory_page(path.parent, (path.name,), cursor,
                    self._directory_page_limit())
                if (cursor.get("directory_identity") != [stamp[0], stamp[1]]
                        or self._stamp(path) != stamp):
                    raise _PinReadChanged(11, "pin directory changed", str(path))
                for name in names:
                    if filtered and path / name not in self.pin_ancestors:
                        continue
                    if path in self.thread_directories and not name.endswith(".json"):
                        continue
                    try:
                        member = (path / name).stat(follow_symlinks=False)
                    except FileNotFoundError as exc:
                        # 成员已被真实写者移走时本代失效；下一片重建，绝不当作空目录发布。
                        raise _PinReadChanged(11, "pin directory member disappeared", str(path / name)) from exc
                    yield name, member
                # 便携后端的 last_scanned 包含丢失目录句柄后的重放，只有 visited 是已前进位置。
                visited = cursor.get("visited")
                seen = visited if type(visited) is int else seen + cursor["last_scanned"]
                self._remember_directory_position(path, verifying, seen, complete=complete)
                yield None, None  # 原生页即使只有非权威侧车也计量，不能在单片内无界扫空名。
            return
        # 非原生平台保留原枚举及nofollow成员语义；所有拥有者显式close，不依赖GC。
        with os.scandir(path) as members:
            scanned = seen = 0
            for member in members:
                scanned += 1
                seen += 1
                related = not filtered or path / member.name in self.pin_ancestors
                if related and (path not in self.thread_directories or member.name.endswith(".json")):
                    yield member.name, member.stat(follow_symlinks=False)
                # 已交还的成员可能跨片，按当前预算决定何时为过滤掉的成员交还控制。
                if scanned >= self._directory_page_limit():
                    scanned = 0
                    self._remember_directory_position(path, verifying, seen)
                    yield None, None
            self._remember_directory_position(path, verifying, seen, complete=True)

    def _walk(self, root, *, recursive=True):
        with closing(self._entries(root)) as stream:
            for path, directory in stream:
                yield None
                if directory and recursive:
                    yield from self._walk(path)
                elif not directory:
                    yield path

    def _verify_source(self, path):
        stamp, _digest = self.sources[path]
        if (self._stamp(path) != stamp and path not in self.directory_removals
                and path not in self.directory_additions):
            raise _PinReadChanged(11, "pin source generation changed", str(path))
        if path in self.task_state_parents:
            self._remember_scope(path, "settled")
        elif stamp is not None:
            if stat.S_ISDIR(stamp[2]):
                yield from self._listing(path, verifying=True)
            else:
                for _ in self._chunks(path, verifying=True):
                    yield 1
        yield 1

    def _verify(self):
        hot = []
        self.metadata_checks = {}
        self.verified_leaves = set()
        # 上一执行批末尾登记、尚未经提交扫接受的自产回收容器与退休账追加：先同步判定，存疑即让依赖单元重读。
        self._accept_trash_additions()
        # 单元失效会遗忘其来源：按快照迭代并跳过已遗忘路径；全局前奏来源失配仍整份重启。
        for path in sorted(self.sources, key=lambda p: not ((stamp := self.sources[p][0]) and stat.S_ISDIR(stamp[2]))):
            if path not in self.sources:
                continue
            stamp, _digest = self.sources[path]
            try:
                if self.removed_roots and any(parent in self.removed_roots for parent in (path, *path.parents)):
                    if self._stamp(path) is not None:
                        raise _PinReadChanged(11, "removed pin source reappeared", str(path))
                    self.sources[path] = (None, None)
                    yield 1
                elif stamp is not None and not reference_pins._is_settled(stamp):
                    hot.append(path)
                    yield 1
                elif stamp is not None and stat.S_ISDIR(stamp[2]):
                    # 混合inventory的stamp屏蔽mtime，必须核成员；普通冷目录仅在完整metadata漂移/本次删除时重枚举。
                    # 是否已完成冷态复读只看本投影的post记录：单元重读会清掉它，同一投影内的重复核验不再重读未变来源。
                    if (self.post_scopes.get(path) != "settled" or path in self.inventory
                            or path in self.directory_removals or path in self.directory_additions
                            or self._stamp(path) != stamp):
                        yield from self._verify_source(path)
                elif path in self.verified_leaves:
                    pass  # 已在本轮目录页真实stat后立即完成。
                elif stamp is not None and self.post_scopes.get(path) != "settled":
                    # Parsing pins supplies their baseline, not independent confirmation. Verify this
                    # generation once; later callers reuse the confirmed cold digest and commit sweep.
                    yield from self._verify_source(path)
                elif (path in self.metadata_checks
                      and self.metadata_checks[path][1] is self.contents["pass_token"]):
                    if self.metadata_checks[path][0] != stamp:
                        raise _PinReadChanged(11, "pin source generation changed", str(path))
                elif self._stamp(path) != stamp:
                    # 其余来源已在本投影冷态核过：每轮仍真实stat比对（上一pass的观测不能为本次发布作证），但不计量、不暂停，
                    # 发布前同一调用的提交扫还会再stat一次。按来源计量会让核验跨调用，活跃 owner 的单元在片间变化就永远发布不了。
                    raise _PinReadChanged(11, "pin source generation changed", str(path))
            except _PinReadChanged as exc:
                self._source_changed(path, exc)
                yield 1
        # 热组仍须在同一次current完成真实内容复核，不能借冷源的metadata信任放宽。
        while hot:
            for path in hot:
                if path not in self.sources:
                    continue
                try:
                    yield from self._verify_source(path)
                except _PinReadChanged as exc:
                    self._source_changed(path, exc)
            hot = [path for path in hot if path in self.sources]
            current_pass = self.contents["pass_token"]
            if all(self.post_scopes.get(path) in ("settled", current_pass) for path in hot):
                break
            # 本片装不下完整热组时保持pending；来源冷却后允许逐源有界续验。
            yield 1
        for path in hot:
            if path in self.sources and self._stamp(path) != self.sources[path][0]:
                self._source_changed(path, _PinReadChanged(11, "pin source generation changed", str(path)))
        trash = Path(self.home.owner_trash_dir) / "retention" / "conversation"
        for root in tuple(self.removed_roots):
            parent = self.sources.get(root.parent)
            if (parent is None or parent[0] is None or root.parent in self.directory_removals
                    or root.parent in self.directory_additions):
                continue
            # 父目录已准确核验删除差分后，旧叶不再重复作为负向来源驻留；新建成员仍由父集合门发现。
            pending = [root]
            while pending:
                path = pending.pop()
                pending.extend(self.source_children.get(path, ()))
                for key in tuple(self.source_units.get(path, ())):
                    unit = self.units.get(key)
                    # 多来源的Curator依赖单元：被清除的会话回收容器只遗忘其来源，单元与贡献保留。清除放行的容器
                    #   不在curator_retirements（恢复已开始者_authority_still_eligible拒清，依赖"needed"者
                    #   trash_payload_pinned拒清）；仍在其中即按原合同退休重读。
                    if (key == ("curator_deps",) and root.parent == trash and unit is not None
                            and unit.pins is not None and root not in unit.pins.curator_retirements):
                        continue
                    self._retire_unit(key)
                self._forget_source(path)
                yield 1
            self.removed_roots.discard(root)
            listing = self.units.get(("dir", root.parent))
            if listing is not None and isinstance(listing.extra, tuple):
                listing.extra = tuple(item for item in listing.extra if item[0] != root)
        self._check_formal_revision()

    # LLM: 墓碑索引是SQLite，写入可只落在WAL不改主文件stat；修订号变化只让正式单元失效重读。
    # 函数用途: 核对正式单元读取时绑定的墓碑索引修订号仍未变化。
    def _check_formal_revision(self):
        formal = self.units.get(("formal",))
        if formal is not None and formal.state in ("read", "valid"):
            try:
                for index, revision in formal.extra or ():
                    with index.snapshot(minimum_revision=revision) as snapshot:
                        if snapshot.revision != revision:
                            raise _PinReadChanged(11, "tombstone generation changed", str(index.path))
                    # 唯一正式库的固定修订末门，不在热组完成与发布之间再暂停。
                    self.budget.charge(entries=1)
            except _PinReadChanged:
                self._fail_unit(formal, attempt=True)

    # LLM: 只有登记在单元名下的来源可局部失效；全局前奏来源或无主路径的代次变化原样抛出并整份重启。
    # 函数用途: 把一次来源代次变化转成所属单元的失败尝试。
    def _source_changed(self, path, exc):
        if not self._unit_changed(path, Path(exc.filename) if exc.filename else None):
            raise exc

    def _unit_changed(self, path, member=None):
        keys = set(self.source_units.get(path, ()))
        if not keys:
            return False
        if member is not None and member != path:
            keys.update(self.source_units.get(member, ()))
        for key in keys:
            unit = self.units.get(key)
            if unit is not None:
                self._fail_unit(unit, attempt=unit.state in ("read", "valid"), invalidation=member or path)
        return True

    # LLM: 失败只丢弃本单元来源，旧贡献保留到重读成功；连续三次尝试失败转热，热单元不再整份重读。
    # 函数用途: 记录单元的一次失败尝试并设置stale/hot状态。
    def _fail_unit(self, unit, *, attempt, paths=(), invalidation=None):
        self.pacing_files.clear()
        unit.observed = tuple(dict.fromkeys((*unit.observed, *unit.paths, *paths)))
        self._drop_sources(unit)
        if attempt:
            unit.failures += 1
        # An indexed candidate has a resumable, sealed frontier. Retry only its
        # delta instead of waiting for five minutes without any candidate writes.
        incremental = unit.kind == "candidates" and self.candidate_index is not None
        unit.state = "hot" if not incremental and unit.failures >= _PIN_UNIT_HOT_ATTEMPT_COUNT else "stale"
        self.retry_units.add(unit.key)
        self.last_change = unit.kind
        self._change_unreported = True
        path = invalidation or next(iter(paths or unit.primary), None)
        source = self._pacing_source(path)
        if source:
            self.pacing_invalidations[unit.key] = source

    def _pacing_source(self, path):
        owner = Path(self.home.owner_home_dir)
        if path is None or not path.is_absolute() or not path.is_relative_to(owner):
            return ""
        relative = path.relative_to(owner)
        return relative.as_posix() if ".." not in relative.parts else ""

    def pacing(self, unresolved, *, restart_source=None):
        """供维护调度判断重复失效；首次读取数不构成发布或删除证明。"""
        if restart_source is not None:
            source = self._pacing_source(restart_source)
        else:
            source = next(iter(self.pacing_invalidations.values()), "")
        return {
            "generation": self.token,
            "validated": self.validated,
            "progress": (self.validated + self.pacing_settled + self.pacing_members
                         + self.pacing_file_bytes + self.pacing_file_records),
            "stale_source": source if unresolved else "",
            "stale_code": "MEMORY_RETENTION_PIN_SOURCE_CHANGED" if source and unresolved else "",
        }

    def _drop_sources(self, unit):
        self.assembled = None  # 每次失效、重读和退休必经此处，无需另存整份单元签名。
        for path in tuple(unit.paths):
            owners = self.source_units.get(path)
            if owners is not None and len(owners) > 1:
                self.source_units[path] = tuple(key for key in owners if key != unit.key)
            else:
                self._forget_source(path)
        unit.paths = set()

    # LLM: 本执行已核实删除的来源不再监视；其最后一致贡献保留到投影被替换，不提前缩小保护。
    # 函数用途: 把来源已被确认删除的单元移出单元表。
    def _retire_unit(self, key):
        unit = self.units.pop(key, None)
        self.pacing_invalidations.pop(key, None)
        if unit is None:
            return
        self._drop_sources(unit)
        if unit.pins is not None:
            self.retired.append(unit.pins)

    def _unit(self, key, kind, primary=()):
        unit = self.units.get(key)
        if unit is None:
            unit = self.units[key] = _PinUnit(key, kind, primary)
        unit.seen = True
        return unit

    def _unit_step(self, unit, reader):
        if unit.state == "stale":
            yield from self._read_unit(unit, reader)

    # LLM: 读取期间登记的来源全部归本单元；代次变化只记本单元一次失败尝试，消失的线程/运行文件让父目录重列。
    # 函数用途: 有界读取一个单元并保存其独立引用贡献。
    def _read_unit(self, unit, reader):
        self._drop_sources(unit)
        pins = _RetentionPins(Path(self.home.owner_home_dir))
        self.reading_unit = unit
        start_slot = self.page_slot
        try:
            extra = yield from reader(pins)
        except _PinReadChanged as exc:
            self.page_slot = start_slot
            self.reading_unit = None
            self._fail_unit(unit, attempt=True, paths=(Path(exc.filename),) if exc.filename else ())
            if unit.kind == "candidates" and self.candidate_index is not None:
                yield 1  # A racing open must also return control to the slice budget.
            return
        except FileNotFoundError as exc:
            self.reading_unit = None
            missing = Path(exc.filename) if exc.filename else None
            vanished = {"thread": unit.primary[:1], "curator_run": unit.primary[:1],
                        "task": tuple(base / "work/state.json" for base in unit.primary)}.get(unit.kind, ())
            if missing is None or missing not in vanished:
                raise
            if unit.kind == "task":
                self._fail_unit(unit, attempt=True, paths=(missing,))
                return
            self.pacing_invalidations.pop(unit.key, None)
            self._drop_sources(self.units.pop(unit.key))
            parent = self.units.get(("dir", missing.parent))
            if parent is not None:
                self._fail_unit(parent, attempt=parent.state in ("read", "valid"), invalidation=missing)
            return
        finally:
            self.reading_unit = None
        # 每个单元只有首次成功读取才前进统计，反复读取同一失效单元不会冒充新发现。
        if unit.read_now is None:
            self.validated += 1
        self.pacing_invalidations.pop(unit.key, None)
        # 普通单元只存实际发现的引用。任务子树和整理依赖有额外事实，保留对应对象。
        unit.resolutions = tuple(pins.resolutions)
        if unit.kind != "curator_deps" and not pins.completed_task_children:
            unit.paths = unit.primary if unit.paths == set(unit.primary) else tuple(unit.paths)
            pins = zlib.compress(marshal.dumps((tuple(pins.ids), tuple(pins.paths.values)), 2), 1)
        unit.pins, unit.extra, unit.state, unit.read_now = pins, extra, "read", self.now

    # LLM: 热单元只按元数据探测：全部监视路径静默满阈值才清零失败并回到正常重读；探测本身不改贡献。
    # 函数用途: 在每次结算开始时让已静默的热单元恢复重读。
    def _probe_hot(self):
        now = reference_pins.time.time_ns()
        for unit in tuple(self.units.values()):
            if unit.state != "hot":
                continue
            newest = 0
            paths = (tuple(base / "work/state.json" for base in unit.primary) if unit.kind == "task"
                     else dict.fromkeys((*unit.primary, *unit.observed)))
            for path in paths:
                if self.kept_files.active_ref(path) is not None:
                    try:
                        st = self.kept_files.stat(path)
                    except FileNotFoundError:  # absent: kept_files 中热源已删除时按缺失跳过
                        continue
                    newest = max(newest, st.st_mtime_ns)
                    yield 1
                    continue
                try:
                    info = path.stat(follow_symlinks=False)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                newest = max(newest, info.st_mtime_ns, info.st_ctime_ns)
                yield 1
            if now - newest >= _PIN_UNIT_HOT_QUIET_SECONDS * 1_000_000_000:
                unit.state, unit.failures = "stale", 0
                self.retry_units.add(unit.key)

    def _stale_readable(self):
        state = self.units.get(("curator_state",))
        ready = state is not None and state.state in ("read", "valid")
        return any(unit.state == "stale" and (unit.kind != "curator_deps" or ready) for unit in self.units.values())

    def _unresolved(self):
        if not self.published and not self.last_change and not self.retry_units:  # 首读只剩当前单元及并列的整理依赖
            return (0 if self.reading_unit is None else 1 + (self.reading_unit.kind == "curator_state")), 0
        states = [unit.state for unit in self.units.values()]
        return states.count("stale"), states.count("hot")

    # LLM: 发布前提交扫：同一同步调用内重核全部已登记来源；只stat不解析正文故不计条目，单元失配即回到重读。
    # 函数用途: 关闭跨片已核冷源在发布前变化的窗口。
    def _sweep(self):
        observed = _workspace_thread_roots(self.home, self.committed_workspace_roots)
        if observed[1] != self.committed_workspace_roots[1]:
            raise _PinReadChanged(11, "stored workspace thread roots changed", str(self.workspace_inventory))
        self.committed_workspace_roots = observed
        current = self.contents["pass_token"]
        clean = True
        confirmed_parents = set()  # local to this synchronous commit; never reuse across calls
        for path in tuple(self.sources):
            if path not in self.sources:
                continue
            stamp = self.sources[path][0]
            try:
                if stamp is not None:
                    try:
                        self._check_parents(path, confirmed_parents)
                    except FileNotFoundError as exc:
                        raise _PinReadChanged(11, "pin source parent disappeared", str(path)) from exc
                if stamp is not None and stat.S_ISDIR(stamp[2]) and (
                        path in self.inventory or path in self.directory_removals or path in self.directory_additions):
                    for _ in self._verify_source(path):
                        pass
                elif self._stamp(path) != stamp:
                    raise _PinReadChanged(11, "pin source generation changed", str(path))
                elif stamp is not None and self.post_scopes.get(path) not in ("settled", current):
                    # 双轨审查 D-P1-5：不论现在是否已沉降，post作用域既非settled也非本pass的来源都不算干净：早先pass在
                    #   未沉降时核过的字节不能凭"现在已沉降且stat未变"为本次发布作证，须回到核验补一次冷态复读（同批内提交扫口径）。
                    clean = False
            except _PinReadChanged as exc:
                self._source_changed(path, exc)
                clean = False
        checked_res = {}
        for unit in tuple(u for u in self.units.values() if u.state in ("read", "valid") and not all(_resolution_unchanged(r, checked_res) for r in u.resolutions)):
            self._fail_unit(unit, attempt=True)
            clean = False
        return clean

    def _reopen_verification(self, policy=None):
        self.pending, self.value, self.settled, self.phase = (self.value, self.sources), None, False, "verify"
        self.steps = self._settle(self.context.policy if policy is None else policy)

    def _own_conversation_root(self, root):
        owner = Path(self.home.owner_home_dir)
        return (root == owner / "conversations" or
                root.name == "conversations" and root.parent.name not in {"", ".", ".."}
                and root.parent.parent == self.workspace_inventory)

    def _roots_route(self, roots):
        if self.requested_roots == roots:
            return True
        # A narrower caller may advance a declared superset while it is cold;
        # an explicitly named workspace absent from BOTH the declaration and
        # the last complete inventory must take its own ordinary full build.
        return (all(self._own_conversation_root(root) for root in self.requested_roots)
                and all(self._own_conversation_root(root) and (root in self.covered_roots
                        or root in self.requested_roots) for root in roots))

    def _roots_published(self, roots, config):
        return (self.value is not None and self.value[0].complete and self._can_commit_new_batch(config)
                and self.covered_roots.issuperset(self.requested_roots) and self.covered_roots.issuperset(roots))

    def _can_commit_new_batch(self, config):
        """Only share a debt-free, complete publication under its actual extraction-switch generation."""
        if (not self.settled or not self.value[1] or self.hot_count or self.retry_units or self.removed_roots
                or self.directory_removals or self.directory_additions or self.journal_appends or self.trash_additions):
            return False
        switch = self.value[0].curator_switch
        return (switch is not None and switch.state != "unknown"
                and read_live_extraction_switch(self.home, config) == switch)

    # LLM: 同一执行调用已全量核验并发布后，下一动作删除前只同步stat全部来源，不跨暂停：本批登记的删除须仍消失，
    #   自产会话回收容器先同步读墓碑判Curator依赖、退休账只认本动作那一行追加，所在目录按精确增删差分重列；
    #   已接受但未沉降的自产墓碑在本扫同步复读；任一代次变化、单元失效，或正文未在冷态或本扫核过的来源都使本批停下。
    # 函数用途: 批内复用已发布引用视图前的提交扫。
    def _batch_sweep(self):
        self.contents["pass_token"] = current = object()
        valid = sum(unit.state == "valid" for unit in self.units.values())
        clean = True
        if self.removed_roots:
            for path in tuple(self.sources):
                if path in self.sources and any(parent in self.removed_roots for parent in (path, *path.parents)):
                    if self._stamp(path) is None:
                        self.sources[path] = (None, None)
                    else:
                        self._source_changed(path, _PinReadChanged(11, "removed pin source reappeared", str(path)))
                        clean = False
        clean = self._recheck_trash_tombstones() and clean
        clean = self._accept_trash_additions() and clean
        clean = self._sweep() and clean
        self._check_formal_revision()
        return (clean and valid == sum(unit.state == "valid" for unit in self.units.values())
                and all(stamp is None or self.post_scopes.get(path) in ("settled", current)
                        for path, (stamp, _digest) in self.sources.items()))

    # LLM: 只复核本投影接受过的自产容器墓碑：已按沉降代次核过即移出；否则在本pass同步整读，代次与摘要都等于登记值
    #   才记本pass作用域，任何差异或读失败都让Curator依赖单元失效重读。其他来源的post作用域门不变。
    # 函数用途: 刚写入、尚未沉降的自产墓碑在批内后续提交扫中仍满足post作用域门。
    def _recheck_trash_tombstones(self):
        current = self.contents["pass_token"]
        clean = True
        for tombstone in tuple(self.trash_tombstones):
            observed, scope = self.sources.get(tombstone), self.post_scopes.get(tombstone)
            if observed is None or observed[0] is None or scope == "settled":
                self.trash_tombstones.discard(tombstone)
                continue
            if scope is current:
                continue
            try:
                stamp, raw, scope = self._read_now(tombstone, reference_pins._MAX_PIN_SOURCE_DIGEST_BYTES)
                same = stamp is not None and (stamp, hashlib.sha256(raw).digest()) == observed
            except (OSError, ValueError):
                same = False
            if same:
                self.post_scopes[tombstone] = scope
            else:
                self._unit_changed(tombstone)
                clean = False
        return clean

    # LLM: 只登记本执行刚提交的会话回收容器：父目录须是Curator依赖单元已登记且存在的来源目录（登记为缺失即不接受，
    #   由提交扫按代次变化让依赖单元重读），容器按计划路径lstat取inode；退休账是该单元来源时同时登记本动作应追加的行。
    #   登记只是待核：接受前仍须同步读墓碑判依赖、核追加行，并按精确增删差分重列父目录。
    # 函数用途: 为批内提交扫登记自产的回收容器新增与退休账追加。
    def _record_trash_container(self, action):
        from .retired_thread_journal import retired_thread_row

        container = action.destination
        if container is None:
            return
        observed = self.sources.get(container.parent)
        if (observed is None or observed[0] is None or not stat.S_ISDIR(observed[0][2])
                or ("curator_deps",) not in self.source_units.get(container.parent, ())):
            return
        try:
            info = container.stat(follow_symlinks=False)
        except OSError:
            return
        if not stat.S_ISDIR(info.st_mode):
            return
        self.directory_additions.setdefault(container.parent, set()).add((container.name, info.st_ino))
        self.trash_additions.add(container)
        journal = Path(self.home.owner_data_dir) / "retention" / "retired_threads.jsonl"
        if ("curator_deps",) in self.source_units.get(journal, ()):
            try:
                expected = retired_thread_row(self.home, thread_id=action.record_id,
                                              conversation_root=action.path.parent.parent,
                                              action_id=action.action_id, trash_container=container, retired_at=0)
            except (TypeError, ValueError):
                expected = None
            self.journal_appends[journal] = expected

    # LLM: 同步、不跨暂停地判定待接受的自产变化：容器墓碑登记为Curator依赖单元来源并在本次核过，按读取该单元的同一判定
    #   若会进入curator_retirements（恢复已开始或依赖"needed"）即不接受；退休账只接受恰追加本动作那一行。
    #   任一疑点（读不出、缺失、坏格式、代次变化）都让依赖单元失效重读并返回False；来源已随单元遗忘的待核项作废。
    # 函数用途: 在提交扫与核验开头接受或拒绝本执行登记的回收容器新增与退休账追加。
    def _accept_trash_additions(self):
        if not self.trash_additions and not self.journal_appends:
            return True
        containers, appends = self.trash_additions, self.journal_appends
        self.trash_additions, self.journal_appends = set(), {}
        deps = self.units.get(("curator_deps",))
        resolved = deps is not None and deps.state in ("read", "valid") and deps.pins is not None
        accepted = True
        for container in sorted(containers):
            if ("curator_deps",) not in self.source_units.get(container.parent, ()):
                continue
            needed = True
            if resolved:
                tombstone = container / "tombstone.json"
                reading, self.reading_unit = self.reading_unit, deps
                try:
                    stamp, raw, scope = self._read_now(tombstone, reference_pins._MAX_PIN_SOURCE_DIGEST_BYTES)
                    if stamp is not None:
                        self._remember(tombstone, stamp, hashlib.sha256(raw).digest())
                        self.post_scopes[tombstone] = scope
                        self.trash_tombstones.add(tombstone)
                        meta = json.loads(raw.decode("utf-8"))
                        needed = (not isinstance(meta, dict)
                                  or self._curator_retirement(deps.pins, container, meta) is not None)
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    needed = True
                finally:
                    self.reading_unit = reading
            if needed:
                self._unit_changed(container.parent)
                accepted = False
        for journal, expected in appends.items():
            if ("curator_deps",) not in self.source_units.get(journal, ()):
                continue
            try:
                appended = resolved and self._accept_journal_append(deps, journal, expected)
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                appended = False
            if not appended:
                self._unit_changed(journal)
                accepted = False
        return accepted

    # LLM: 只接受本动作那一行：同inode只增长、旧长度前缀sha256等于登记摘要、新增恰为一条完整行且解析后与本动作退休行
    #   逐字段相同（不比较无法预知的retired_at），该行不改变依赖单元贡献（容器不在curator_retirements、线程不在
    #   curator_threads）。接受后登记新代次与整份摘要（本次核过），并把各发布视图的退休账代次同步到新代次。
    # 函数用途: 核验并接受本执行对退休账的单行追加；代次未变即无需接受。
    def _accept_journal_append(self, deps, journal, expected):
        from .retired_thread_journal import _validate_row

        stamp, digest = self.sources[journal]
        if self._stamp(journal) == stamp:
            return True
        if expected is None or stamp is None:
            return False
        current, raw, scope = self._read_now(journal, self.budget.max_bytes)
        if current is None or current[:3] != stamp[:3] or current[3] <= stamp[3]:
            return False
        whole = hashlib.sha256(memoryview(raw)[:stamp[3]])
        if whole.copy().digest() != digest:
            return False
        tail = raw[stamp[3]:]
        if not tail.endswith(b"\n") or tail.count(b"\n") != 1:
            return False
        row = json.loads(tail.decode("utf-8"))
        if (type(row) is not dict or set(row) != set(expected)
                or any(row[key] != value for key, value in expected.items() if key != "retired_at")):
            return False
        _validate_row(row)
        if (deps.pins.home / row["trash_container"] in deps.pins.curator_retirements
                or row["thread_id"] in deps.pins.curator_threads):
            return False
        whole.update(tail)
        self.sources[journal] = (current, whole.digest())
        self.post_scopes[journal] = scope
        previous = (journal, stamp)
        holders = [deps.pins]
        for result in (self.value, self.pending[0] if self.pending else None,
                       self.assembled):
            if result is not None:
                holders.append(result[0])
        for pins in holders:
            if pins.curator_journal_source == previous:
                pins.curator_journal_source = (journal, current)
        return True

    # LLM: 与_chunks同一nofollow、父链、单链接及读前/读后代次核对，但在一次调用内同步整读、不跨暂停；超过上界即拒绝，
    #   实际字节计入本片预算。只供接受自产变化使用；缺失返回(None, None, None)，由调用方决定是否登记。
    # 函数用途: 同步读取一个有界来源的完整字节，返回读前代次、正文与post作用域。
    def _read_now(self, path, limit):
        self._check_parents(path)
        stamp = self._stamp(path)
        if stamp is None:
            return None, None, None
        if not stat.S_ISREG(stamp[2]):
            raise OSError(22, "pin source is not a regular file", str(path))
        if stamp[3] > limit:
            raise OSError(27, "pin source exceeds the synchronous read bound", str(path))
        scope = "settled" if reference_pins._is_settled(stamp) else self.contents["pass_token"]
        parts, received = [], 0
        with closing(_fingerprint_source(path)) as source:
            opened = os.fstat(source.fileno())
            if opened.st_nlink != 1:
                raise OSError(22, "pin source is not a private regular file", str(path))
            if reference_pins._metadata_stamp(opened) != stamp:
                raise _PinReadChanged(11, "pin source changed before reading", str(path))
            while received < stamp[3]:
                raw = source.read1(min(stamp[3] - received, self.contents["chunk_bytes"]))
                if not raw:
                    raise _PinReadChanged(11, "pin source ended before its verified size", str(path))
                parts.append(raw)
                received += len(raw)
            after = os.fstat(source.fileno())
            if (after.st_nlink != 1 or reference_pins._metadata_stamp(after) != stamp
                    or self._stamp(path) != stamp):
                raise _PinReadChanged(11, "pin source changed while reading", str(path))
        self._check_parents(path)
        self.budget.charge(size=received)
        return stamp, b"".join(parts), scope

    # LLM: 合并全部单元最后一致贡献；任一宽来源或目录单元未决即整份不完整，Curator依赖未决只关curator_complete。
    # 函数用途: 生成本次发布的引用视图，单元未变时复用同一对象。
    def _assemble(self):
        resolved = ("read", "valid")
        candidates = self.units.get(("candidates",))
        actions, errors = candidates.extra if candidates is not None and candidates.state in resolved else ((), ())
        self.candidate_actions, self.candidate_errors = list(actions), list(errors)
        if self.assembled is not None:
            return self.assembled
        pins = _merge_pins(Path(self.home.owner_home_dir), chain(
            (unit.pins for unit in self.units.values() if unit.pins is not None), self.retired))
        complete = all(unit.state in resolved for unit in self.units.values() if unit.kind != "curator_deps")
        if any(isinstance(u.extra, _ThreadPins) for u in self.units.values()):
            self.thread_pins.gen += 1
            pub = self.thread_pins.gen
            pins._digest = f"{(self.thread_pins.digest + sum(_pin_item_hash(k, raw) for k, s in ((0, pins.ids), (1, pins.paths.values)) for v in s if not self.thread_pins.has(k, raw := v.encode('utf-8', 'surrogatepass'), pub))) % (1 << 256):064x}"
            pins.ids, pins.paths.values, pins.paths.ancestors = (_PinUnion(s, self.thread_pins, k, pub) for k, s in enumerate((pins.ids, pins.paths.values, pins.paths.ancestors)))
        pins.complete, pins._projection = complete, weakref.ref(self)
        for unit in self.units.values():
            if isinstance(unit.pins, _RetentionPins) and unit.state == "valid":
                pins.completed_task_children.update(unit.pins.completed_task_children)
        pins.held_task_ids = frozenset(self.context.policy.legal_hold_task_ids)
        state, deps = self.units.get(("curator_state",)), self.units.get(("curator_deps",))
        if (state is not None and deps is not None and deps.pins is not None
                and state.state in resolved and deps.state in resolved):
            for name in ("curator_complete", "curator_threads", "curator_cursors", "curator_switch",
                         "curator_sources", "curator_retirements", "curator_unpublished",
                         "curator_journal_source", "curator_unresolved"):
                setattr(pins, name, getattr(deps.pins, name))
        else:
            pins.curator_complete = False
        result = (pins, complete)
        self.assembled = result
        return result

    # LLM: 只复制上次发布已证实或仍热的单元；随时钟或外部状态变化的单元强制重读，新投影仍自行核验与提交扫后才发布。
    # 函数用途: 用同owner已发布投影为新周期预置单元贡献与来源观测。
    def _seed(self, seed):
        if any(isinstance(u.extra, _ThreadPins) and u.state in ("valid", "hot") and not u.extra.retired for u in seed.units.values()):
            self.thread_pins = seed.thread_pins
        for key, unit in seed.units.items():
            state = unit.state
            if state not in ("valid", "hot") or isinstance(unit.extra, _ThreadPins) and unit.extra.retired:
                continue
            aged = (unit.read_now is None or self.now < unit.read_now
                    or (self.now - unit.read_now).total_seconds() >= _DAY_SECONDS)
            if state == "valid" and (unit.kind == "curator_deps" or unit.kind == "task" and unit.extra
                                     or unit.kind in ("formal", "candidates") and aged):
                state = "stale"
            if unit.kind == "candidates" and state == "valid" and seed.candidate_index is not None:
                self.candidate_index = seed.candidate_index.fork()
            copy = replace(unit, paths=set(), state=state, seen=True)
            self.units[key] = copy
            if state != "valid":
                continue
            if unit.kind == "task":
                self.task_state_parents.update(path for path in unit.paths if path in seed.task_state_parents)
            for path in unit.paths:
                observed = seed.sources.get(path)
                if observed is None:
                    continue
                if path not in self.sources:
                    self.source_children.setdefault(path.parent, set()).add(path)
                    self.sources[path] = observed
                    if seed.post_scopes.get(path) == "settled":
                        self.post_scopes[path] = "settled"
                copy.paths.add(path)
                self.source_units[path] = (*self.source_units.get(path, ()), key)
        self.last_change = seed.last_change
        self.pacing_invalidations = {
            key: source for key, source in seed.pacing_invalidations.items()
            if key in self.units and self.units[key].state in ("stale", "hot")
        }
        self.published = True

    def _formal(self, pins):
        from ._jsonl_maintenance import require_maintenance_event
        from .generation_manifest import MemoryGenerationStore
        from .jsonl import (
            _materialize_memory_events,
            _memory_record_from_obj,
            _tombstone_path,
            _with_legacy_identity,
        )

        path = Path(self.home.owner_memory_long_term_jsonl)
        store = MemoryGenerationStore(path)
        manifest = yield from self._read(store.manifest_path)
        marker_body = yield from self._read(store.tombstones.path)
        root = store.manifest(_read=lambda _path: manifest)
        bodies = {store.manifest_path: manifest, store.tombstones.path: marker_body}
        _body, marker = store.tombstones._marker(_read=bodies.__getitem__, _allow_migration=True)
        if root is not None and marker_body is None:
            raise ValueError("MEMORY_TOMBSTONES_UNREADABLE")
        active, generation_ids = {}, set()

        def add(row, *, generation=False):
            record = _memory_record_from_obj(row)
            require_maintenance_event(record)
            if generation:
                if record.action not in {"add", "replace"} or record.entry_id in generation_ids:
                    raise ValueError("MEMORY_GENERATION_UNREADABLE")
                generation_ids.add(record.entry_id)
            record = _with_legacy_identity(record)
            prior = active.get(record.entry_id)
            material = _materialize_memory_events(([prior] if prior is not None else []) + [record], include_expired=True)
            if material:
                active[record.entry_id] = material[0]
            else:
                active.pop(record.entry_id, None)

        if root is None:
            for row in self._rows(path):
                if row is not None:
                    add(row)
                yield int(row is not None)
        else:
            # 根清单仍由唯一schema校验器解析；分片按原hash/count/事件身份校验，逐行可续。
            for segment in root["segments"]:
                source = path.parent / segment["path"]
                count = 0
                for row in self._rows(source, required=True, jsonl=True, strict_lines=True):
                    if row is not None:
                        add(row, generation=True)
                        count += 1
                    yield int(row is not None)
                if self.sources[source][1].hex() != segment["sha256"] or count != segment["count"]:
                    raise ValueError("MEMORY_GENERATION_UNREADABLE")
            # 原正式文件不再是代次权威，但仍属于原快照监视集合。
            for _ in self._chunks(path):
                yield 1
        tombstones = {}
        if marker.get("index_file") is None:
            for entry_id, row in marker["records"].items():
                record = _memory_record_from_obj(row)
                require_maintenance_event(record)
                if record.action != "remove" or record.entry_id != entry_id or row.get("attributes"):
                    raise ValueError("MEMORY_TOMBSTONES_UNREADABLE")
                tombstones[entry_id] = record
                yield 1
        legacy = _tombstone_path(path)
        for row in self._rows(legacy):
            if row is not None:
                record = _memory_record_from_obj(row)
                require_maintenance_event(record)
                if marker.get("index_file") is None:
                    if record.action != "remove":
                        raise ValueError("MEMORY_TOMBSTONES_UNREADABLE")
                    old = tombstones.get(record.entry_id)
                    selected = deepcopy(record if old is None or record.version >= old.version else old)
                    selected.removed_content_hashes = tuple(sorted(set(record.removed_content_hashes)
                        | set(old.removed_content_hashes if old else ())))
                    tombstones[record.entry_id] = selected
            yield int(row is not None)
        if marker.get("index_file") is None:
            if store.tombstones.index.has_committed_authority():
                receipt = store.tombstones.index.migration_receipt()
                identity = hashlib.sha256((marker_body or b"") + b"\0")
                for record in tombstones.values():
                    identity.update(record.to_json().encode())
                    yield 1
                if (receipt is None or receipt.get("migrated_revision") != receipt["revision"]
                        or receipt.get("source_identity") != identity.hexdigest()):
                    raise ValueError("MEMORY_TOMBSTONES_UNREADABLE")
            hashes = set()
            for record in tombstones.values():
                hashes.update(record.removed_content_hashes)
                active.pop(record.entry_id, None)
                yield 1
        else:
            # 复用现有只读SQLite快照，页间只携带修订/主键，不跨片持连接或WAL读锁。
            from .storage_tombstone_index import _validated_tombstone_payload

            revision = None
            after = ""
            minimum = max(marker["index_revision"], (root or {}).get("barrier_revision", 0))
            while True:
                page = max(1, min(RETENTION_SCAN_SLICE_ENTRIES, self.budget.max_entries - self.budget.entries))
                rows = []
                with store.tombstones.index.snapshot(minimum_revision=minimum) as snapshot:
                    if revision is not None and snapshot.revision != revision:
                        raise _PinReadChanged(11, "tombstone generation changed", str(store.tombstones.path))
                    revision = snapshot.revision
                    sizes = snapshot.conn.execute(
                        "SELECT entry_id,length(CAST(payload AS BLOB)) FROM deleted_entries WHERE entry_id>? ORDER BY entry_id LIMIT ?",
                        (after, page)).fetchall()
                    allowance = self.budget.max_bytes - self.budget.size
                    last = None
                    for entry_id, size in sizes:
                        if size > self.budget.max_bytes:
                            raise OSError(22, "pin entry exceeds scan byte budget", str(store.tombstones.path))
                        if size > allowance:
                            break
                        allowance -= size
                        last = entry_id
                    if last is not None:
                        rows = snapshot.conn.execute(
                            "SELECT entry_id,version,payload FROM deleted_entries WHERE entry_id>? AND entry_id<=? ORDER BY entry_id",
                            (after, last)).fetchall()
                if not sizes:
                    break
                if not rows:
                    yield 1
                    continue
                self.budget.charge(size=sum(len(row[2].encode()) for row in rows))
                for row in rows:
                    record = _validated_tombstone_payload(*row)
                    active.pop(record.entry_id, None)
                    after = row[0]
                    yield 1
            self.index_revisions.append((store.tombstones.index, revision))
            items = iter(active.items())
            while True:
                batch = []
                for _ in range(max(1, min(RETENTION_SCAN_SLICE_ENTRIES,
                                         self.budget.max_entries - self.budget.entries))):
                    item = next(items, None)
                    if item is None:
                        break
                    batch.append(item)
                if not batch:
                    break
                with store.tombstones.index.snapshot(minimum_revision=revision) as snapshot:
                    if snapshot.revision != revision:
                        raise _PinReadChanged(11, "tombstone generation changed", str(store.tombstones.path))
                    blocked = snapshot.blocked((entry_id, hashlib.sha256(record.content.encode()).hexdigest())
                                               for entry_id, record in batch) if root is not None else set()
                for entry_id, record in batch:
                    if entry_id not in blocked and (not record.expires_at or record.expires_at > self.now.timestamp()):
                        yield from pins.collect_steps({"source": record.source, "attributes": record.attributes}, path)
                    yield 1
            return
        for record in active.values():
            if ((root is None or hashlib.sha256(record.content.encode()).hexdigest() not in hashes)
                    and (not record.expires_at or record.expires_at > self.now.timestamp())):
                yield from pins.collect_steps({"source": record.source, "attributes": record.attributes}, path)
            yield 1

    def _curator_dependencies(self, pins, state_path, state):
        switch = read_live_extraction_switch(self.home, self.config)
        pins.curator_switch = switch
        pins.curator_sources[state_path] = self.sources[state_path][0]
        if state is None:
            pins.curator_complete = switch.state == "disabled"
            return
        pins.curator_cursors = state.per_thread_cursors
        ranges = []
        for work in state.pending_local_dates:
            source, cursor = work["source_range"], work["cursor"]
            if source["kind"] != "input":
                continue
            for thread_id, end in source["messages"].items():
                if cursor["messages"].get(thread_id) != end:
                    pins.curator_threads.add(thread_id)
                yield 1
            if source["audit"] and cursor["audit"] != source["audit"]:
                ranges.append((cursor["audit"], source["audit"]))
            yield 1
        if switch.state == "enabled":
            ranges.append((state.last_processed_audit_event_id, ""))
        if ranges:
            yield from self._curator_audit_dependencies(pins, ranges)
        yield from self._curator_retired_tombstones(pins)
        if pins.curator_threads or pins.curator_retirements:
            yield from self._curator_retired_journal(pins)

    def _curator_retired_journal(self, pins):
        from .retired_thread_journal import _validate_row, retired_thread_state

        journal = Path(self.home.owner_data_dir) / "retention" / "retired_threads.jsonl"
        pending = set(pins.curator_retirements)
        # A failed append can leave an incomplete terminal record. The append
        # writer seals that tail on repair; complete receipts still prevent duplicates.
        for row in self._rows(journal, allow_torn_tail=True):
            yield 1
            if row is None:
                continue
            try:
                _validate_row(row)
            except (ValueError, TypeError):
                continue
            container = pins.home / row["trash_container"]
            if pins.curator_retirements.get(container) == row:
                pending.discard(container)
            if row["thread_id"] in pins.curator_threads and retired_thread_state(self.home, row) == "purged":
                pins.curator_unresolved.add(row["thread_id"])
        pins.curator_unpublished = pending
        pins.curator_journal_source = (journal, self.sources[journal][0])

    def _curator_retired_tombstones(self, pins):
        trash = Path(self.home.owner_trash_dir) / "retention" / "conversation"
        # The existing pin iterator budgets directory pages and tombstone bytes. The
        # journal is a historical receipt; committed trash is the recovery authority.
        with closing(self._entries(trash)) as entries:
            for container, directory in entries:
                yield 1
                if not directory:
                    continue
                for meta in self._rows(container / "tombstone.json"):
                    yield 1
                    row = self._curator_retirement(pins, container, meta)
                    if row is not None:
                        pins.curator_retirements[container] = row

    # LLM: 读取依赖单元与批内接受自产回收容器共用的逐容器判定；只看已读墓碑与该单元当下的Curator事实。
    # 函数用途: 返回已提交会话回收容器进入curator_retirements时的退休行（恢复已开始或依赖"needed"），否则None。
    def _curator_retirement(self, pins, container, meta):
        from .retired_thread_journal import retired_thread_row

        if meta is None or not isinstance(meta.get("source_path"), str):
            return None
        source = Path(meta["source_path"])
        root = source.parent.parent
        if root not in self.roots or not root.is_relative_to(pins.home):
            return None
        try:
            row = retired_thread_row(
                self.home, thread_id=source.stem, conversation_root=root,
                action_id=meta.get("action_id"), trash_container=container,
                retired_at=_timestamp(meta.get("moved_at")),
            )
            moved_at = datetime.fromisoformat(meta["moved_at"])
        except (TypeError, ValueError):
            return None
        if (container != _trash_destination(self.home, category="conversation", path=source, now=moved_at)
                or not _retired_conversation_matches(pins.home, row, container, meta)):
            return None
        if (_curator_restore_started(container, row, meta)
                or _trash_curator_dependency(pins, container, meta, self.config, self.budget) == "needed"):
            return row
        return None

    def _curator_audit_dependencies(self, pins, ranges):
        from .curator_audit_cursor import AuditRead, _reuse_cursor

        root = Path(self.home.owner_audit_dir)
        paths = []
        with closing(self._walk(root, recursive=False)) as stream:
            for path in stream:
                if path is not None and path.suffix == ".jsonl":
                    paths.append(path)
                yield 1
        pins.curator_sources[root] = self.sources[root][0]
        starts, ends = {}, {}
        active = 0
        for start, end in ranges:
            if start:
                starts.setdefault(start, []).append(end)
            else:
                active += 1
                if end:
                    ends[end] = ends.get(end, 0) + 1
            yield 1
        paths.sort()
        # Reuse the reader's proven shard anchors when all required ranges have
        # one. A cold or stale anchor falls back to the resumable source scan.
        first_shard = ""
        if not active:
            hints = []
            for start in starts:
                hint = _reuse_cursor(AuditRead(root, start, 0, 0), paths)
                if hint is None:
                    break
                hints.append(hint.name)
                yield 1
            else:
                first_shard = min(hints, default="")
        for path in paths:
            if path.name < first_shard:
                pins.curator_sources[path] = self._stamp(path)
                yield 1
                continue
            for row in self._rows(path, required=True):
                if row is None:
                    yield 1
                    continue
                event_id = str(row.get("event_id") or "").strip()
                if not event_id:
                    pins.curator_complete = False
                    yield 1
                    continue
                if active:
                    thread_id = str(row.get("thread_id") or "")
                    if thread_id:
                        pins.curator_threads.add(thread_id)
                active -= ends.pop(event_id, 0)
                for end in starts.pop(event_id, ()):
                    active += 1
                    if end:
                        ends[end] = ends.get(end, 0) + 1
                yield 1
            pins.curator_sources[path] = self.sources[path][0]
        pins.curator_complete &= not starts and not ends

    def _include_workspace_root(self, conversation):
        if conversation not in self.roots:
            self.roots = (*self.roots, conversation)
            self.thread_directories.add(conversation / "threads")
            self.pin_roots.add(conversation / "threads")
            self._remember_pin_ancestors(conversation / "threads")

    def _build(self, policy):
        owner = Path(self.home.owner_home_dir)
        with closing(self._entries(owner)) as stream:
            for _ in stream:
                yield 1
        self.committed_workspace_roots = _workspace_thread_roots(self.home, self.committed_workspace_roots)
        for conversation in self.committed_workspace_roots[1]:
            self.inventory.add(conversation.parent)
            self._include_workspace_root(conversation)
            yield 1
        with closing(self._entries(self.workspace_inventory)) as stream:
            for workspace, directory in stream:
                if directory:
                    self.inventory.add(workspace)
                    self._include_workspace_root(workspace / "conversations")
                    with closing(self._entries(workspace)) as stream:
                        for _ in stream:
                            yield 1
                yield 1
        # 策略读取与后续各源一样绑定字节代次，不能沿用固定前奏中的旧策略。
        raw = yield from self._read(Path(self.home.owner_retention_json))
        if raw is None or MemoryRetentionPolicy.from_payload(json.loads(raw)) != policy:
            raise _PinReadChanged(11, "pin policy generation changed", str(self.home.owner_retention_json))
        yield from self._settle(policy)

    # LLM: 前奏外的来源按单元读取→核验→同调用提交扫；失配单元回到重读，直到无可读失效单元且提交扫干净才发布。
    # 函数用途: 推进单元化引用投影直到形成一次可发布的一致视图。
    def _settle(self, policy):
        self.settled = False
        self.retry_units = {key for key in self.retry_units if key in self.units and self.units[key].state == "stale"}
        yield from self._probe_hot()
        if not self.inventory_discovered:
            yield from self._scan(policy)
            self.inventory_discovered = True
        while True:
            if self._stale_readable():
                # The active caller, not the cached projection's creator, chooses whether to observe this boundary.
                if (self._change_unreported and self.retry_units and self.context.discovery_context is not None
                        and self.context.checkpoint_pin_changes):
                    yield _PIN_RETRY_CHECKPOINT
                yield from self._retry_stale(policy)
                continue
            self.phase = "verify"
            if self.pending is None:
                self.pending = (None, self.sources)
            yield 1
            yield from self._verify()
            # 双轨审查 D-P1-5：提交扫复列目录时可能让某单元失效而不抛错，扫后再查一次，有可读失效单元就回到重读。
            if not self._stale_readable() and self._sweep() and not self._stale_readable():
                break
        for unit in self.units.values():
            if unit.state == "read":
                unit.state, unit.failures, unit.observed = "valid", 0, ()
        self.hot_count = self._unresolved()[1]
        assembled = self._assemble()
        # Missing threads/ is itself a tracked, swept negative source. An
        # unobserved directory is not. The set has no deletion authority.
        self.covered_roots = frozenset(root for root in self.roots
            if assembled[1] and assembled[0].complete and self._own_conversation_root(root)
            and (root == Path(self.home.owner_home_dir) / "conversations" or root.parent in self.inventory)
            and (unit := self.units.get(("dir", root / "threads"))) is not None
            and unit.state == "valid" and root / "threads" in self.sources)
        self.pending = (assembled, self.sources)
        self.settled = True

    def _retry_stale(self, policy):
        pending = [self.units[key] for key in self.retry_units if key in self.units and self.units[key].state == "stale"]
        self.retry_units.clear()
        if not pending or any(unit.kind not in ("task", "thread", "candidates") for unit in pending):
            yield from self._scan(policy)
            return
        # 已核目录下的叶更新不需重新遍历冷目录。新增/删除和祖先代次变化仍由目录单元复核。
        for unit in pending:
            path = unit.primary[0]
            if unit.kind == "candidates":
                yield from self._unit_step(unit, lambda pins: self._candidate_unit(pins, policy))
            elif unit.kind == "task":
                yield from self._unit_step(unit, lambda pins: self._task_unit(pins, path, policy))
            else:
                yield from self._unit_step(unit, lambda pins: self._thread_unit(pins, path))

    # LLM: 按原来源顺序只读取新出现或已失效的单元；目录单元只列成员，成员各自成单元，热单元沿用最后一致贡献。
    # 函数用途: 完成一轮单元发现与必要的重读。
    def _scan(self, policy):
        for unit in self.units.values():
            unit.seen = False
        formal = self._unit(("formal",), "formal", self.formal_paths)
        yield from self._unit_step(formal, self._formal_unit)
        candidate_path = Path(self.home.owner_memory_candidates_jsonl)
        candidates = self._unit(("candidates",), "candidates", (candidate_path,))
        yield from self._unit_step(candidates, lambda pins: self._candidate_unit(pins, policy))
        owner = Path(self.home.owner_home_dir)
        for root in _recovery_roots(self.home):
            children = yield from self._dir_step(root)
            for child, directory in children:
                if not directory:
                    continue
                nested = yield from self._dir_step(child)
                for base in (child, *(path for path, inner in nested if inner)):
                    if canonical_task_root(owner, base) is None:
                        continue
                    task = self._unit(("task", base), "task", (base,))
                    yield from self._unit_step(task, lambda pins, base=base: self._task_unit(pins, base, policy))
        for root in self.roots:
            # canonical线程仅为直接<id>.json；任务历史等子目录由其原合同读取，不能当成线程正文。
            members = yield from self._dir_step(root / "threads")
            for path, directory in members:
                if directory or path.suffix != ".json":
                    continue
                thread = self._unit(("thread", path), "thread", (path,))
                yield from self._unit_step(thread, lambda pins, path=path: self._thread_unit(pins, path))
        curator = Path(self.home.owner_memory_curator_runs_dir)
        yield from self._curator_tree(curator)
        state_path = curator.parent / "state.json"
        state = self._unit(("curator_state",), "curator_state", (state_path,))
        deps = self._unit(("curator_deps",), "curator_deps", (
            Path(self.home.owner_audit_dir), Path(self.home.owner_trash_dir) / "retention" / "conversation",
            Path(self.home.owner_data_dir) / "retention" / "retired_threads.jsonl"))
        if state.state == "stale" and deps.state != "hot":
            # 依赖事实由状态正文派生；状态重读后必须随之重算，不能沿用旧状态下的事实。
            self._drop_sources(deps)
            deps.state = "stale"
        yield from self._unit_step(state, lambda pins: self._curator_state_unit(pins, state_path))
        if state.state in ("read", "valid"):
            yield from self._unit_step(deps, lambda pins: self._curator_dependencies(pins, state_path, state.extra))
        for key in [key for key, unit in self.units.items() if not unit.seen]:
            self.pacing_invalidations.pop(key, None)
            gone = self.units.pop(key)
            for pk in ([k for k in self.thread_pins.pages if k[0] == str(gone.primary[0])] if isinstance(gone.extra, _ThreadPins) and gone.primary else ()):
                self.thread_pins.retire_born(self.thread_pins.pages.pop(pk)[4])
            self._drop_sources(gone)

    def _dir_step(self, path):
        unit = self._unit(("dir", path), "dir", (path,))
        yield from self._unit_step(unit, lambda pins: self._listing(path, outer_pins=pins))
        return () if isinstance(unit.extra, _ThreadPins) else unit.extra or ()

    # LLM: 同步上限内整页列完只计一个条目，代次仍逐页与列完后核对；超出上限的成员恢复逐个计量，可跨切片。
    #   满页长只在同步取下一成员期间生效，交还预算前复位；列目录方法签名不变。
    # 函数用途: 读取目录单元的成员表。
    def _listing(self, path, *, verifying=False, outer_pins=None):
        # 一页内沿用逐叶复核，跨页才把目录代次作为引用单元。
        first_kept = (self._check_parents(path) or (self._stamp(path), _kept_directory_page(path, "*.json", after="", limit=RETENTION_SCAN_SLICE_ENTRIES))) if not verifying and path in self.thread_directories and self.kept_files.active_dir(path) else None
        if first_kept and not first_kept[1][1]:
            return (yield from self._kept_threads(path, outer_pins, first_kept))
        members, count = [], 0
        with closing(self._entries(path, verifying=verifying, first_kept=first_kept)) as stream:
            while True:
                self.full_pages = True
                try:
                    member, directory = next(stream)
                except StopIteration:
                    break
                finally:
                    self.full_pages = False
                if count >= _PIN_DIRECTORY_SYNC_LIST_MEMBERS:
                    yield 1
                if member is not None:
                    count += 1
                    if not verifying:
                        members.append((member if directory else _PinLeaf(path, member.name), directory))
        if not verifying:
            yield 1
        return tuple(members)

    def _curator_tree(self, directory):
        members = yield from self._dir_step(directory)
        for path, is_directory in members:
            if is_directory:
                yield from self._curator_tree(path)
            elif path.suffix in {".json", ".jsonl"}:
                run = self._unit(("curator_run", path), "curator_run", (path,))
                yield from self._unit_step(run, lambda pins, path=path: self._curator_run_unit(pins, path))

    def _formal_unit(self, pins):
        self.index_revisions = []
        yield from self._formal(pins)
        return tuple(self.index_revisions)

    def _candidate_unit(self, pins, policy):
        candidate_path = Path(self.home.owner_memory_candidates_jsonl)
        actions, errors = [], []
        seen, cold_cache = set(), {}
        for row in self._candidate_rows(candidate_path):
            if row is None:
                yield 1
                continue
            try:
                candidate = row if isinstance(row, MemoryCandidate) else MemoryCandidate.from_record(row)
            except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
                raise _CandidatePinSourceUnreadable(22, "candidate record is invalid", str(candidate_path)) from exc
            if candidate.candidate_id in seen:
                raise ValueError("duplicate candidate pin source")
            if self.candidate_index is None:  # 定位表已逐项验证同一 ID 只能绑定一个位置。
                seen.add(candidate.candidate_id)
            indexed = self.candidate_index
            if indexed is not None:
                actions, errors = [], []
            actions.extend(_candidate_actions(candidates=self.context.candidates, policy=policy,
                now=self.now, errors=errors, records=(candidate,), authority_fingerprint=""))
            cold_detail = bool(candidate.cold_detail_ref)
            if cold_detail:
                match = _COLD_REF.fullmatch(candidate.cold_detail_ref)
                if match is None or match[2] != candidate.candidate_id:
                    raise CandidateStoreCorruptError("candidate cold reference is invalid")
                if match[1] not in cold_cache:
                    monthly = {}
                    cold = candidate_path.parent / "candidates_archive" / match[1]
                    for envelope in self._rows(cold, required=True):
                        if envelope is not None:
                            _validate_cold_envelope(candidate_path, envelope)
                            key = envelope["candidate_id"], envelope["sha256"]
                            if key in monthly:
                                raise ValueError("duplicate candidate cold version")
                            monthly[key] = envelope
                        yield int(envelope is not None)
                    cold_cache[match[1]] = monthly
                candidate = _hydrate_candidate(candidate_path, candidate, cold_cache)
            if cold_detail or indexed is not None:
                row = candidate.to_record()
            contribution = _RetentionPins(pins.home) if indexed is not None else pins
            yield from contribution.collect_steps(row, candidate_path)
            if indexed is not None:
                indexed.record(contribution, actions, errors, cold_detail)
            yield 1
        if (indexed := self.candidate_index) is not None:
            if indexed.pending or len(indexed.facts) != indexed.count:
                raise ValueError("candidate projection incomplete")
            indexed.pending.clear()
            pins.ids.update(indexed.ids)
            pins.paths.update(indexed.paths)
            actions = list(chain.from_iterable(indexed.actions.values()))
            errors = list(chain.from_iterable(indexed.errors.values()))
        # 同一次有界来源读取已得到完整摘要；不能为每个删除动作再同步hash整份旧JSONL。
        digest = self.sources[candidate_path][1]
        fingerprint = digest.hex() if digest is not None else "missing"
        for index, action in enumerate(actions):
            actions[index] = replace(action, authority_fingerprint=fingerprint)
            yield 1
        return tuple(actions), tuple(errors)

    # 返回值表示本次是否借用了运行库终态（外部状态）；这类单元跨周期不复用。
    def _task_unit(self, pins, base, policy):
        work = base / "work"
        external = False
        path = work / "state.json"
        self.task_state_parents.add(work)
        try:
            self._check_parents(work)
        except FileNotFoundError:
            stamp = None
        else:
            stamp = self._stamp(work)
        if stamp is not None and not stat.S_ISDIR(stamp[2]):
            raise OSError(22, "unsafe task state parent", str(work))
        self._remember(work, stamp, None)
        self._remember_scope(work, "settled")
        state_stamp = self._stamp(path) if stamp is not None else None
        if state_stamp is None:
            from ..user_space.run_workspace import unwritten_workspace_state

            self._remember(path, None, None)
            yield 1
            frozen = work / "run_workspace.json"
            if stamp is None or not frozen.is_file():
                return external
            try:
                initial = unwritten_workspace_state(path, owner=pins.home, missing_ok=True)
            # keep: 冻结身份损坏只保护本目录并报告，不能影响其余工作区的留存。
            except (OSError, ValueError, RecursionError) as exc:
                self.context.errors.append(MemoryRetentionError(
                    "MEMORY_RETENTION_TASK_STATE_INVALID", str(frozen), f"{type(exc).__name__}: {exc}"))
                pins.paths.add(base.resolve(strict=False))
                return True
            if not initial:
                return external
            rows = (initial,)
        else:
            rows = self._rows(path, required=True)
        for row in rows:
            if row is None:
                yield 1
                continue
            status = str(row.get("status") or "").upper()
            if state_stamp is None or (state_stamp[3] == 0 and self.sources[path][0] == state_stamp):
                # 预览读到的是临时保护状态，不能让下一轮沿用它而跳过真实修复。
                external = True
                if self.context.discovery_context is not None and row["task_id"] not in policy.legal_hold_task_ids:
                    self.context.workspace_repairs[path, row["task_id"], row["primary_run_id"]] = None
            consulted = (status == "RUNNING" and path.is_relative_to(pins.home / "runs")
                         and row.get("task_id") not in policy.legal_hold_task_ids)
            external |= consulted
            reconciled = consulted and runtime_terminal(self.home, path.parent.parent, row, self.now) is not None
            if reconciled or status not in TASK_TERMINAL_STATUSES or row.get("task_id") in policy.legal_hold_task_ids:
                if not reconciled:
                    pins.paths.add(path.parent.parent.resolve(strict=False))
                yield from pins.collect_steps(row, path)
            updated = _timestamp(row.get("updated_at"))
            if (policy.completed_task_days > 0 and status in TASK_TERMINAL_STATUSES and updated is not None):
                if updated < self.now.timestamp() - policy.completed_task_days * _DAY_SECONDS:
                    yield from self._completed_task_children(pins, base)
                else:
                    external = True  # 下轮越过保留期限时要建立旧子树证明。

            yield 1
        return external

    def _completed_task_children(self, pins, base):
        agents = base / "work/agents"
        generation = task_children_generation(base)
        children = set()
        with closing(self._entries(agents)) as entries:
            for child, directory in entries:
                yield 1
                if child is None or not directory:
                    continue
                with closing(self._rows(child / "canonical_state.json")) as rows:
                    for row in rows:
                        yield 1
                        if row is None:
                            continue
                        if row.get("id") != child.name:
                            return
                        children.add(child.name)
                if child.name not in children:
                    return
        if task_children_generation(base) != generation:
            raise _PinReadChanged(11, "completed task children changed", str(agents))
        pins.completed_task_children[base] = (generation, frozenset(children))

    def _kept_thread_body(self, path):
        found = self.kept_files.read_with_stat(path)
        if found is None:
            raise _PinReadChanged(11, "thread disappeared during scan", str(path))
        raw, info = found
        remaining = info.st_size
        while remaining:
            size = min(remaining, self.budget.max_bytes - self.budget.size)
            self.budget.charge(size=size)
            remaining -= size
            if remaining:
                yield
        if self.reading_unit.kind == "thread":
            self._remember(path, reference_pins._metadata_stamp(replace(info, st_mtime_ns=0)), None)
            self.post_scopes[path] = "settled"
        return raw

    def _kept_threads(self, directory, outer_pins, initial=None):
        stamp, first_page = initial or (self._check_parents(directory) or self._stamp(directory), None)
        dir_key, table = str(directory), self.thread_pins
        for key in [k for k, v in table.pages.items() if k[0] == dir_key and v[0] != stamp]:
            table.retire_born(table.pages.pop(key)[4])
        start_slot, after, seen, index, checked = table.slots.setdefault(dir_key, self.page_slot), "", 0, 0, {}
        while True:
            page_after, slot, index = after, start_slot + index, index + 1
            mem = table.pages.get((dir_key, page_after))
            use_mem = bool(mem and not mem[5] and all(_resolution_unchanged(r, checked) for r in mem[6]))
            if mem and not use_mem:
                table.retire_born(table.pages.pop((dir_key, page_after))[4])
            if use_mem:
                _, after, complete, seen, _, _, all_res = mem
                self._remember_directory_position(directory, False, seen)
                yield min(RETENTION_SCAN_SLICE_ENTRIES, self.budget.max_entries - self.budget.entries)
            else:
                pins, saved = _RetentionPins(Path(self.home.owner_home_dir)), None
                source = hashlib.sha256(json.dumps((self.page_epoch, dir_key, stamp, page_after)).encode()).digest()
                if self.page_epoch != self.token:
                    if self.budget.size * 2 >= self.budget.max_bytes:
                        yield 0
                    with self.kept_files.read_leaf(pins.home, "user") as db:
                        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='retention_pin_steps'").fetchone():
                            saved = db.execute("SELECT digest,page FROM retention_pin_steps WHERE slot=? AND source=?", (slot, source)).fetchone()
                    if saved := (saved if saved and len(saved[1]) <= self.budget.max_bytes else None):
                        self.budget.charge(size=len(saved[1]))
                if saved:
                    if hashlib.sha256(source + saved[1]).digest() != saved[0]:
                        raise ValueError(f"thread proof page {slot} damaged in {directory}")
                    after_s, complete_s, seen_s, ids, paths, checkpoints, raw_res = json.loads(saved[1])
                    res = tuple(map(tuple, raw_res))
                    if all(_resolution_unchanged(r, checked) for r in res):
                        after, complete, seen = after_s, complete_s, seen_s
                        for s, v in ((pins.ids, ids), (pins.paths, paths), (pins.resolutions, res)):
                            s.update(v)
                        self._remember_directory_position(directory, False, seen)
                        yield min(RETENTION_SCAN_SLICE_ENTRIES, self.budget.max_entries - self.budget.entries)
                    else:
                        saved = None
                if not saved:
                    names, complete = (first_page if page_after == "" and first_page is not None else _kept_directory_page(directory, "*.json", after=after, limit=RETENTION_SCAN_SLICE_ENTRIES))
                    first_page = None
                    if not names:
                        break
                    checkpoints, page_bytes = [], 0
                    for pos, name in enumerate(names):
                        raw = yield from self._kept_thread_body(directory / name)
                        page_bytes, seen = page_bytes + len(raw), seen + 1
                        self._remember_directory_position(directory, False, seen)
                        if thread_id := (yield from self._thread_row(pins, directory / name, json.loads(raw.decode("utf-8")))):
                            checkpoints.append(thread_id)
                        after = name
                        if pos + 1 < len(names) and (page_bytes * 2 >= self.budget.max_bytes or self.budget.size >= self.budget.max_bytes):
                            complete = False
                            break
            if self._stamp(directory) != stamp:
                raise _PinReadChanged(11, "thread family changed during scan", str(directory))
            if not use_mem:
                if self.context.discovery_context is not None and (pending := retention_scan_budget.pin_pages.get()) is not None and pending.root == pins.home:
                    if not saved:
                        page = json.dumps((after, complete, seen, tuple(pins.ids), tuple(pins.paths.values), checkpoints, tuple(pins.resolutions))).encode()
                        pending.rows.append((slot, source, hashlib.sha256(source + page).digest(), page))
                    self.page_slot = max(self.page_slot, slot + 1)
                for thread_id in checkpoints:
                    yield from self._checkpoint_rows(pins, thread_id)
                born = yield from table.put(pins)
                table.pages[dir_key, page_after] = (stamp, after, complete, seen, born, tuple(checkpoints), all_res := tuple(pins.resolutions))
            outer_pins.resolutions.update(all_res)
            if complete:
                break
            yield 1
        self._remember(directory, stamp, None)
        self.post_scopes[directory] = "settled"
        return table

    def _thread_unit(self, pins, path):
        for row in self._rows(path, required=True):
            if row is None:
                yield 1
            elif thread_id := (yield from self._thread_row(pins, path, row)):
                yield from self._checkpoint_rows(pins, thread_id)

    def _thread_row(self, pins, path, row):
        if not isinstance(row, dict):
            raise ValueError("pin source requires exactly one object")
        thread = ConversationThread.from_dict(row)
        if not thread.thread_id or thread.thread_id != path.stem:
            raise ValueError("pin thread identity mismatches")
        yield from pins.collect_steps(row, path)
        yield 1
        return thread.thread_id if thread.compact_checkpoint_id else None

    def _checkpoint_rows(self, pins, thread_id):
        checkpoint = _PinLeaf(self.checkpoint, f"{thread_id}.jsonl")
        pins.paths.add(checkpoint.resolve(strict=False))
        for item in self._rows(checkpoint, required=True):
            if item is not None:
                yield from pins.collect_steps(item, checkpoint)
            yield int(item is not None)
            del item

    def _curator_run_unit(self, pins, path):
        for row in self._rows(path, required=True):
            if row is not None:
                yield from pins.collect_steps(row, path)
                warnings = row.get("warnings", ())
                if isinstance(warnings, (list, tuple)) and any(isinstance(value, str)
                    and value.startswith((_CURSOR_CHECKPOINT, _CURSOR_DELTA)) for value in warnings):
                    pins.paths.add(path.resolve(strict=False))
            yield int(row is not None)

    def _curator_state_unit(self, pins, path):
        state = MemoryCuratorState()
        for row in self._rows(path):
            if row is not None:
                yield from pins.collect_steps(row, path)
                try:
                    state = MemoryCuratorState.from_dict(row)
                except (TypeError, ValueError):
                    state = None
            yield 1
        return state


def _budgeted_pin_projection(context):
    owner = Path(context.home.owner_home_dir)
    cursor = context.scan_cursor.get(_PIN_CURSOR_KEY, {})
    if isinstance(cursor, dict) and cursor.get("phase") == "retire_pages":
        context.scan_cursor.pop(_PIN_CURSOR_KEY, None)
        return (None, False) if _drain_pin_pages(context, owner) else ((_RetentionPins(owner), True), True)
    token = cursor.get("token") if isinstance(cursor, dict) else None
    snapshot = _admit_pin_projection(context, owner, token)
    if snapshot is None:
        context.scan_partial = True
        return None, False
    before_cursor = deepcopy(context.scan_cursor)
    before_errors = len(context.errors)
    try:
        with snapshot.lock:
            with _PIN_BUILDS_LOCK:
                retained = _PIN_BUILDS.get(owner) is snapshot
            if not retained or snapshot.closed:
                context.scan_partial = True
                return None, False
            continuation = snapshot.phase == "discovery"
            snapshot.budget = context.scan_budget
            snapshot.context = context
            stop = _PIN_MAINTENANCE_STOP.get()
            try:
                # 维护拍条目或字节先到界可接一片，仍共用原期限，留出本拍收尾的时间。
                while True:
                    snapshot.slices += 1
                    before = snapshot.pacing(False)["progress"]
                    protection = snapshot.current(context.errors)
                    if (stop is None or stop.is_set() or protection is not None or snapshot.pacing_invalidations
                            or snapshot._change_unreported or snapshot.pacing(False)["progress"] <= before):
                        break
                    if (snapshot.budget is not context.scan_budget
                            or retention_scan_budget.time.monotonic() >= snapshot.budget.deadline):
                        break
                    snapshot.budget = replace(snapshot.budget, entries=0, size=0)
            finally:
                # S2-3h：已发布投影同时登记给执行端；发现只随规划切片推进，本片结束即解除对本规划上下文的绑定，
                #   执行端借用同一投影完成复核时不会在已返回的规划上下文上续发现、改写其游标。
                context.discovery_context = None
            with _PIN_BUILDS_LOCK:
                retained = _PIN_BUILDS.get(owner) is snapshot
            if not retained:
                context.scan_cursor.clear()
                context.scan_cursor.update(before_cursor)
                del context.errors[before_errors:]
                context.scan_partial = True
                return None, False
            context.pin_projection = snapshot
            if protection is not None:
                context.errors.extend(snapshot.candidate_errors)
            stale, hot = snapshot._unresolved()
            context.scan_cursor[_PIN_CURSOR_KEY] = {
                "token": snapshot.token, "phase": snapshot.phase, "steps": snapshot.progress_steps,
                "sources": len(snapshot.sources), "slice_entries": snapshot.budget.entries,
                "slice_bytes": snapshot.budget.size, "units": len(snapshot.units), "stale": stale, "hot": hot,
                "pacing": snapshot.pacing(stale or hot),
                **({"page_epoch": snapshot.page_epoch} if snapshot.page_slot or snapshot.page_epoch != snapshot.token else {}),
                **({"changed": snapshot.last_change} if snapshot.last_change else {}),
            }
            snapshot._change_unreported = False  # The natural budget boundary may already have reported it.
    except (CandidateStoreCorruptError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        with _PIN_BUILDS_LOCK:
            _unregister_pin_build(owner, snapshot)
        snapshot.close()
        context.scan_cursor.pop(_PIN_CURSOR_KEY, None)
        if isinstance(exc, _PinReadChanged):
            for key in tuple(context.scan_cursor):
                if isinstance(key, str) and key.startswith(("conversation:", "snapshot:")):
                    context.scan_cursor.pop(key)
            # 任一代次变化均在后续预算切片重新开始，严禁在暂停前退回同步无预算全扫。
            changed = Path(exc.filename) if exc.filename else None
            source = (str(changed.relative_to(owner)) if changed is not None and changed.is_relative_to(owner)
                      else str(changed or ""))
            context.scan_cursor[_PIN_CURSOR_KEY] = {
                "phase": "restart_required", "completed_steps": snapshot.progress_steps,
                "pacing": snapshot.pacing(True, restart_source=changed),
                "change": {"code": "MEMORY_RETENTION_PIN_SOURCE_CHANGED", "source": source,
                           "reason": exc.strerror or type(exc).__name__, "side_effects": "not_started"},
            }
            context.scan_partial = True
            return None, False
        context.errors.append(_pin_source_error(exc))
        return (_RetentionPins(owner, complete=False), False), False
    except Exception:
        # 双轨审查 B-P2-5：其余异常（如超深嵌套 JSON 的 RecursionError）同样退休本次构建，与 current_retention_pins
        #   同口径，不把已死的生成器留在 _PIN_BUILDS 里让该 owner 一直拿不到发布。
        with _PIN_BUILDS_LOCK:
            _unregister_pin_build(owner, snapshot)
        snapshot.close()
        raise
    if protection is None:
        context.scan_partial = True
    return protection, continuation


def _admit_pin_projection(context, owner, token):
    candidate = None
    roots = context.conversation_roots if context.requested_roots is None else context.requested_roots
    chunk = getattr(context.config, "memory_reference_pin_chunk_bytes", reference_pins._PIN_SOURCE_CHUNK_BYTES)
    for attempt in range(2):
        retired = []
        probe = None
        with _PIN_BUILDS_LOCK:
            capacity = _pin_capacity()
            # 只有配置缩容可淘汰；优先保留本次要借用的resident。
            while len(_PIN_BUILDS) > capacity:
                victim = next(iter(_PIN_BUILDS))
                if victim == owner:
                    _PIN_BUILDS.move_to_end(victim)
                    victim = next(iter(_PIN_BUILDS))
                _retire_pin_build(_PIN_BUILDS.pop(victim), retired)
            snapshot = _PIN_BUILDS.get(owner)
            if snapshot is not None and (snapshot.closed or snapshot.token != token or snapshot.requested_roots != roots
                                         or snapshot.contents["chunk_bytes"] != chunk):
                _retire_pin_build(_PIN_BUILDS.pop(owner), retired)
                snapshot = None
            # 停放的同owner构建器只在同令牌、同根、同块大小时续跑；否则其进度已不可信，直接退休。
            parked = _PARKED_PIN_BUILDS.pop(owner, None) if snapshot is None else None
            if parked is not None and (parked.closed or parked.token != token or parked.requested_roots != roots
                                       or parked.contents["chunk_bytes"] != chunk):
                _retire_pin_build(parked, retired)
                parked = None
            available = len(_PIN_BUILDS) < capacity
            if snapshot is None and not available and attempt == 0:
                available = _park_pin_build(capacity, retired)
                if not available:
                    probe_owner = next(iter(_PIN_BUILDS))
                    probe = (probe_owner, _PIN_BUILDS[probe_owner])
                    _PIN_BUILDS.move_to_end(probe_owner)
            if parked is not None:
                if available:
                    parked.slices = 0
                    _PIN_BUILDS[owner] = snapshot = parked
                else:
                    _PARKED_PIN_BUILDS[owner] = parked
        for old in retired:
            old.close()
        if snapshot is not None:
            return snapshot
        if available:
            candidate = _PinProjection(context)
            _seed_pin_projection(candidate, owner)
            resume = _snapshot_lock_resume(context) if token is not None else None
            with _PIN_BUILDS_LOCK:
                if owner not in _PIN_BUILDS and len(_PIN_BUILDS) < _pin_capacity():
                    _PIN_BUILDS[owner] = candidate
                    # 进程状态丢失后旧发现动作也丢失，保守重新发现；旧版无pin token的输入续点保持原合同。
                    if token is not None:
                        candidate.page_epoch = context.scan_cursor[_PIN_CURSOR_KEY].get("page_epoch", candidate.token)
                        for key in tuple(context.scan_cursor):
                            if key == _PIN_CURSOR_KEY or key.startswith(("conversation:", "snapshot:")):
                                context.scan_cursor.pop(key)
                        if resume is not None:
                            key, after = resume
                            context.scan_cursor[key] = {"after": after}
                    return candidate
            candidate.close()
            return None
        if probe is None:
            return None
        probe_owner, resident = probe
        try:
            stamp = resident._stamp(probe_owner)
            policy_path = Path(resident.home.owner_retention_json)
            policy_stamp = resident._stamp(policy_path)
            policy, error = _load_policy(policy_path)
            retire = (resident.closed or stamp is None or not stat.S_ISDIR(stamp[2]) or error is not None or policy is None
                      or policy_stamp is None or not stat.S_ISREG(policy_stamp[2])
                      or policy.legal_hold or not policy.maintenance_enabled or policy.maintenance_interval_seconds == 0)
        except (OSError, ValueError, TypeError):
            retire = True
        removed = []
        if retire:
            with _PIN_BUILDS_LOCK:
                if _PIN_BUILDS.get(probe_owner) is resident:
                    _retire_pin_build(_PIN_BUILDS.pop(probe_owner), removed)
        for old in removed:
            old.close()
    return None


# LLM: 调用方持_PIN_BUILDS_LOCK；只停放已用满时间片且此刻无人持锁的构建器，用片最多者先让；
#   生成器与单元原样保留供同令牌续跑，缓存FD立即关闭（_chunks从不跨暂停持FD）。
# 函数用途: 槽位已满时按时间片腾出一个构建器槽位，返回是否腾出。
def _park_pin_build(capacity, retired):
    eligible = sorted(((build.slices, key) for key, build in _PIN_BUILDS.items()
                       if build.slices >= _PIN_SLOT_QUANTUM_SLICE_COUNT), key=lambda item: item[0], reverse=True)
    for _, key in eligible:
        build = _PIN_BUILDS[key]
        if not build.lock.acquire(blocking=False):
            continue
        try:
            del _PIN_BUILDS[key]
            reference_pins._close_source_descriptors(build.contents["fds"])
            _PARKED_PIN_BUILDS[key] = build
            while len(_PARKED_PIN_BUILDS) > capacity:
                _retire_pin_build(_PARKED_PIN_BUILDS.popitem(last=False)[1], retired)
        finally:
            build.lock.release()
        return True
    return False


# LLM: 只非阻塞借用同owner已发布投影的单元表；根、策略或块大小不同则从头构建，借不到锁不等待。
# 函数用途: 新规划周期复用上一周期已证实的单元贡献，只重读变化单元。
def _seed_pin_projection(projection, owner):
    with _PIN_BUILDS_LOCK:
        seed = _CURRENT_PIN_BUILDS.get(owner)
    if seed is None or seed is projection or not seed.lock.acquire(blocking=False):
        return
    try:
        if (not seed.closed and seed.context is not None and seed.requested_roots == projection.requested_roots
                and seed.context.policy == projection.context.policy
                and seed.contents["chunk_bytes"] == projection.contents["chunk_bytes"]):
            projection._seed(seed)
    finally:
        seed.lock.release()


def _pin_capacity():
    # CLI尚未登记全局并发槽位时仍采用唯一配置默认值，显式capacity=1不会被默认下限盖掉。
    # S5-A：字段默认已是 auto，取该键的现值（auto 的下限）。
    from ..common.capacity_profile import capacity_floor

    return cache_capacity.resident_owners(0) or capacity_floor("owner_agent_pool_max_agents")


def _discovery_pending(cursor):
    return any(isinstance(key, str) and key.startswith(("conversation:", "snapshot:")) and not (
        isinstance(value, dict) and value.get("retry") is True) for key, value in cursor.items())


def _drain_pin_pages(context, owner: Path) -> bool:
    from ..user_space import kept_files
    if (pending := retention_scan_budget.pin_pages.get()) is None or pending.root != owner or not kept_files.db_path_for_root(owner, "user").is_file():
        return False
    with kept_files.read_leaf(owner, "user") as db:
        rem = db.execute("SELECT count(*) FROM (SELECT 1 FROM retention_pin_steps LIMIT ?)", (RETENTION_SCAN_SLICE_ENTRIES + 1,)).fetchone()[0] if db.execute("SELECT 1 FROM sqlite_schema WHERE name='retention_pin_steps'").fetchone() else 0
    pending.retire |= bool(rem)
    if more := rem > RETENTION_SCAN_SLICE_ENTRIES:
        context.scan_partial, context.scan_cursor[_PIN_CURSOR_KEY] = True, {"phase": "retire_pages"}
    return more


def _finish_pin_cycle(context):
    if context.scan_budget is None or context.pin_projection is None:
        return True
    pending = not context.pin_projection.discovery_done or _discovery_pending(context.scan_cursor)
    with _PIN_BUILDS_LOCK:
        owner = Path(context.home.owner_home_dir)
        snapshot = _PIN_BUILDS.get(owner)
        if snapshot is not context.pin_projection:
            context.scan_partial = True
            return False
        if not pending:
            _PIN_BUILDS.pop(owner)
    if pending:
        context.scan_partial = True
        # S2-3h：发现跨片未完时，已发现的动作当片就交给执行器；投影一发布就登记给执行端（仍留在规划表续发现），
        #   执行端复核这份刚核验过的投影，不在执行表里另建第二份全量投影。
        _hand_over_pin_projection(owner, snapshot, planning=True)
        return True
    context.scan_cursor.pop(_PIN_CURSOR_KEY, None)
    stale, hot = snapshot._unresolved()
    if stale or hot:
        # 游标不含顶层续读 token；pacing 只给调度识别同源停滞，未决引用仍阻止删除。
        context.scan_partial = True
        pacing = snapshot.pacing(stale or hot)
        context.scan_cursor[_PIN_CURSOR_KEY] = {"phase": "hot", "units": len(snapshot.units), "stale": stale,
                                                "hot": hot, "changed": snapshot.last_change}
        if pacing["stale_source"]:
            context.scan_cursor[_PIN_CURSOR_KEY]["pacing"] = pacing
    else:
        _drain_pin_pages(context, owner)
    # 将已完整核验的规范投影交给执行端；执行前仍走有界代次复核，避免重复解析整份候选库。
    _hand_over_pin_projection(owner, snapshot, planning=False)
    return True


# LLM: planning=True 时投影仍在规划表续发现，执行表只多登记同一对象；整轮结束（planning=False）才只归执行端。
#   执行前的分片复核可能长于一轮规划：旧投影正在核验且根/策略/块大小一致时保留旧投影，新规划不得抹掉其已核进度；
#   旧投影仍须自行通过完整来源代次门，不能以新规划为其补签complete。
# 函数用途: 把规划端已发布的引用投影交给执行端。
def _hand_over_pin_projection(owner, snapshot, *, planning):
    retired = []
    with _PIN_BUILDS_LOCK:
        old = _CURRENT_PIN_BUILDS.pop(owner, None)
        if (old is not None and old is not snapshot and not old.closed and old.value is None
                and old.pending is not None and old.phase == "verify"
                and old.requested_roots == snapshot.requested_roots
                and old.context.policy == snapshot.context.policy
                and old.contents["chunk_bytes"] == snapshot.contents["chunk_bytes"]):
            if not planning:
                _retire_pin_build(snapshot, retired)
            snapshot = old
        elif old is not None and old is not snapshot:
            _retire_pin_build(old, retired)
        while len(_CURRENT_PIN_BUILDS) >= _pin_capacity():
            _, old = _CURRENT_PIN_BUILDS.popitem(last=False)
            _retire_pin_build(old, retired)
        _CURRENT_PIN_BUILDS[owner] = snapshot
    for old in retired:
        old.close()


# LLM: 规划与执行共享同一已发布投影后，一个对象可同时登记在规划/执行/停放表；调用方持_PIN_BUILDS_LOCK并已把它
#   移出所在表，其他表仍登记着就只摘引用，最后一个移除者才关闭，任何表里都不留已关闭的投影。
# 函数用途: 把已摘下的引用投影加入待关闭表（仍被其他表登记的除外）。
def _retire_pin_build(build, retired):
    owner = Path(build.home.owner_home_dir)
    if all(registry.get(owner) is not build for registry in (_PIN_BUILDS, _CURRENT_PIN_BUILDS, _PARKED_PIN_BUILDS)):
        retired.append(build)


# LLM: 生成器异常后同一投影已不可续：规划、执行、停放表里一并摘除，另一端不再借用已断的生成器；调用方持锁后关闭。
# 函数用途: 从全部登记表摘除一个出错的引用投影。
def _unregister_pin_build(owner, build):
    for registry in (_PIN_BUILDS, _CURRENT_PIN_BUILDS, _PARKED_PIN_BUILDS):
        if registry.get(owner) is build:
            registry.pop(owner)


def release_owner_pin_builds(owner_home) -> None:
    """本户引用构建或维护轮结束、退避、换代后，立刻从三张表摘除并关闭释放整张引用图。"""
    root = Path(owner_home)
    resolved = root.resolve()
    keys = (root,) if resolved == root else (root, resolved)
    retired = []
    with _PIN_BUILDS_LOCK:
        candidates = {}
        for key in keys:
            for registry in (_PIN_BUILDS, _CURRENT_PIN_BUILDS, _PARKED_PIN_BUILDS):
                build = registry.get(key)
                if build is not None:
                    candidates[id(build)] = build
        for build in candidates.values():
            if not build.lock.acquire(blocking=False):
                continue
            try:
                for key in keys:
                    _unregister_pin_build(key, build)
                _retire_pin_build(build, retired)
            finally:
                build.lock.release()
    for old in retired:
        old.close()


def _active_pin_projection(owner_home: Path):
    root = Path(owner_home)
    resolved = root.resolve()
    keys = (root,) if resolved == root else (resolved, root)
    with _PIN_BUILDS_LOCK:
        for key in keys:
            snapshot = _CURRENT_PIN_BUILDS.get(key)
            if snapshot is not None and not snapshot.closed:
                return snapshot
    return None


def owner_local_store_round(owner_home: Path):
    snapshot = _active_pin_projection(owner_home)
    return None if snapshot is None else snapshot.local_store_round


def set_owner_local_store_round(owner_home: Path, state) -> None:
    snapshot = _active_pin_projection(owner_home)
    if snapshot is not None:
        snapshot.local_store_round = state


# LLM: 共用法律保留和终态输入；仅会话扫描消费共享预算，不以mtime预筛线程权威。
# 函数用途: 汇总工具正文、子代理临时目录、候选和完整会话动作。
def _protected_runtime_actions(
    context: _RetentionScanContext,
    selected_task_roots: frozenset[Path],
    protection,
) -> list[MemoryRetentionAction]:
    common = {
        "home": context.home,
        "policy": context.policy,
        "held_task_ids": context.held_task_ids,
        "selected_task_roots": selected_task_roots,
        "now": context.now,
        "errors": context.errors,
    }
    actions = _tool_output_actions(**common, pinned_ids=protection[0].ids)
    actions.extend(_subagent_scratch_actions(**common, pinned_ids=protection[0].ids))
    if context.pin_projection is not None:
        actions.extend(context.pin_projection.candidate_actions)
    actions.extend(
        _conversation_actions(
            home=context.home,
            policy=context.policy,
            held_task_ids=context.held_task_ids,
            roots=context.conversation_roots,
            now=context.now,
            errors=context.errors,
            context=context,
        ) if context.scan_budget is None else ()
    )
    return actions


# LLM: 仅临时缓存按mtime规划；记忆和Compact不是年龄清理对象，策略兼容字段仍保留。
# 函数用途: 汇总临时文件按龄动作与记录级安全审计整理。
def _aged_file_actions(
    context: _RetentionScanContext,
    selected_task_roots: frozenset[Path],
    protection: tuple[_RetentionPins, bool],
) -> list[MemoryRetentionAction]:
    home = context.home
    policy = context.policy
    # memory/daily和memory/curator/runs是记忆资产，永不按mtime删除；旧策略键仅用于兼容（#178）。
    # O/compact保存活线程可达的CoW节点及检查点副本，mtime不表示存活；由W3按可达性回收。
    categories = (
        # LLM: audit 类别本次一律跳过。类别名与实际数据不符——O/audit/*.jsonl 是主代理每轮的记忆归档
        #   原始事件，Curator 要读，不是审计日志；直接删不可恢复。等存储登记表定了语义再处理
        #   （dev 2026-09-28 裁定）。
        # ("audit", Path(home.owner_audit_dir), policy.audit_days, "*.jsonl"),
        ("cache", Path(home.owner_cache_dir), policy.cache_days, "*"),
        ("tmp", Path(home.owner_tmp_dir), policy.tmp_days, "*"),
    )
    actions: list[MemoryRetentionAction] = []
    for category, root, days, pattern in categories:
        actions.extend(
            _expired_file_actions(
                category=category,
                root=root,
                days=days,
                pattern=pattern,
                now=context.now,
                excluded_roots=selected_task_roots,
                errors=context.errors,
                protection=None,
            )
        )
    actions.extend(_security_audit_actions(home, policy.security_audit_days, context.now, context.errors))
    return actions


# LLM: 仅处理原写入器的两个owner内规范安全审计文件；不扫描raw audit/，不按文件mtime删除整份混龄账本。
# 函数用途: 封存段按日期整段回收，仅小活动文件规划兼容压缩。
def _security_audit_actions(home, days, now, errors):
    if days <= 0:
        return []
    cutoff = now.timestamp() - days * _DAY_SECONDS
    cutoff_day = datetime.fromtimestamp(cutoff, tz=timezone.utc).date().isoformat()
    actions = []
    for path in security_audit_paths(home):
        try:
            for segment in audit_segment_paths(path):
                if audit_segment_day(segment) < cutoff_day:
                    actions.append(_action(category="security_audit", operation="delete_file", path=segment,
                        reason=f"older_than_{days}_days", proof=_ActionProof(
                            source_fingerprint=security_audit_segment_fingerprint(segment), cutoff_timestamp=cutoff)))
            try:
                snapshot = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if snapshot.st_size >= STORAGE_LANE_SLICE_BYTES:
                continue
            digest = security_audit_prefix_fingerprint(path, snapshot=snapshot)
            _content, removed = security_audit_content(path, cutoff, snapshot=snapshot)
            if not removed:
                continue
            actions.append(_action(category="security_audit", operation="security_audit_compact", path=path,
                reason=f"older_than_{days}_days", proof=_ActionProof(
                    source_fingerprint=digest, cutoff_timestamp=cutoff)))
        except (OSError, ValueError):
            errors.append(_state_error("MEMORY_RETENTION_SECURITY_AUDIT_UNREADABLE", path))
    return actions


# LLM: 路径与runtime_paths、interaction_actor_audit现有生产写入器一致；自定义外部audit路径不由retention猜测或扫描。
# 函数用途: 返回默认特权工具与交互事件的安全审计文件，不混入策展原料。
def security_audit_paths(home):
    return (Path(home.owner_logs_dir) / "audit" / "audit.jsonl", Path(home.owner_audit_log_jsonl))


# LLM: 保留未知/坏JSON行及原字节排版；读取上限固定为开始长度，正常追加不使既有前缀失效。
# 函数用途: 计算安全审计保留内容与实际删除行数，扫描和锁内执行共用。
def security_audit_content(path, cutoff, *, snapshot=None):
    kept, removed = [], 0
    with _security_audit_prefix_source(path, snapshot) as (source, before):
        remaining = before.st_size
        while remaining:
            raw = source.readline(remaining)
            if not raw:
                raise OSError("security audit truncated while reading")
            remaining -= len(raw)
            text = raw.decode("utf-8")
            try:
                row = json.loads(text)
            except ValueError:
                row = None
            stamp = _timestamp(row.get("timestamp")) if isinstance(row, dict) else None
            if stamp is not None and stamp < cutoff:
                removed += 1
            else:
                kept.append(text)
    return "".join(kept), removed


def security_audit_segment_fingerprint(path):
    """封存段不再改写，以文件身份摘要复核删除，扫描不打开正文。"""
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "unreadable"
        return hashlib.sha256(repr((path.name, _file_identity(info))).encode("utf-8")).hexdigest()
    except FileNotFoundError:
        return "missing"


def _security_audit_prefix_current(before, current):
    if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
            or (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)
            or current.st_size < before.st_size):
        raise OSError("security audit replaced or truncated while reading")


@contextmanager
def _security_audit_prefix_source(path, snapshot=None):
    """同一 FD 与路径必须仍指向原 inode；增长仅允许在快照长度之外。"""
    with _fingerprint_source(path) as source:
        before = snapshot if snapshot is not None else os.fstat(source.fileno())
        _security_audit_prefix_current(before, os.fstat(source.fileno()))
        yield source, before
        _security_audit_prefix_current(before, os.fstat(source.fileno()))
        _security_audit_prefix_current(before, path.stat(follow_symlinks=False))


def security_audit_prefix_fingerprint(path, *, snapshot=None):
    """仅安全审计采用固定前缀摘要，通用文件指纹语义保持不变。"""
    try:
        with _security_audit_prefix_source(path, snapshot) as (source, before):
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                chunk = source.read(min(65536, remaining))
                if not chunk:
                    raise OSError("security audit truncated while fingerprinting")
                digest.update(chunk)
                remaining -= len(chunk)
        return digest.hexdigest()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


# LLM: 快照仍走原回收主链；预算片未掌握完整剩余引用时不规划清单，不能把部分视图当全域无人引用。
#   快照与工具清单一起规划：清单"还有没有人用"只由本轮不会被移走的剩余 .json 快照摘要里的
#   manifest_sha256（结构化字段）决定。先删快照、再按剩余引用删清单的次序由类别名保证——计划最后按
#   (category, path) 排序，context_bundle_snapshot 排在 tool_manifest 前面，执行时快照先走。
# 函数用途: 规划过期快照与无人引用的旧工具清单的回收动作（两者都走可恢复回收站）。
def _context_bundle_actions(context: _RetentionScanContext) -> list[MemoryRetentionAction]:
    base = Path(context.home.owner_home_dir) / "memory_archive" / "snapshots"
    snapshot_key = _scan_cursor_key(context.home, "snapshot", base / "context_bundles")
    resumed = bool(context.scan_cursor.get(snapshot_key))
    actions, kept = _snapshot_retention_actions(context, base / "context_bundles")
    # 续扫片无法证明此前保留快照的引用完整；等一次完整单片或非预算扫描再回收清单。
    if not context.scan_partial and not resumed:
        actions.extend(_manifest_retention_actions(context, base / "tool_manifests", kept))
    return actions


# LLM: 游标只用稳定的域前缀及owner相对根；显式外部根保留绝对身份，不把不同目录合并。
# 函数用途: 生成会话或快照扫描域的确定性续点键。
def _scan_cursor_key(home: object, kind: str, root: Path) -> str:
    try:
        identity = str(root.relative_to(Path(home.owner_home_dir)))
    except ValueError:
        identity = str(root)
    return f"{kind}:{identity}"


# 快照按相对路径字典序逐目录展开。目录名带分隔符参与排序，保证散放文件与目录前缀交错时仍与旧游标同序。
def _scan_entry_names(root: Path, *, recursive: bool, errors: list[MemoryRetentionError] | None = None,
                      after: str = ""):
    if not recursive:
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name.endswith(".json"):
                    yield entry.name
        return

    # LLM: 局部失败必须保留路径诊断并继续其他分支；没有错误收集方时仍显式抛错，不吞异常。
    # 函数用途: 登记无法枚举的快照分支，留给上层标记不完整并保护引用。
    def unreadable(error):
        if errors is None:
            raise error
        errors.append(_state_error("MEMORY_RETENTION_SCAN_UNREADABLE", Path(error.filename) if error.filename else root))

    pending = [""]
    while pending:
        prefix = pending.pop()
        if prefix and not prefix.endswith(os.sep):
            yield prefix
            continue
        directory = root / prefix
        try:
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "snapshot directory changed", str(directory))
            with os.scandir(directory) as entries:
                names = [prefix + entry.name + (os.sep if entry.is_dir(follow_symlinks=False) else "")
                         for entry in entries]
        except OSError as error:
            unreadable(error)
            continue
        pending.extend(sorted((name for name in names if name > after or
                               name.endswith(os.sep) and after.startswith(name)), reverse=True))


# 会话仍用 O(limit) 堆；快照按目录有序展开，读到窗口外第一个名字就停。超时保留未读窗口。
# 函数用途: 逐片返回候选路径并更新内存中的部分标记及续点，永不保存游标。
def _budgeted_scan_paths(context: _RetentionScanContext, root: Path, key: str, *, recursive: bool = False):
    budget = context.scan_budget
    cursor = context.scan_cursor.get(key)
    after = cursor.get("after", "") if isinstance(cursor, dict) else ""
    if not isinstance(after, str):
        after = ""
    limit = min(RETENTION_SCAN_SLICE_ENTRIES, max(0, budget.max_entries - budget.entries))
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise OSError("scan root is not a real directory")
    except FileNotFoundError:
        context.scan_cursor.pop(key, None)
        return
    except OSError:
        context.errors.append(_state_error("MEMORY_RETENTION_SCAN_UNREADABLE", root))
        context.scan_partial = True
        context.scan_cursor[key] = {"after": "", "retry": True}
        return
    if budget.exhausted():
        context.scan_partial = True
        context.scan_cursor[key] = cursor if isinstance(cursor, dict) and cursor.get("retry") is not True else {"after": after}
        return
    cached = cursor.get("window") if isinstance(cursor, dict) else None
    valid_cache = (isinstance(cached, list) and 0 < len(cached) <= RETENTION_SCAN_SLICE_ENTRIES + 1
                   and type(cursor.get("window_complete")) is bool
                   and all(isinstance(name, str) and name > after and not Path(name).is_absolute()
                           and ".." not in Path(name).parts and (recursive or Path(name).name == name)
                           for name in cached))
    error_count = len(context.errors)
    try:
        if valid_cache:
            selected = sorted(set(cached))
        elif recursive:
            selected = list(islice(_scan_entry_names(root, recursive=True, errors=context.errors, after=after),
                                   limit + 1))
        else:
            selected = heapq.nsmallest(limit + 1,
                (name for name in _scan_entry_names(root, recursive=False, errors=context.errors) if name > after))
    except OSError:
        context.errors.append(_state_error("MEMORY_RETENTION_SCAN_UNREADABLE", root))
        context.scan_partial = True
        context.scan_cursor[key] = {"after": "", "retry": True}
        return
    incomplete = len(context.errors) > error_count or bool(valid_cache and cursor.get("window_incomplete"))
    if incomplete:
        context.scan_partial = True
    complete_window = cursor["window_complete"] if valid_cache else len(selected) <= limit
    for index, name in enumerate(selected[:limit]):
        before = after
        if budget.exhausted():
            context.scan_partial = True
            context.scan_cursor[key] = {"after": after, "window": selected[index:], "window_complete": complete_window}
            if incomplete:
                context.scan_cursor[key]["window_incomplete"] = True
            return
        path = root / name
        try:
            info = path.lstat()
            if info.st_size > budget.max_bytes:
                budget.charge(entries=1)
                after = name
                context.errors.append(_state_error("MEMORY_RETENTION_SCAN_ENTRY_TOO_LARGE", path))
                continue
            if info.st_size > budget.max_bytes - budget.size:
                context.scan_partial = True
                context.scan_cursor[key] = {"after": after, "window": selected[index:], "window_complete": complete_window}
                if incomplete:
                    context.scan_cursor[key]["window_incomplete"] = True
                return
            budget.charge(entries=1, size=info.st_size)
            after = name
            if stat.S_ISLNK(info.st_mode):
                context.errors.append(_symlink_error(path))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
        except FileNotFoundError:
            budget.charge(entries=1)
            after = name
            continue
        except OSError:
            budget.charge(entries=1)
            after = name
            context.errors.append(_state_error("MEMORY_RETENTION_SCAN_UNREADABLE", path))
            continue
        yield path
        if context.retry_scan_path == path:
            context.retry_scan_path = None
            context.scan_partial = True
            context.scan_cursor[key] = {"after": before, "window": selected[index:], "window_complete": complete_window}
            if incomplete:
                context.scan_cursor[key]["window_incomplete"] = True
            return
    if len(selected) > limit or not complete_window:
        context.scan_partial = True
        context.scan_cursor[key] = {"after": after}
        if len(selected) > limit and valid_cache:
            context.scan_cursor[key].update(window=selected[limit:], window_complete=complete_window)
            if incomplete:
                context.scan_cursor[key]["window_incomplete"] = True
    elif incomplete:
        context.scan_cursor[key] = {"after": "", "retry": True}
    else:
        context.scan_cursor.pop(key, None)


def _snapshot_lock_parent(home, lock):
    """只认写者生成的日期和请求名；从本 owner 逐段固定目录，调用方关闭返回的 fd。"""
    owner = Path(home.owner_home_dir)
    parts = lock.relative_to(owner).parts
    body = lock.with_suffix("")
    if (len(parts) != 5 or parts[:3] != ("memory_archive", "snapshots", "context_bundles")
            or lock.suffix != ".lock" or body.suffix not in {".json", ".md"}
            or body.name.startswith(_CONTEXT_BUNDLE_LATEST_PREFIX) or body.name == "tombstone.json"
            or body.stem != safe_task_slug(body.stem, max_chars=120)
            or date.fromisoformat(parts[3]).isoformat() != parts[3]):
        raise ValueError("not a request snapshot lock")
    identities = []
    descriptor = open_directory_beneath(owner, parts[:-1], require_dir_fd=True, observations=identities)
    return descriptor, tuple(identities)


def _snapshot_lock_resume(context):
    """丢失内存投影后只借已落盘的孤锁位置，不借窗口、旧动作或引用证明；重建新投影。"""
    cursor = context.scan_cursor
    root = Path(context.home.owner_home_dir) / "memory_archive/snapshots/context_bundles"
    key = _scan_cursor_key(context.home, "snapshot", root)
    page = cursor.get(key)
    pins = cursor.get(_PIN_CURSOR_KEY)
    token = pins.get("token") if isinstance(pins, dict) else None
    if (not isinstance(page, dict) or set(page) != {"after"} or not isinstance(page["after"], str)
            or not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token)
            or pins.get("phase") != "discovery" or _EXECUTION_CURSOR_KEY in cursor
            or any(isinstance(name, str) and name.startswith("conversation:") for name in cursor)):
        return None
    after = page["after"]
    try:
        lock = root / after
        if after != str(lock.relative_to(root)):
            return None
        descriptor, identities = _snapshot_lock_parent(context.home, lock)
        os.close(descriptor)
        if (retention_scan_budget.load_scan_cursor(context.home) != cursor
                or file_fingerprint(Path(context.home.owner_retention_json)) != context.policy_fingerprint):
            return None
        descriptor, current = _snapshot_lock_parent(context.home, lock)
        os.close(descriptor)
        return (key, after) if current == identities else None
    except (OSError, ValueError):  # absent: a lock hint that no longer opens is no resume point; the scan rebuilds from the start
        return None


def _snapshot_lock_digest(identities, name, info):
    # 锁通常都是空文件；仅正文摘要不能区别刚刚换代的同名锁。
    return hashlib.sha256(repr((identities, name, _file_identity(info))).encode()).hexdigest()


def _snapshot_lock_proof(home, lock, current, *, moving=False):
    """预演只看元数据。搬移前须有原件，历史补扫只接不存在原件的旧锁。"""
    try:
        descriptor, identities = _snapshot_lock_parent(home, lock)
        try:
            info = os.stat(lock.name, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or current - info.st_mtime < _DAY_SECONDS:
                return ""
            try:
                body = os.stat(lock.stem, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                if moving:
                    return ""
            else:
                if not moving or not stat.S_ISREG(body.st_mode):
                    return ""
            return _snapshot_lock_digest(identities, lock.name, info)
        finally:
            os.close(descriptor)
    except (OSError, ValueError):
        return ""


def _is_iso_day(name: str) -> bool:
    if len(name) != 10 or name[4] != "-" or name[7] != "-":
        return False
    y, m, d = name[:4], name[5:7], name[8:10]
    if not (y.isascii() and y.isdigit() and m.isascii() and m.isdigit() and d.isascii() and d.isdigit()):
        return False
    year, month, day = int(y), int(m), int(d)
    if not (1 <= month <= 12):
        return False
    max_day = (
        31,
        29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
        31, 30, 31, 30, 31, 31, 30, 31, 30, 31,
    )[month - 1]
    return 1 <= day <= max_day


def _kept_snapshot_sha256(conn, family, key: str) -> str | None:
    row = conn.execute("SELECT body FROM kept_files WHERE family=? AND key=?", (family.name, key)).fetchone()
    return None if row is None else hashlib.sha256(family.plain(row[0])).hexdigest()


def _plan_kept_snapshot_row(
    context: _RetentionScanContext,
    actions: list[MemoryRetentionAction],
    kept: list[Path],
    path: Path,
    *,
    mtime_ns: int,
    cutoff: float,
    is_day_latest: bool,
    fingerprint_fn,
) -> None:
    keep = (
        path.name.startswith(_CONTEXT_BUNDLE_LATEST_PREFIX)
        or is_day_latest
        or (mtime_ns / 1_000_000_000) >= cutoff
        or _snapshot_task_held(context, path)
    )
    if keep:
        if path.suffix == ".json":
            kept.append(path)
        return
    digest = fingerprint_fn()
    if digest is None:
        return
    actions.append(
        _action(
            category="context_bundle_snapshot",
            operation="trash_file",
            path=path,
            reason=f"older_than_{_CONTEXT_BUNDLE_SNAPSHOT_DAYS}_days",
            destination=_trash_destination(
                context.home,
                category="context_bundle_snapshot",
                path=path,
                now=context.now,
            ),
            proof=_ActionProof(
                source_fingerprint=digest,
                cutoff_timestamp=cutoff,
            ),
        )
    )


# LLM: 快照范围 = memory_archive/snapshots/context_bundles/<日期>/ 下的 <请求>.json 与 .md；latest 副本
#   与每日最后一份快照永不参与删除（但它们的引用照算）。30 天内改过的都保留，进行中回合的快照天然安全；
#   命中 30 天的交给 trash_file 移进回收站，不做永久删除。清单引用只从"不会被移走的剩余 .json"里读，
#   被移走的那批不算。
# LLM: 预算模式先查键、正文大小和时间，按 8 MiB 字节预算裁片，只对要清的那一条读正文算摘要，不把整页正文
#   一次性拉进内存；单条超片预算的过期行在片首照样处理，保留可继续处理的路径。
# 函数用途: 扫描过期快照（数据库保管行与遗留散件），返回动作与本片保留的JSON引用来源。
def _snapshot_retention_actions(
    context: _RetentionScanContext,
    root: Path,
) -> tuple[list[MemoryRetentionAction], tuple[Path, ...]]:
    from ..user_space import kept_files
    from ..user_space.context_bundle import _kept_day_latest_bundle_path
    from ..user_space.kept_file_families import resolve_kept_path

    cursor_key = _scan_cursor_key(context.home, "snapshot", root)
    probe_ref = resolve_kept_path(root / "2000-01-01" / "probe.json")
    kept_ref = (
        probe_ref
        if probe_ref is not None and kept_files.is_family_marked(probe_ref.root, probe_ref.family)
        else None
    )
    if kept_ref is None and not root.exists():
        context.scan_cursor.pop(cursor_key, None)
        return [], ()
    cutoff = context.now.timestamp() - _CONTEXT_BUNDLE_SNAPSHOT_DAYS * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    kept: list[Path] = []

    if kept_ref is not None:
        raw_cursor = context.scan_cursor.get(cursor_key)
        disk_only = isinstance(raw_cursor, dict) and "kept_after" not in raw_cursor and bool(raw_cursor)
        if not disk_only:
            after_key = raw_cursor.get("kept_after", "") if isinstance(raw_cursor, dict) else ""
            if not isinstance(after_key, str):
                after_key = ""
            day_latest: dict[str, Path | None] = {}
            budget = context.scan_budget
            if budget is not None:
                if budget.exhausted():
                    context.scan_partial = True
                    context.scan_cursor[cursor_key] = {"kept_after": after_key}
                    return actions, tuple(kept)
                limit = min(RETENTION_SCAN_SLICE_ENTRIES, max(0, budget.max_entries - budget.entries))
                with kept_files._borrow_read_connection(kept_ref.root, "user") as conn:
                    rows = conn.execute(
                        f"SELECT key, {kept_ref.family.size_sql()}, mtime_ns FROM kept_files "
                        "WHERE family='user_context_bundle' AND key > ? ORDER BY key LIMIT ?",
                        (after_key, limit + 1),
                    ).fetchall()
                    for raw_key, raw_len, mtime_ns in rows[:limit]:
                        if budget.exhausted():
                            context.scan_partial = True
                            context.scan_cursor[cursor_key] = {"kept_after": after_key}
                            return actions, tuple(kept)
                        key_text = str(raw_key)
                        body_len = int(raw_len or 0)
                        if body_len > budget.max_bytes:
                            if budget.size > 0:
                                context.scan_partial = True
                                context.scan_cursor[cursor_key] = {"kept_after": after_key}
                                return actions, tuple(kept)
                            budget.charge(entries=1, size=budget.max_bytes)
                        elif body_len > budget.max_bytes - budget.size:
                            context.scan_partial = True
                            context.scan_cursor[cursor_key] = {"kept_after": after_key}
                            return actions, tuple(kept)
                        else:
                            budget.charge(entries=1, size=body_len)
                        after_key = key_text
                        day, sep, _ = key_text.partition("/")
                        if sep and _is_iso_day(day) and day not in day_latest:
                            day_latest[day] = _kept_day_latest_bundle_path(root / day / "latest_context_bundle.json")
                        is_day_latest = bool(sep and day_latest.get(day) == root / key_text)
                        _plan_kept_snapshot_row(
                            context,
                            actions,
                            kept,
                            root / key_text,
                            mtime_ns=int(mtime_ns),
                            cutoff=cutoff,
                            is_day_latest=is_day_latest,
                            fingerprint_fn=lambda k=key_text: _kept_snapshot_sha256(conn, kept_ref.family, k),
                        )
                if len(rows) > limit:
                    context.scan_partial = True
                    context.scan_cursor[cursor_key] = {"kept_after": after_key}
                    return actions, tuple(kept)
                context.scan_cursor.pop(cursor_key, None)
            else:
                while True:
                    with kept_files._borrow_read_connection(kept_ref.root, "user") as conn:
                        rows = conn.execute(
                            "SELECT key, mtime_ns FROM kept_files "
                            "WHERE family='user_context_bundle' AND key > ? ORDER BY key LIMIT ?",
                            (after_key, RETENTION_SCAN_SLICE_ENTRIES),
                        ).fetchall()
                        if not rows:
                            break
                        for raw_key, mtime_ns in rows:
                            key_text = str(raw_key)
                            after_key = key_text
                            day, sep, _ = key_text.partition("/")
                            if sep and _is_iso_day(day) and day not in day_latest:
                                day_latest[day] = _kept_day_latest_bundle_path(root / day / "latest_context_bundle.json")
                            is_day_latest = bool(sep and day_latest.get(day) == root / key_text)
                            _plan_kept_snapshot_row(
                                context,
                                actions,
                                kept,
                                root / key_text,
                                mtime_ns=int(mtime_ns),
                                cutoff=cutoff,
                                is_day_latest=is_day_latest,
                                fingerprint_fn=lambda k=key_text: _kept_snapshot_sha256(conn, kept_ref.family, k),
                            )
                    if len(rows) < RETENTION_SCAN_SLICE_ENTRIES:
                        break
        if not root.exists():
            context.scan_cursor.pop(cursor_key, None)
            return actions, tuple(kept)

    paths = (sorted(root.rglob("*")) if context.scan_budget is None else
             _budgeted_scan_paths(context, root, cursor_key, recursive=True))
    for path in paths:
        if path.is_symlink():
            context.errors.append(_symlink_error(path))
            continue
        if path.suffix == ".lock":
            current = context.now.timestamp()
            proof = _snapshot_lock_proof(context.home, path, current)
            if proof:
                actions.append(_action(
                    category="context_bundle_snapshot", operation="delete_file", path=path,
                    reason="orphan_snapshot_lock",
                    proof=_ActionProof(source_fingerprint=proof, cutoff_timestamp=current - _DAY_SECONDS),
                ))
            continue
        if path.is_dir() or path.suffix not in {".json", ".md"} or not path.is_file():
            continue
        if _keep_snapshot(context, kept, path, cutoff):
            continue
        actions.append(
            _action(
                category="context_bundle_snapshot",
                operation="trash_file",
                path=path,
                reason=f"older_than_{_CONTEXT_BUNDLE_SNAPSHOT_DAYS}_days",
                destination=_trash_destination(
                    context.home,
                    category="context_bundle_snapshot",
                    path=path,
                    now=context.now,
                ),
                proof=_ActionProof(
                    source_fingerprint=file_fingerprint(path),
                    cutoff_timestamp=cutoff,
                ),
            )
        )
    return actions, tuple(kept)


# LLM: latest、30 天内修改和显式 legal_hold_task_ids 的快照必须保留；Markdown 通过同名 JSON 的 scope 关联。
#   保留的 .json 要作为"剩余快照"参与清单引用判断；.md 不含结构化字段，不参与。
# 函数用途: 判断一个快照文件是否保留；是的话把 .json 记入引用来源并返回 True。
def _keep_snapshot(
    context: _RetentionScanContext, kept: list[Path], path: Path, cutoff: float
) -> bool:
    keep = (
        path.name.startswith(_CONTEXT_BUNDLE_LATEST_PREFIX)
        or _mtime(path) >= cutoff
        or _snapshot_task_held(context, path)
    )
    if keep and path.suffix == ".json":
        kept.append(path)
    return keep


# LLM: 任务保护只读快照 scope.task_id 与 typed policy 的精确交集；Markdown 不解析正文，读取同名 JSON。
#   保护策略存在而快照无法读取时关闭式保留并报错，不让损坏记录绕过 hold。
# 函数用途: 判断某个旧快照是否属于显式禁止清理的任务。
def _snapshot_task_held(context: _RetentionScanContext, path: Path) -> bool:
    if not context.held_task_ids:
        return False
    metadata_path = path.with_suffix(".json")
    report = read_json_object_report(metadata_path, context="memory_retention.context_bundle_hold")
    if report.load_error is not None:
        context.errors.append(MemoryRetentionError(
            "MEMORY_RETENTION_CONTEXT_BUNDLE_INVALID", str(metadata_path),
            "snapshot task scope is unreadable; legal hold cannot be excluded",
        ))
        return True
    scope = report.payload.get("scope")
    task_id = scope.get("task_id") if isinstance(scope, dict) else None
    return isinstance(task_id, str) and task_id in context.held_task_ids


# LLM: 清单同时满足"修改时间超过 30 天"和"没有任何剩余快照引用"才回收；读不懂任何一份剩余快照时
#   算不出完整引用集合，本轮不动任何清单（关闭式失败，只报告结构化错误）。
# 函数用途: 规划无人引用的旧工具清单回收动作。
def _manifest_retention_actions(
    context: _RetentionScanContext,
    root: Path,
    kept: tuple[Path, ...],
) -> list[MemoryRetentionAction]:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import resolve_kept_dir

    resolved_dir = resolve_kept_dir(root)
    kept_marked = resolved_dir is not None and kept_files.is_family_marked(resolved_dir[0], resolved_dir[1])
    if not kept_marked and not root.exists():
        return []
    referenced, complete = _referenced_manifest_shas(kept, context.errors)
    if not complete:
        return []
    cutoff = context.now.timestamp() - _CONTEXT_BUNDLE_SNAPSHOT_DAYS * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    packed = None
    kept_names: set[str] = set()
    if kept_marked:
        kept_names = set(kept_files.listing(root, "*.json"))
    disk_paths = {path.name: path for path in sorted(root.glob("*.json"))} if root.exists() else {}
    for name in sorted(kept_names | disk_paths.keys()):
        path = disk_paths.get(name, root / name)
        if name in disk_paths and path.is_symlink():
            context.errors.append(_symlink_error(path))
            continue
        if path.stem in referenced:
            continue
        if name in kept_names and name not in disk_paths:
            hit = kept_files.read_with_stat(path)
            if hit is None:
                continue
            mtime_s = hit[1].st_mtime_ns / 1_000_000_000
            digest = hashlib.sha256(hit[0]).hexdigest()
        else:
            if not path.is_file():
                continue
            mtime_s = _mtime(path)
            if mtime_s >= cutoff:
                continue
            digest = file_fingerprint(path)
        if mtime_s >= cutoff:
            continue
        if packed is None:
            # 已打包的上下文包不进回收站，它们的引用与剩余快照同算；读不全就本轮不回收任何清单。
            packed = _packed_manifest_shas(context.home)
            if packed is False:
                return []
        if path.stem in packed:
            continue
        actions.append(
            _action(
                category="tool_manifest",
                operation="trash_file",
                path=path,
                reason=f"unreferenced_older_than_{_CONTEXT_BUNDLE_SNAPSHOT_DAYS}_days",
                destination=_trash_destination(
                    context.home,
                    category="tool_manifest",
                    path=path,
                    now=context.now,
                ),
                proof=_ActionProof(
                    source_fingerprint=digest,
                    cutoff_timestamp=cutoff,
                ),
            )
        )
    return actions


# LLM: 引用只认结构化字段：manifest_sha256 与 manifest_ref 都非空（与读取端一致——ref 空表示未持久化，
#   读取端根本不会碰磁盘）；不按文件名猜引用。任一份剩余快照读不懂时返回 complete=False，调用方关闭式跳过。
# 函数用途: 汇总剩余快照引用的清单 sha 集合与"引用集合是否完整"。
def _referenced_manifest_shas(
    kept: tuple[Path, ...],
    errors: list[MemoryRetentionError],
) -> tuple[frozenset[str], bool]:
    shas: set[str] = set()
    complete = True
    for path in kept:
        report = read_json_object_report(path, context="memory_retention.context_bundle_snapshot")
        if report.load_error is not None:
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_CONTEXT_BUNDLE_INVALID",
                    str(path),
                    "snapshot summary is unreadable; tool manifests stay untouched this run",
                )
            )
            complete = False
            continue
        manifest = report.payload.get("tool_manifest")
        if not isinstance(manifest, dict):
            continue
        sha = str(manifest.get("manifest_sha256") or "").strip()
        ref = str(manifest.get("manifest_ref") or "").strip()
        if sha and ref:
            shas.add(sha)
    return frozenset(shas), complete


# LLM: 执行端在快照动作结束后重读当前引用；返回值仅限本次 apply 使用，不持久化为第二份权威索引。
# 函数用途: 汇总仍存在的快照引用（数据库保管行与遗留散件），保护移动失败、规划后变化或新增的快照所用清单。
def current_tool_manifest_references(home: object) -> tuple[frozenset[str], bool]:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import resolve_kept_path

    root = Path(home.owner_home_dir) / "memory_archive" / "snapshots" / "context_bundles"
    candidates: list[Path] = []
    probe_ref = resolve_kept_path(root / "2000-01-01" / "probe.json")
    kept_ref = (
        probe_ref
        if probe_ref is not None and kept_files.is_family_marked(probe_ref.root, probe_ref.family)
        else None
    )
    if kept_ref is not None:
        after_key = ""
        while True:
            with kept_files._borrow_read_connection(kept_ref.root, "user") as conn:
                rows = conn.execute(
                    "SELECT key FROM kept_files WHERE family='user_context_bundle' AND key > ? ORDER BY key LIMIT ?",
                    (after_key, RETENTION_SCAN_SLICE_ENTRIES),
                ).fetchall()
            if not rows:
                break
            for (raw_key,) in rows:
                after_key = str(raw_key)
                if after_key.endswith(".json"):
                    candidates.append(root / after_key)
            if len(rows) < RETENTION_SCAN_SLICE_ENTRIES:
                break
    if root.exists():
        disk_paths = tuple(root.rglob("*.json"))
        if root.is_symlink() or any(path.is_symlink() for path in disk_paths):
            return frozenset(), False
        seen = set(candidates)
        candidates.extend(path for path in disk_paths if path not in seen)
    referenced, complete = frozenset(), True
    if candidates:
        errors: list[MemoryRetentionError] = []
        referenced, complete = _referenced_manifest_shas(tuple(candidates), errors)
    packed = _packed_manifest_shas(home)
    if packed is False:
        return referenced, False
    return referenced | packed, complete


# LLM: 已打包上下文包里的清单引用；集合读不全（忙、坏件、超出上限）返回 False，调用方不回收清单。
# 函数用途: 合并打包件引用，供计划与执行复核同一口径。
def _packed_manifest_shas(home: object) -> frozenset[str] | bool:
    from ..user_space import packed_bundle_manifest_refs

    shas, complete = packed_bundle_manifest_refs(Path(home.owner_home_dir))
    return shas if complete else False


# LLM: 符号链接错误采用统一机器码；不读取链接目标，也不靠错误文案决定后续动作。
# 函数用途: 构造一条"符号链接被跳过"的结构化错误（retention 从不跟随符号链接）。
def _symlink_error(path: Path) -> MemoryRetentionError:
    return MemoryRetentionError(
        "MEMORY_RETENTION_SYMLINK_SKIPPED",
        str(path),
        "retention never follows symbolic links",
    )


# LLM: runtime 只接受当前 schema；旧 v1 key 由 MemoryMigrationService 一次性转换。
# 函数用途: 严格读取 retention.json 并给损坏返回稳定错误。
def _load_policy(
    path: Path,
) -> tuple[MemoryRetentionPolicy | None, MemoryRetentionError | None]:
    # 只读取原 owner 的策略。缺失只报告，由已有的 owner 初始化入口决定是否创建。
    try:
        body = read_bytes_beneath(path.parent, (path.name,))
    except OSError as exc:
        return None, MemoryRetentionError(
            "MEMORY_RETENTION_POLICY_UNREADABLE", str(path),
            f"{type(exc).__name__}：留存策略无法读取，本轮拒绝删除；请核实原文件类型和访问权限。",
        )
    reference_pins.record_parsed_pin_bytes(path, body)
    if body is None:
        return None, MemoryRetentionError(
            MEMORY_RETENTION_POLICY_MISSING, str(path),
            "该 owner 尚无留存策略，本轮拒绝删除；请经该 owner 的初始化入口创建策略或恢复其原策略。",
        )
    try:
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"JSON root is {type(payload).__name__}, expected object")
    except ValueError as exc:
        return None, MemoryRetentionError(
            "MEMORY_RETENTION_POLICY_UNREADABLE", str(path),
            f"{type(exc).__name__}：留存策略 JSON 无法解析，本轮拒绝删除；请恢复原策略文件。",
        )
    try:
        return MemoryRetentionPolicy.from_payload(payload), None
    except (TypeError, ValueError) as exc:
        return None, MemoryRetentionError(
            "MEMORY_RETENTION_POLICY_INVALID",
            str(path),
            f"{exc}；本轮拒绝删除，请校验当前 schema 或经原迁移入口更新策略。",
        )


# 输入只来自规范有界引用流；不再自行读取/复制候选库或同步计算全文件摘要。
# 函数用途: 为已读取的一片候选生成严格早于cutoff的删除动作。
def _candidate_actions(
    *,
    candidates: CandidateService,
    policy: MemoryRetentionPolicy,
    now: datetime,
    errors: list[MemoryRetentionError],
    records,
    authority_fingerprint: str,
) -> list[MemoryRetentionAction]:
    if policy.rejected_candidate_days <= 0:
        return []
    cutoff = now.timestamp() - policy.rejected_candidate_days * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    for record in records:
        if not candidate_retention_eligible(record):
            continue
        from .candidates import candidate_retention_time

        updated = _timestamp(candidate_retention_time(record))
        if updated is None:
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_CANDIDATE_TIMESTAMP_INVALID",
                    str(candidates.path),
                    f"candidate {record.candidate_id} has invalid updated_at",
                )
            )
            continue
        if updated >= cutoff:
            continue
        actions.append(
            _action(
                category="rejected_candidate",
                operation="candidate_delete",
                path=candidates.path,
                reason=f"terminal_candidate_older_than_{policy.rejected_candidate_days}_days",
                proof=_ActionProof(
                    authority_path=candidates.path,
                    authority_fingerprint=authority_fingerprint,
                    record_id=record.candidate_id,
                    cutoff_timestamp=cutoff,
                ),
            )
        )
    return actions


# LLM: 恢复材料有两个规范根：旧版 O/tasks 与新版运行工作区 O/runs；两者共用同一套 work/state.json 合同。
#   新增运行根不能让旧根失去保护，也不能凭目录名推断类别。
# 函数用途: 返回保存恢复材料的全部规范根目录。
def _recovery_roots(home: object) -> tuple[Path, ...]:
    owner_home = Path(home.owner_home_dir)
    roots = (durable_work_root(owner_home, "task"), owner_home / "tasks", durable_work_root(owner_home, "audit"))
    return tuple(dict.fromkeys(roots))


# LLM: 只枚举本层目录且记录发现代次；仅ENOENT为空，权限/IO/链接/特殊类型必须上抛，不进入scratch正文。
# 函数用途: 严格列出一个发现目录下的普通子目录，避免glob吞错。
def _discovery_directories(root: Path):
    watch_pin_source(root)
    try:
        info = root.stat(follow_symlinks=False)
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(22, "unsafe task discovery directory", str(root))
    children = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    member = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    # 一个成员消失不代表整个发现目录为空，继续检查其余活跃任务。
                    continue
                if stat.S_ISDIR(member.st_mode):
                    children.append(Path(entry.path))
                elif not stat.S_ISREG(member.st_mode):
                    raise OSError(22, "unsafe task discovery member", entry.path)
    except FileNotFoundError:
        return ()
    return tuple(sorted(children))


# LLM: 精确suffix父链逐段lstat且监视缺失路径；work已存在而首次state发表也会使快照失效。
# 函数用途: 检查任务的规范状态/临时目录，不递归枚举其中内容。
def _discovery_suffix(base: Path, suffix: str):
    path = base
    for part in Path(suffix).parts:
        path = path / part
        watch_pin_source(path)
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode) and (path.name != "state.json" or not stat.S_ISREG(info.st_mode)):
            raise OSError(22, "unsafe task discovery suffix", str(path))
    return path


# LLM: 一/二层有界发现共用显式scandir；计划记录错误而pin调用上抛使complete=False，不递归任务内容；不得按合法任务名过滤。
# 函数用途: 枚举扁平和日期分组任务的精确路径并监视work及缺失state。
def _fixed_depth_paths(root: Path, suffix: str, errors=None):
    paths = set()
    try:
        for child in _discovery_directories(root):
            path = _discovery_suffix(child, suffix)
            if path is not None:
                paths.add(path)
            for nested in _discovery_directories(child):
                path = _discovery_suffix(nested, suffix)
                if path is not None:
                    paths.add(path)
    except OSError as exc:
        if errors is None:
            raise
        errors.append(_state_error("MEMORY_RETENTION_TASK_DISCOVERY_UNREADABLE", Path(exc.filename or root)))
        return []
    return sorted(paths)


# LLM: 仅发现owner内两个规范DB位置，读取失败、链接或任何活跃锁均保守关闭，不创建DB或改PRAGMA持久设置。
# 函数用途: 返回可用于只读终态核对的运行库路径。
def _runtime_db_paths(home):
    owner = Path(home.owner_home_dir)
    return tuple(path for path in (owner / "runtime.db", *sorted(
        (Path(home.owner_workspace_dir) / "runtime/workspaces").glob("*/runtime.db"))) if path.exists())


# LLM: 规划整轮都在本人库的只读范围里。再用普通只读方式打开同一个库会重建它的 -wal/-shm，外层那份冷快照当场作废，
#   整片规划白做；所以范围里的本人库借用同一个连接，别处的库照旧自己开。
# 函数用途: 只读打开一个运行库。
@contextmanager
def _runtime_reader(home, path):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..user_space import kept_files

    owner = Path(home.owner_home_dir)
    db = kept_files.current_readonly_probe_connection(owner)[1] if path == kept_files.db_path_for_root(owner, "user") else None
    if db is not None:
        yield db
        return
    with closing(open_budgeted_sqlite(path, path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
        db.execute("PRAGMA query_only=ON")
        yield db


# LLM: query_only+mode=ro，原schema的lease锁先核；不认投影正文、不补猜缺失表的无锁事实。
# 函数用途: 用既有资源锁判断scratch是否可清理；任一库未知则不删。
def _runtime_unlocked(home, now):
    try:
        for path in _runtime_db_paths(home):
            if path.is_symlink() or not path.is_file():
                return False
            with _runtime_reader(home, path) as db:
                if db.execute("SELECT 1 FROM resource_locks WHERE lease_expires_at > ? LIMIT 1", (now.timestamp(),)).fetchone():
                    return False
        return True
    except (sqlite3.Error, OSError):
        return False


# LLM: 同一只读快照精确查run/task身份，所有匹配运行都须terminal；不把DB更新时钟当来源权威。
# 函数用途: 为仍写RUNNING的恢复档案取得终态及完成时间，任何冲突/未知返回None。
def runtime_terminal(home, task_root, state, now):
    if not _runtime_unlocked(home, now):
        return None
    run_id = str(state.get("run_id") or task_root.name)
    task_id = str(state.get("task_id") or "")
    matches = []
    try:
        for path in _runtime_db_paths(home):
            with _runtime_reader(home, path) as db:
                rows = db.execute("SELECT status, updated_at FROM agent_runs WHERE run_id=? OR agent_run_id=? "
                                  "UNION ALL SELECT status, MAX(updated_at, closed_at) FROM task_runs WHERE task_id=?",
                                  (run_id, run_id, task_id or None)).fetchall()
                if not rows:
                    continue
                if any(str(status).upper() not in {"DONE", "FAILED", "CANCELLED"} or _timestamp(stamp) is None
                       for status, stamp in rows):
                    return None
                matches.extend(rows)
    except (sqlite3.Error, OSError):
        return None
    if not matches:
        return None
    return max(((str(status).upper(), _timestamp(stamp)) for status, stamp in matches), key=lambda item: item[1])


# LLM: 只遍历已授权scratch；链接/特殊文件/新鲜普通文件均关闭整棵，空子目录不凭新建mtime延长旧文件寿命。
# 函数用途: 为闲置scratch计算安全元数据指纹和清理快照，不读取大文件正文。
def scratch_inventory(root: Path, cutoff: float):
    before = root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(before.st_mode):
        raise OSError("scratch root is not a regular directory")
    members = []
    for path in _walk_files(root, include_dirs=True):
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) and not stat.S_ISDIR(info.st_mode):
            raise OSError("scratch member is unsafe")
        if stat.S_ISREG(info.st_mode) and info.st_mtime >= cutoff:
            raise OSError("scratch is active")
        members.append((str(path.relative_to(root)), _file_identity(info)))
    material = json.dumps([_file_identity(before), sorted(members)], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest(), members


# LLM: stateless任务也可清tmp；存在状态则法律保留/活跃状态/坏状态保护，DB或文件锁未知同样保护。
# 函数用途: 检查task scratch的当前运行保护，不回写state或DB。
def task_scratch_unlocked(home, task_root, held, now):
    if task_root.name in held or not _runtime_unlocked(home, now):
        return False
    path = task_root / "work/state.json"
    if path.exists():
        row = _read_state(path, [], code="MEMORY_RETENTION_TASK_STATE_INVALID")
        if row is None or row.get("task_id") in held:
            return False
        if str(row.get("status") or "").upper() not in TASK_TERMINAL_STATUSES:
            return False
    # 只检查已有锁，不创建lock文件；跨平台无只读锁探针时保守保留。
    for lock in (*task_root.glob("*.lock"), *(task_root / "work").glob("*.lock"), *(task_root / "tmp").glob("*.lock")):
        try:
            import fcntl
            with _fingerprint_source(lock) as source:
                fcntl.flock(source.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(source.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            return False
    return True


# LLM: 只允许规范任务临时目录；复用同次规划pin，所属任务或子证据命中即保护整棵，坏源仍关闭。
# 函数用途: 规划三日闲置任务临时文件和空目录回收。
def _task_tmp_actions(context, excluded, protection):
    days = context.policy.task_tmp_idle_days
    if days <= 0:
        return []
    cutoff = context.now.timestamp() - days * _DAY_SECONDS
    actions = []
    pins, complete = protection
    if not complete and not pins.complete_for(Path(context.home.owner_tasks_dir), context.errors):
        return []
    for root in _fixed_depth_paths(Path(context.home.owner_tasks_dir), "tmp", context.errors):
        if len(root.relative_to(Path(context.home.owner_tasks_dir)).parts) != 3 or pins.protects(root, context.errors):
            continue
        if (any(part.is_symlink() for part in (root, root.parent, root.parent.parent))
                or _inside_any(root, excluded)
                or not task_scratch_unlocked(context.home, root.parent, context.held_task_ids, context.now)):
            continue
        try:
            state_path = root.parent / "work/state.json"
            state = _read_state(state_path, context.errors, code="MEMORY_RETENTION_TASK_STATE_INVALID") if state_path.exists() else {}
            if state is None or completed_task_run_pinned(state, pins.ids):
                continue
            digest, members = scratch_inventory(root, cutoff)
            if scratch_tree_pinned(pins, root, members, context.errors, task_root=root.parent, state=state):
                continue
        except OSError:
            continue
        if members:
            actions.append(_action(category="task_tmp", operation="scratch_clear", path=root,
                reason=f"idle_scratch_older_than_{days}_days", proof=_ActionProof(
                    source_fingerprint=digest, cutoff_timestamp=cutoff)))
    return actions


# LLM: runs仅终态且共享pin完整才规划；所属运行/任务ID或任何子证据引用都保护整棵scratch。
# 函数用途: 将旧RUNNING档案的tmp/中间工具产物接入原留存计划。
def _run_scratch_actions(context, excluded, protection):
    days = context.policy.tmp_days
    if days <= 0:
        return []
    cutoff = context.now.timestamp() - days * _DAY_SECONDS
    actions = []
    runs = Path(context.home.owner_home_dir) / "runs"
    pins, complete = protection
    if not complete and not pins.complete_for(runs, context.errors):
        return []
    for authority in _fixed_depth_paths(runs, "work/state.json", context.errors):
        root = authority.parent.parent
        if _inside_any(root, excluded):
            continue
        row = _read_state(authority, context.errors, code="MEMORY_RETENTION_TASK_STATE_INVALID")
        if (row is None or row.get("task_id") in context.held_task_ids
                or completed_task_run_pinned(row, pins.ids)):
            continue
        status = str(row.get("status") or "").upper()
        terminal = ((status, _timestamp(row.get("updated_at"))) if status in TASK_TERMINAL_STATUSES
                    else runtime_terminal(context.home, root, row, context.now) if status == "RUNNING" else None)
        if terminal is None or terminal[1] is None or terminal[1] >= cutoff or not _runtime_unlocked(context.home, context.now):
            continue
        for scratch in (root / "tmp", root / "work/tmp", root / "work/blobs/tool_outputs"):
            if pins.protects(scratch, context.errors):
                continue
            if not scratch.exists() or scratch.is_symlink():
                continue
            try:
                digest, members = scratch_inventory(scratch, cutoff)
                if scratch_tree_pinned(pins, scratch, members, context.errors, task_root=root, state=row):
                    continue
            except OSError:
                continue
            if members:
                actions.append(_action(category="run_scratch", operation="scratch_clear", path=scratch,
                    reason=f"terminal_run_scratch_older_than_{days}_days", proof=_ActionProof(
                        authority_path=authority, authority_fingerprint=file_fingerprint(authority),
                        authority_status=terminal[0], record_id=str(row.get("run_id") or root.name),
                        source_fingerprint=digest, cutoff_timestamp=cutoff)))
    return actions


# LLM: 扫描与执行共用同一判据；只认结构化所属ID及原pins保护，不解析正文猜引用，调用者须先核完整性。
# 函数用途: 所属任务或任一子成员受保护时保留整棵scratch及其未引用兄弟文件。
def scratch_tree_pinned(pins, root, members, errors, *, task_root, state):
    identities = {task_root.name, str(state.get("task_id") or ""), str(state.get("run_id") or "")}
    identities.discard("")
    return bool(not pins.ids.isdisjoint(identities) or pins.protects(root, errors)
                or completed_task_run_pinned(state, pins.ids)
                or any(pins.protects(root / relative, errors) for relative, _identity in members))


# LLM: 只枚举规范根下state，显式发现错误交调用方记录或上抛，不能把不可读当缺失。
# 函数用途: 逐个产出恢复根与其下的任务状态文件路径。
def _iter_task_states(home: object, errors=None):
    owner_home = Path(home.owner_home_dir)
    for root in _recovery_roots(home):
        for state_path in _fixed_depth_paths(root, "work/state.json", errors):
            task_root = state_path.parent.parent
            # 路径必须正好落在 workspace_paths 认定的规范深度上；深一层或浅一层都不算任务根。
            if canonical_task_root(owner_home, task_root) is None:
                continue
            yield root, state_path


def completed_task_run_pinned(state: dict, pinned_ids) -> bool:
    """根运行常用不含 run_id 的工作区目录名，须读取权威状态里的精确运行身份。"""
    return any(
        isinstance(run_id, str) and run_id.strip() in pinned_ids
        for run_id in (state.get("primary_run_id"), state.get("run_id"))
    )


def task_children_generation(task_root: Path) -> tuple[int, ...] | None:
    try:
        observed = (task_root / "work/agents").stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(observed.st_mode):
        raise OSError(22, "task children authority is unsafe", str(task_root))
    return _file_identity(observed)


def completed_task_children_allow(pins, task_root, held=()) -> bool:
    evidence = pins.completed_task_children.get(task_root)
    return evidence is not None and pins.ids.isdisjoint(evidence[1]) and evidence[1].isdisjoint(held)


def completed_task_tree_protected(state: dict, pinned_ids) -> bool:
    """核验父状态投影已登记的身份。规范子运行另由预算化扫描核验。"""
    children = state.get("child_run_ids", [])
    return (completed_task_run_pinned(state, pinned_ids) or not isinstance(children, list)
            or any(not isinstance(child, str) or not child.strip() or child in pinned_ids for child in children))


# LLM: 完成任务必须有明确 terminal status 和 updated_at；未知/运行中状态永远保护整个恢复目录。
# 函数用途: 规划超过 completed_task_days 的终态任务移入回收站（runs/tasks/audits 三个规范根一视同仁）。
def _task_actions(
    *,
    home: object,
    policy: MemoryRetentionPolicy,
    held_task_ids: frozenset[str],
    now: datetime,
    errors: list[MemoryRetentionError],
    protection: tuple[_RetentionPins, bool],
) -> tuple[list[MemoryRetentionAction], frozenset[Path]]:
    pins, complete = protection
    if policy.completed_task_days <= 0 or not complete:
        return [], frozenset()
    cutoff = now.timestamp() - policy.completed_task_days * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    selected: set[Path] = set()
    protected_run_ids = pins.ids | held_task_ids if held_task_ids else pins.ids
    for root, state_path in _iter_task_states(home, errors):
        task_root = state_path.parent.parent
        state = _read_state(state_path, errors, code="MEMORY_RETENTION_TASK_STATE_INVALID")
        if state is None or not _safe_child(task_root, root) or task_root.is_symlink():
            continue
        task_id = str(state.get("task_id") or "").strip()
        status = str(state.get("status") or "").strip().upper()
        if not task_id or not status:
            errors.append(_state_error("MEMORY_RETENTION_TASK_STATE_INVALID", state_path))
            continue
        if task_id in held_task_ids or status not in TASK_TERMINAL_STATUSES:
            continue
        updated = _timestamp(state.get("updated_at"))
        if updated is None:
            errors.append(_state_error("MEMORY_RETENTION_TASK_TIMESTAMP_INVALID", state_path))
            continue
        if updated >= cutoff:
            continue
        resolved_root = task_root.resolve(strict=False)
        selected.add(resolved_root)
        # 引用未结清时无需读取整棵工作区正文，关联 scratch 扫描同样不候选此树。
        if (task_id in pins.ids or task_root.name in pins.ids
                or completed_task_tree_protected(state, protected_run_ids)
                or not completed_task_children_allow(pins, task_root, held_task_ids)
                or pins.paths.overlaps(resolved_root)):
            continue
        destination = _trash_destination(
            home,
            category="completed_task",
            path=task_root,
            now=now,
        )
        actions.append(
            _action(
                category="completed_task",
                operation="trash_tree",
                path=task_root,
                reason=f"terminal_{status}_older_than_{policy.completed_task_days}_days",
                destination=destination,
                proof=_ActionProof(
                    authority_path=state_path,
                    authority_status=status,
                    authority_fingerprint=file_fingerprint(state_path),
                    source_fingerprint=tree_fingerprint(task_root),
                    record_id=task_id,
                    cutoff_timestamp=cutoff,
                ),
            )
        )
    return actions, frozenset(selected)


# LLM: 工具正文只有在父任务结构化终态且终态时间超过 cutoff 后可清；运行中任务一律保留恢复材料。
# 函数用途: 规划恢复根下 tool_outputs 大正文目录移入回收站（含旧 tasks 与新版 runs 两个根）。
def _tool_output_actions(
    *,
    home: object,
    policy: MemoryRetentionPolicy,
    held_task_ids: frozenset[str],
    selected_task_roots: frozenset[Path],
    now: datetime,
    errors: list[MemoryRetentionError],
    pinned_ids,
) -> list[MemoryRetentionAction]:
    if policy.tool_output_days_after_terminal <= 0:
        return []
    cutoff = now.timestamp() - policy.tool_output_days_after_terminal * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    # 本片只扩 completed_task；tool output 侧维持原范围（仅旧 O/tasks），不随恢复根一起扩。
    root = Path(home.owner_tasks_dir)
    owner_home = Path(home.owner_home_dir)
    for state_path in _fixed_depth_paths(root, "work/state.json", errors):
        task_root = state_path.parent.parent
        # 只收窄：任务根必须落在规范深度上。运行中任务的 output 里嵌套一份「像任务」的目录
        # （带终态 state.json）时，它下面的 blobs/tool_outputs 不能被当成任务根移走（dev 2026-09-29）。
        if canonical_task_root(owner_home, task_root) is None:
            continue
        if task_root.resolve(strict=False) in selected_task_roots:
            continue
        state = _read_state(state_path, errors, code="MEMORY_RETENTION_TASK_STATE_INVALID")
        if state is None:
            continue
        task_id = str(state.get("task_id") or "").strip()
        status = str(state.get("status") or "").strip().upper()
        updated = _timestamp(state.get("updated_at"))
        if (
            not task_id
            or task_id in held_task_ids
            or completed_task_run_pinned(state, pinned_ids)
            or status not in TASK_TERMINAL_STATUSES
            or updated is None
            or updated >= cutoff
        ):
            continue
        for output_dir in _task_tool_output_dirs(task_root):
            if output_dir != task_root / "work/blobs/tool_outputs":
                paths = subagent_scratch_paths(owner_home, output_dir)
                if paths is None or subagent_scratch_currently_protected(owner_home, paths, pinned_ids):
                    continue
            actions.append(
                _action(
                    category="tool_output",
                    operation="trash_tree",
                    path=output_dir,
                    reason=(
                        f"terminal_{status}_tool_output_older_than_"
                        f"{policy.tool_output_days_after_terminal}_days"
                    ),
                    destination=_trash_destination(
                        home,
                        category="tool_output",
                        path=output_dir,
                        now=now,
                    ),
                    proof=_ActionProof(
                        authority_path=state_path,
                        authority_status=status,
                        authority_fingerprint=file_fingerprint(state_path),
                        source_fingerprint=tree_fingerprint(output_dir),
                        record_id=task_id,
                        cutoff_timestamp=cutoff,
                    ),
                )
            )
    return actions


# LLM: 旧 subagent scratch 清理继续使用同一 v2 plan/apply；只有子代理自身 terminal state 能授权删除。
# 函数用途: 规划终态子代理的 inbox/outbox/compactions/tool_outputs 临时目录。
def subagent_scratch_parent_terminal(state: dict) -> bool:
    status = state.get("status")
    return isinstance(status, str) and status.strip().upper() in TASK_TERMINAL_STATUSES


def subagent_scratch_parent_pinned(state: dict, pinned_ids) -> bool:
    task_id = state.get("task_id")
    return ((isinstance(task_id, str) and task_id.strip() in pinned_ids)
            or completed_task_run_pinned(state, pinned_ids))


def subagent_scratch_child_protected(state: dict, authority: Path, pinned_ids) -> bool:
    if completed_task_run_pinned(state, pinned_ids):
        return True
    if authority.name != "canonical_state.json" or "id" not in state:
        return False
    # canonical 的 id 只在本子代理目录内解释。与目录身份冲突时保留现场。
    run_id = state["id"]
    return not isinstance(run_id, str) or run_id != authority.parent.name or run_id in pinned_ids


def subagent_scratch_paths(owner: Path, scratch: Path) -> tuple[Path, Path] | None:
    run = scratch.parent.parent if scratch.name == "tool_outputs" else scratch.parent
    agents = run.parent
    work = agents.parent
    root = work.parent
    if (agents.name != "agents" or work.name != "work"
            or scratch not in {run / relative for relative in _SUBAGENT_SCRATCH_PATHS}
            or not root.is_relative_to(owner / "tasks")
            or canonical_task_root(owner, root) != (owner / "tasks", root)):
        return None
    return work / "state.json", run


def subagent_scratch_currently_protected(owner: Path, paths: tuple[Path, Path], pinned_ids) -> bool:
    parent_path, run = paths
    authority = _subagent_state_path(run)
    if authority is None:
        return True
    try:
        parent_bytes = read_bytes_beneath(owner, parent_path.relative_to(owner).parts,
                                          max_bytes=STORAGE_LANE_SLICE_BYTES)
        child_bytes = read_bytes_beneath(owner, authority.relative_to(owner).parts,
                                         max_bytes=STORAGE_LANE_SLICE_BYTES)
        parent = json.loads(parent_bytes) if parent_bytes is not None else None
        child = json.loads(child_bytes) if child_bytes is not None else None
    except (OSError, ValueError, RecursionError):
        return True
    return (not isinstance(parent, dict) or not subagent_scratch_parent_terminal(parent)
            or subagent_scratch_parent_pinned(parent, pinned_ids)
            or not isinstance(child, dict) or not subagent_scratch_parent_terminal(child)
            or subagent_scratch_child_protected(child, authority, pinned_ids))


def subagent_scratch_trash_identity(owner: Path, paths: tuple[Path, Path]) -> dict | None:
    parent_path, run = paths
    authority = _subagent_state_path(run)
    if authority is None:
        return None
    identifiers = set()
    generation = {}
    for key, path in (("parent", parent_path), ("child", authority)):
        raw = read_bytes_beneath(owner, path.relative_to(owner).parts, max_bytes=STORAGE_LANE_SLICE_BYTES)
        state = json.loads(raw) if raw is not None else None
        if not isinstance(state, dict) or not subagent_scratch_parent_terminal(state):
            return None
        identity = (state.get("task_id") if key == "parent" else
                    state.get("id") if authority.name == "canonical_state.json" else
                    state.get("run_id") or state.get("primary_run_id"))
        if not isinstance(identity, str) or not identity or (key == "child" and identity != run.name):
            return None
        identifiers.add(identity)
        identifiers.update(value.strip() for name in ("run_id", "primary_run_id")
                           if isinstance(value := state.get(name), str) and value.strip())
        generation[key] = hashlib.sha256(raw).hexdigest()
    return {"ids": sorted(identifiers), "child_id": run.name, "generation": generation}


def _retired_scratch_identity_allows(pins, paths, row) -> bool:
    parent, run = paths
    try:
        parent.parent.parent.lstat()
    except FileNotFoundError:
        pass
    else:
        return False
    proof = row.get("workspace_identity")
    if not isinstance(proof, dict) or proof.get("child_id") != run.name:
        return False
    ids, generation = proof.get("ids"), proof.get("generation")
    return (isinstance(ids, list) and run.name in ids
            and all(isinstance(identity, str) and identity for identity in ids)
            and isinstance(generation, dict) and set(generation) == {"parent", "child"}
            and all(valid_fingerprint(value) for value in generation.values())
            and pins.ids.isdisjoint(ids) and pins.held_task_ids.isdisjoint(ids))


def _subagent_scratch_actions(
    *,
    home: object,
    policy: MemoryRetentionPolicy,
    held_task_ids: frozenset[str],
    selected_task_roots: frozenset[Path],
    now: datetime,
    errors: list[MemoryRetentionError],
    pinned_ids,
) -> list[MemoryRetentionAction]:
    if policy.subagent_scratch_days <= 0:
        return []
    task_root_dir = Path(home.owner_tasks_dir)
    owner_home = Path(home.owner_home_dir)
    cutoff = now.timestamp() - policy.subagent_scratch_days * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    for agents_dir in _fixed_depth_paths(task_root_dir, "work/agents", errors):
        task_root = agents_dir.parent.parent
        # 只收窄：同上，嵌套的「像任务」目录不算任务根，它下面的子代理 inbox 不能被动。
        if canonical_task_root(owner_home, task_root) is None:
            continue
        if task_root.resolve(strict=False) in selected_task_roots:
            continue
        task_state = _read_state(
            task_root / "work" / "state.json",
            errors,
            code="MEMORY_RETENTION_TASK_STATE_INVALID",
        )
        if (task_state is None or not subagent_scratch_parent_terminal(task_state)
                or str(task_state.get("task_id") or "") in held_task_ids
                or subagent_scratch_parent_pinned(task_state, pinned_ids)):
            continue
        for run_root in sorted(path for path in agents_dir.iterdir() if path.is_dir()):
            authority = _subagent_state_path(run_root)
            if authority is None:
                continue
            state = _read_state(
                authority,
                errors,
                code="MEMORY_RETENTION_SUBAGENT_STATE_INVALID",
            )
            if state is None or subagent_scratch_child_protected(state, authority, pinned_ids):
                continue
            status = str(state.get("status") or "").strip().upper()
            updated = _timestamp(state.get("updated_at"))
            if status not in TASK_TERMINAL_STATUSES or updated is None or updated >= cutoff:
                continue
            for relative in _SUBAGENT_SCRATCH_PATHS:
                scratch = run_root / relative
                if not scratch.exists() or scratch.is_symlink():
                    continue
                actions.append(
                    _action(
                        category="subagent_scratch",
                        operation="trash_tree",
                        path=scratch,
                        reason=(
                            f"terminal_{status}_scratch_older_than_"
                            f"{policy.subagent_scratch_days}_days"
                        ),
                        destination=_trash_destination(
                            home,
                            category="subagent_scratch",
                            path=scratch,
                            now=now,
                        ),
                        proof=_ActionProof(
                            authority_path=authority,
                            authority_status=status,
                            authority_fingerprint=file_fingerprint(authority),
                            source_fingerprint=tree_fingerprint(scratch),
                            cutoff_timestamp=cutoff,
                        ),
                    )
                )
    return actions


def _kept_directory_page(path: Path, pattern: str, *, after: str, limit: int):
    from ..user_space import kept_files
    from ..user_space.kept_file_families import resolve_kept_dirs

    # A physical directory can host multiple disjoint filename families (e.g. requests/done).
    names = []
    all_complete = True
    for ref in kept_files._select_dir_refs(resolve_kept_dirs(path), pattern):
        batch, _, complete = kept_files.listing_page(
            path, pattern, after=after, limit=limit, families={ref.family.name: ref.family},
        )
        names.extend(batch)
        all_complete = all_complete and complete
    return sorted(names)[:limit], all_complete and len(names) <= limit


# 函数用途: 一条记录的正文有多少字节，不把正文读进来。
def _kept_entry_size(path: Path) -> int:
    from ..user_space import kept_files

    try:
        return kept_files.stat(path).st_size
    except FileNotFoundError:  # absent: 列出名字以后被别人删掉了，读它的那一步会按“没有”处理
        return 0


def _kept_budgeted_thread_paths(context: _RetentionScanContext, threads_dir: Path, key: str):
    from ..user_space import kept_files

    budget = context.scan_budget
    cursor = context.scan_cursor.get(key)
    after = cursor.get("after", "") if isinstance(cursor, dict) else ""
    if not isinstance(after, str):
        after = ""
    limit = min(RETENTION_SCAN_SLICE_ENTRIES, max(0, budget.max_entries - budget.entries))
    if budget.exhausted():
        context.scan_partial = True
        context.scan_cursor[key] = (
            cursor if isinstance(cursor, dict) and cursor.get("retry") is not True else {"after": after}
        )
        return
    cached = cursor.get("window") if isinstance(cursor, dict) else None
    valid_cache = (
        isinstance(cached, list)
        and 0 < len(cached) <= RETENTION_SCAN_SLICE_ENTRIES + 1
        and type(cursor.get("window_complete")) is bool
        and all(
            isinstance(name, str)
            and name > after
            and not Path(name).is_absolute()
            and ".." not in Path(name).parts
            and Path(name).name == name
            for name in cached
        )
    )
    if valid_cache:
        selected = sorted(set(cached))
        complete_window = cursor["window_complete"]
    else:
        selected, _, complete_window = kept_files.listing_page(threads_dir, "*.json", after=after, limit=limit)
    for index, name in enumerate(selected[:limit]):
        if budget.exhausted():
            context.scan_partial = True
            context.scan_cursor[key] = {
                "after": after,
                "window": list(selected[index:]),
                "window_complete": complete_window,
            }
            return
        path = threads_dir / name
        size = _kept_entry_size(path)
        if size > budget.max_bytes:
            # 一整片都装不下的那一份原样留着，只报出来；读进来解析会把这一片的时间和内存都用光。
            budget.charge(entries=1)
            after = name
            context.errors.append(_state_error("MEMORY_RETENTION_SCAN_ENTRY_TOO_LARGE", path))
            continue
        if size > budget.max_bytes - budget.size:
            context.scan_partial = True
            context.scan_cursor[key] = {
                "after": after, "window": list(selected[index:]), "window_complete": complete_window,
            }
            return
        budget.charge(entries=1, size=size)
        before, after = after, name
        yield path
        if context.retry_scan_path == path:
            # 这一份没看完时间就到了：下一片从它接着看，不能当成已经看过。
            context.retry_scan_path = None
            context.scan_partial = True
            context.scan_cursor[key] = {
                "after": before, "window": list(selected[index:]), "window_complete": complete_window,
            }
            return
        # 只有跨过该条才算发现进展，重读同一条不能让空转续拍。
        context.discovered_threads += 1
    if len(selected) > limit:
        context.scan_partial = True
        context.scan_cursor[key] = {
            "after": after, "window": list(selected[limit:]), "window_complete": complete_window,
        }
    elif complete_window:
        context.scan_cursor.pop(key, None)
    else:
        context.scan_partial = True
        context.scan_cursor[key] = {"after": after}


# LLM: 原文按thread整体处理；绑定、索引未知及活跃/法律保留均保护，子代理快路须精确投影正面证明。
# 函数用途: 规划超过 conversation_days 的完整会话及其 thread-scoped 附属文件移入回收站。
def _conversation_actions(
    *,
    home: object,
    policy: MemoryRetentionPolicy,
    held_task_ids: frozenset[str],
    roots: tuple[Path, ...],
    now: datetime,
    errors: list[MemoryRetentionError],
    context: _RetentionScanContext | None = None,
) -> list[MemoryRetentionAction]:
    from ..user_space import kept_files

    if policy.conversation_days <= 0:
        return []
    cutoff = now.timestamp() - policy.conversation_days * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    for root in roots:
        bound = _bound_thread_ids(root, errors)
        if bound is None:
            if context is not None and context.scan_budget is not None:
                context.scan_partial = True
                context.scan_cursor[_scan_cursor_key(home, "conversation", root)] = {"after": "", "retry": True}
            continue
        threads_dir = root / "threads"
        if kept_files.active_dir(threads_dir) is not None:
            paths = (
                [threads_dir / name for name in kept_files.listing(threads_dir, "*.json")]
                if context is None or context.scan_budget is None
                else _kept_budgeted_thread_paths(context, threads_dir, _scan_cursor_key(home, "conversation", root))
            )
        else:
            paths = (sorted(threads_dir.glob("*.json")) if context is None or context.scan_budget is None else
                     _budgeted_scan_paths(context, threads_dir, _scan_cursor_key(home, "conversation", root)))
        wake_index = _WakeFamilyIndex(root / "wake_queue")
        store = parties = None

        def session_parties():
            nonlocal parties
            if parties is None:
                parties = open_session_task_parties(store)
            return parties

        for thread_path in paths:
            report = read_json_object_report(
                thread_path,
                context="memory_retention.conversation_thread",
            )
            if report.load_error is not None:
                errors.append(
                    MemoryRetentionError(
                        "MEMORY_RETENTION_CONVERSATION_STATE_INVALID",
                        str(thread_path),
                        str(report.load_error.get("error_type") or "unreadable thread"),
                    )
                )
                continue
            try:
                thread = ConversationThread.from_dict(report.payload)
            except (TypeError, ValueError) as exc:
                errors.append(
                    MemoryRetentionError(
                        "MEMORY_RETENTION_CONVERSATION_STATE_INVALID",
                        str(thread_path),
                        f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            if thread.thread_id != thread_path.stem or not thread.thread_id:
                errors.append(
                    MemoryRetentionError(
                        "MEMORY_RETENTION_CONVERSATION_ID_MISMATCH",
                        str(thread_path),
                        "thread_id does not match authority filename",
                    )
                )
                continue
            from ..conversation.task_history import contains
            if thread.active_task_ids or any(contains(thread_path, thread, identifier) for identifier in held_task_ids):
                continue
            if thread.thread_id in bound:
                continue
            if thread.updated_at <= 0:
                errors.append(
                    _state_error("MEMORY_RETENTION_CONVERSATION_TIMESTAMP_INVALID", thread_path)
                )
                continue
            action_cutoff = cutoff
            reason = f"inactive_conversation_older_than_{policy.conversation_days}_days"
            sub_cutoff = now.timestamp() - policy.subagent_thread_days * _DAY_SECONDS
            if (policy.subagent_thread_days > 0 and thread.thread_id.startswith("thread-subagent-")
                    and thread.updated_at < sub_cutoff
                    and _subagent_run_settled(home, thread.thread_id[len("thread-"):], sub_cutoff)):
                action_cutoff = sub_cutoff
                reason = f"terminal_subagent_thread_older_than_{policy.subagent_thread_days}_days"
            if thread.updated_at >= action_cutoff:
                continue
            if store is None:
                from ..conversation.store import ConversationStore
                from .conversation_rows import conversation_hold, open_session_task_parties

                store = ConversationStore(root, initialize=False)
            hold = conversation_hold(store, thread, session_parties)
            if hold is not None:
                if context is not None:
                    context.held_conversations[hold.code] += 1
                if hold.detail:
                    errors.append(MemoryRetentionError(hold.code, str(thread_path), hold.detail))
                continue
            if thread.metadata.get("thread_kind") == "scheduled":
                from ..conversation.thread_read_index import scheduled_thread_terminal_proof

                proof = scheduled_thread_terminal_proof(home, thread, action_cutoff,
                    scan_budget=context.scan_budget if context is not None else None)
                if proof.get("status") != "settled":
                    continue
            candidates, related_errors = _conversation_candidates(root, thread, wake_index=wake_index)
            errors.extend(related_errors)
            if related_errors or wake_index.has_pending_wake(thread.thread_id):
                continue
            protect, curator_cursor, curator_switch = ((False, None, None) if context is None
                                                        else _uncurated_thread_check(context, root, thread))
            if protect:
                continue
            # 坏布局不能打开冷索引。通过校验后，整理游标探查本身可能生成 WAL 和 SHM。
            related = _present_conversation_paths(candidates)
            actions.append(
                _action(
                    category="conversation",
                    operation="conversation_trash",
                    path=thread_path,
                    reason=reason,
                    destination=_trash_destination(
                        home,
                        category="conversation",
                        path=thread_path,
                        now=now,
                    ),
                    proof=_ActionProof(
                        authority_path=thread_path,
                        authority_status=thread.status,
                        authority_fingerprint=file_fingerprint(thread_path),
                        source_fingerprint=paths_fingerprint(related, transcript_hot=root / "messages" / f"{thread.thread_id}.jsonl"),
                        record_id=thread.thread_id,
                        cutoff_timestamp=action_cutoff,
                        related_paths=related,
                        curator_cursor=curator_cursor,
                        curator_enabled=(curator_switch.state == "enabled") if curator_switch is not None else None,
                        curator_switch=curator_switch,
                    ),
                )
            )
    return actions


# LLM: 整理状态是原子替换写入的单个 JSON，这里无锁只读（不取整理状态锁，执行端在消息锁内复核时也安全）；
#   缺文件是空表（从未整理），坏文件或坏结构返回 None，调用方按“未确认”处理，不能当作已整理。
# 函数用途: 读出后台整理的逐会话游标表（会话 ID → 不透明消息 ID）。
def curator_thread_cursors(home: object) -> dict[str, str] | None:
    path = getattr(home, "owner_memory_curator_state_json", None)
    if path is None:
        return None
    report = read_json_object_report(Path(path), context="memory_retention.curator_state")
    if report.load_error is not None:
        return None
    try:
        state = MemoryCuratorState.from_dict(report.payload)
    except (TypeError, ValueError):
        return None
    return dict(state.per_thread_cursors)


@dataclass(frozen=True, slots=True)
class ExtractionSwitchRead:
    state: Literal["enabled", "disabled", "unknown"]
    source_generation: str


def read_live_extraction_switch(home: object, config: object | None) -> ExtractionSwitchRead:
    """读取活配置和 owner 记忆总闸，报告实际观测代次。"""
    from ..settings.live_switches import read_live_curator_config
    from ..user_space.owner_policy import effective_memory_enabled

    try:
        enabled, profile, signature = read_live_curator_config(config)
        generation = (signature, enabled, profile)
        policy_path = getattr(home, "owner_memory_policy_json", None)
        if enabled and profile and policy_path is not None:
            path = Path(policy_path)
            before = _optional_switch_stamp(path)
            report = read_json_object_report(path, context="memory_retention.memory_policy")
            generation = (*generation, before)
            if (report.load_error is not None or type(report.payload.get("enabled", True)) is not bool
                    or _optional_switch_stamp(path) != before):
                return ExtractionSwitchRead("unknown", _extraction_generation(generation))
            enabled = effective_memory_enabled(report.payload)
        return ExtractionSwitchRead("enabled" if enabled and profile else "disabled",
                                    _extraction_generation(generation))
    except (OSError, TypeError, ValueError, RuntimeError):
        return ExtractionSwitchRead("unknown", "unknown")


def _optional_switch_stamp(path: Path) -> tuple | None:
    try:
        return cache_stat_signature(path.stat())
    except FileNotFoundError:
        return None


def _extraction_generation(material: tuple) -> str:
    return hashlib.sha256(repr(material).encode("utf-8")).hexdigest()


# LLM: 排除名单读不出时不当作排除，交探查结果决定。
# 函数用途: 读出本轮判断过期会话是否已被后台整理读完所需的材料，同一轮只读一次。
def _curator_retention_facts(context: _RetentionScanContext) -> tuple:
    from ..settings.live_switches import refresh_live_config

    if context.curator_facts is None:
        refresh_live_config(context.config)
        home = context.home
        context.curator_facts = (
            read_live_extraction_switch(home, context.config),
            context.curator_pins.curator_cursors if context.curator_pins is not None else curator_thread_cursors(home),
            _curator_exclusions(home),
        )
    return context.curator_facts


def _curator_exclusions(home: object) -> frozenset[str]:
    from .learning_exclusions import curator_learning_exclusions

    try:
        excluded, unreadable = curator_learning_exclusions(home)
    except (AttributeError, OSError, TypeError, ValueError):
        return frozenset()
    return frozenset() if unreadable else excluded


def _curator_thread_excluded(thread: ConversationThread, excluded: frozenset[str]) -> bool:
    from .curator_inputs import _thread_learning_excluded
    from .learning_exclusions import thread_is_excluded

    return _thread_learning_excluded(thread) or thread_is_excluded(thread, excluded)


def _uncurated_thread_check(context: _RetentionScanContext, root: Path,
                            thread: ConversationThread) -> tuple[bool, str | None, ExtractionSwitchRead]:
    switch, cursors, excluded = _curator_retention_facts(context)
    pins = context.curator_pins
    if pins is not None and (not pins.curator_complete or switch != pins.curator_switch
                             or thread.thread_id in pins.curator_threads):
        context.uncurated_threads += 1
        return True, None, switch
    if _curator_thread_excluded(thread, excluded):
        return switch.state == "unknown", None, switch
    cursor = None if cursors is None else cursors.get(thread.thread_id, "")
    verdict = "unknown" if cursor is None else _probe_uncurated_messages(context, root, thread.thread_id, cursor)
    if (verdict == "partial" and switch.state == "enabled" and context.scan_budget is not None
            and retention_scan_budget.time.monotonic() >= context.scan_budget.deadline):
        context.retry_scan_path = root / "threads" / f"{thread.thread_id}.json"
        return True, None, switch
    if verdict != "curated":
        context.uncurated_threads += 1
    protect = switch.state == "unknown" or (switch.state == "enabled" and verdict != "curated")
    proof_cursor = cursor if verdict == "curated" and switch.state == "enabled" else None
    return protect, proof_cursor, switch


def conversation_extraction_proof_current(home, config, action, root, thread, *, budget=None, pins=None) -> bool:
    """在原消息锁内重新确认计划代次、整理游标及可学习消息尾部。"""
    from ..conversation.store import ConversationStore
    from ..settings.live_switches import refresh_live_config

    refresh_live_config(config)
    current = read_live_extraction_switch(home, config)
    previous = action.curator_switch
    if pins is not None and (thread.thread_id in pins.curator_threads
                            or not curator_dependency_proof_current(pins, current)):
        return False
    if current.state == "unknown" or (previous is not None and current != previous):
        return False
    if previous is None and action.curator_enabled is False and current.state == "enabled":
        return False
    cursor = action.curator_cursor
    if cursor is None:
        return current.state == "disabled" or _curator_thread_excluded(thread, _curator_exclusions(home))
    cursors = curator_thread_cursors(home)
    if cursors is None or cursors.get(thread.thread_id, "") != cursor:
        return False
    store = ConversationStore(root, initialize=False)
    scan_budget = budget or RetentionScanBudget.default(config)
    tail = _learnable_tail(store, thread.thread_id, cursor, scan_budget)
    if tail == "partial" and retention_scan_budget.time.monotonic() >= scan_budget.deadline:
        raise reference_pins.ReferencePinScanPending()
    if tail != "curated":
        return False
    refresh_live_config(config)
    return read_live_extraction_switch(home, config) == current


# LLM: 用与后台整理同一个有界续读口 after_slice_report，从整理游标（不透明消息 ID，只作续读起点，不比大小）往后读，
#   共用本轮扫描预算；第一条未标 learning_excluded 的消息即“未整理”，读到真实末尾才算“已整理”，预算用尽、
#   读错或页数用尽都是“未确认”。
# 函数用途: 探查一个会话在整理游标之后是否还有可学习消息。
def _probe_uncurated_messages(context: _RetentionScanContext, root: Path, thread_id: str, cursor: str) -> str:
    store = context.conversation_stores.get(root)
    if store is None:
        from ..conversation.store import ConversationStore

        store = context.conversation_stores[root] = ConversationStore(root, initialize=False)
    budget = context.scan_budget if context.scan_budget is not None else RetentionScanBudget.default(context.config)
    return _learnable_tail(store, thread_id, cursor, budget)


def _learnable_tail(store, thread_id: str, cursor: str, budget) -> str:
    after = cursor
    for _page_number in range(_UNCURATED_PROBE_MAX_PAGES_COUNT):
        outcome = store.messages.after_slice_report(
            thread_id, after_message_id=after, limit=_UNCURATED_PROBE_PAGE_ROWS, budget=budget)
        if outcome.load_errors:
            return "unknown"
        rows = tuple(outcome.rows)
        if any(not (isinstance(row.metadata, dict) and row.metadata.get("learning_excluded") is True) for row in rows):
            return "uncurated"
        if outcome.partial:
            return "partial"
        if not rows:
            return "curated"
        if not outcome.has_more and len(rows) < _UNCURATED_PROBE_PAGE_ROWS:
            return "curated"
        after = str(rows[-1].message_id)
    return "unknown"


# LLM: 精确owner内投影用nofollow读取复核原报告器；缺失、坏解析/时间、链接及交付欠账不能授予快路。
# 函数用途: 确认子代理投影已经终态、交付收口且业务时间早于截止点。
def _subagent_run_settled(home: object, run_id: str, cutoff: float) -> bool:
    if not run_id.startswith("subagent-") or run_id == "subagent-" or Path(run_id).name != run_id:
        return False
    path = Path(home.owner_home_dir) / "agents" / run_id / "state.json"
    parts = ("agents", run_id, "state.json")
    try:
        raw = read_bytes_beneath(home.owner_home_dir, parts, max_bytes=RETENTION_SCAN_SLICE_BYTES, require_dir_fd=True)
        if raw is None:
            return False
        report = read_json_object_report(path, context="memory_retention.subagent_thread_projection")
        if raw != read_bytes_beneath(home.owner_home_dir, parts, max_bytes=RETENTION_SCAN_SLICE_BYTES, require_dir_fd=True):
            return False
        row = json.loads(raw)
        if row != report.payload:
            return False
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False
    return bool(report.load_error is None and row.get("run_id", run_id) == run_id
                and derived_terminal_expired(row, cutoff)
                and not any(row.get(key) for key in ("delivery_pending", "consume_pending", "callback_pending")))


# LLM: 两个共享路由只读一次；缺文件是空表，任何读取错误保护整个会话根并报告原因。
# 函数用途: 收集仍被路由或用户最近会话索引绑定的线程。
def _bound_thread_ids(root: Path, errors: list[MemoryRetentionError]) -> set[str] | None:
    bound: set[str] = set()
    unreadable = False
    for name in ("channel_bindings.json", "user_latest_threads.json"):
        path = root / name
        report = read_json_object_report(path, context="memory_retention.binding_index")
        if report.load_error is not None:
            errors.append(MemoryRetentionError("MEMORY_RETENTION_BINDING_INDEX_UNREADABLE", str(path),
                str(report.load_error.get("error_type") or "unreadable binding index")))
            unreadable = True
        else:
            bound.update(value for value in report.payload.values() if isinstance(value, str))
    return None if unreadable else bound


# LLM: thread-scoped 文件通过结构化 ID 组成；message JSONL 坏行会阻断整个会话删除。
#   转写本按 canonical 布局整体收集：热文件、分卷清单、prepared 暂存段、archive/<thread>/ 下全部冷段与索引节点；
#   清单或冷目录不可解析时整会话保守保留并报结构化错误，不能只搬热文件把冷集合留成无人认领的孤儿。
# LLM: observation/usage 按原 archive_dir_for 精确收集热账与完整冷家族，usage 另含 SQLite 四文件；
#   链接、特殊文件或不可读成员保护整会话，锁侧车不移动，ledger 不套用转写本的冷段序号校验。
#   唤醒家族经 wake_index 取：同一扫描/执行轮的调用方传入共享索引，单次调用（恢复路径）用一次性索引，结果相同。
# 函数用途: 收集一个会话的完整原文、任务、usage与唤醒家族，不移动Compact树。
def _conversation_related_paths(
    root: Path,
    thread: ConversationThread,
    *,
    wake_index: _WakeFamilyIndex | None = None,
) -> tuple[tuple[Path, ...], list[MemoryRetentionError]]:
    candidates, errors = _conversation_candidates(root, thread, wake_index=wake_index)
    return _present_conversation_paths(candidates), errors


def _conversation_candidates(
    root: Path, thread: ConversationThread, *, wake_index: _WakeFamilyIndex | None,
) -> tuple[set[Path], list[MemoryRetentionError]]:
    from ..conversation.task_history import iter_all, member_paths

    thread_id = thread.thread_id
    wake_index = wake_index if wake_index is not None else _WakeFamilyIndex(root / "wake_queue")
    errors: list[MemoryRetentionError] = []
    candidates = [
        root / "threads" / f"{thread_id}.json",
        *_transcript_member_paths(root / "messages", thread_id, errors),
        *_conversation_ledger_member_paths(_conversation_ledger_active_paths(root, thread_id)[0], errors,
                                          "MEMORY_RETENTION_CONVERSATION_OBSERVATIONS_UNREADABLE"),
        root / "goals" / f"{thread_id}.json",
        root / "background_claims" / f"{thread_id}.json",
        root / "guidance" / f"thread.{thread_id}.jsonl",
        *_conversation_usage_paths(root, thread_id, errors),
        *(root / "tasks" / f"{task_id}.json" for task_id in iter_all(root / "threads" / f"{thread_id}.json", thread)),
        *member_paths(root / "threads" / f"{thread_id}.json"),
        *wake_index.dedupe_paths(thread_id),
    ]
    messages = root / "messages" / f"{thread_id}.jsonl"
    if messages.exists() and not errors:
        report = read_jsonl_objects_report(
            messages,
            context="memory_retention.conversation_messages",
        )
        if report.load_errors or any(
            str(row.get("thread_id") or "") != thread_id for row in report.records
        ):
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_CONVERSATION_MESSAGES_INVALID",
                    str(messages),
                    "conversation transcript contains unreadable or cross-thread rows",
                )
            )
    candidates.extend(wake_index.wake_files(thread_id, errors))
    return set(candidates), errors


def _present_conversation_paths(candidates: set[Path]) -> tuple[Path, ...]:
    from ..user_space import kept_files

    return tuple(
        sorted(
            {
                path.resolve(strict=False)
                for path in candidates
                if (
                    kept_files.exists(path)
                    if kept_files.active_ref(path) is not None
                    else (path.exists() and path.is_file() and not path.is_symlink())
                )
            },
            key=str,
        )
    )


# LLM: usage路径复用原安全文件名；父目录及叶必须真实目录/普通文件，异常不当作缺失，不跟随链接。
# 函数用途: 返回线程模型用量热/冷家族与SQLite主库、WAL、SHM、journal的精确集合。
def _conversation_usage_paths(root: Path, thread_id: str, errors: list[MemoryRetentionError]) -> list[Path]:
    directory = root / "model_usage"
    paths: list[Path] = []
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise OSError("model_usage is not a real directory")
    except FileNotFoundError:
        return paths
    except OSError:
        errors.append(_state_error("MEMORY_RETENTION_CONVERSATION_USAGE_UNREADABLE", directory))
        return paths
    stem = safe_file_stem(thread_id)
    paths.extend(_conversation_ledger_member_paths(_conversation_ledger_active_paths(root, thread_id)[1], errors,
                                                 "MEMORY_RETENTION_CONVERSATION_USAGE_UNREADABLE"))
    candidates = (directory / f".{stem}-usage.sqlite3{suffix}" for suffix in ("", "-wal", "-shm", "-journal"))
    for path in candidates:
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise OSError("usage member is not a regular file")
            paths.append(path)
        except FileNotFoundError:
            continue
        except OSError:
            errors.append(_state_error("MEMORY_RETENTION_CONVERSATION_USAGE_UNREADABLE", path))
    return paths


def _conversation_ledger_active_paths(root: Path, thread_id: str) -> tuple[Path, Path]:
    """与原观察和用量写者保持相同热文件映射，供收集器与原写锁组合共用。"""
    return (root / "observations" / f"{thread_id}.jsonl",
            root / "model_usage" / f"{safe_file_stem(thread_id)}.jsonl")


def _conversation_ledger_member_paths(active: Path, errors: list[MemoryRetentionError], code: str) -> list[Path]:
    """只枚举本线程的普通文件；ledger 段名不套用 transcript 的序号连续性规则。"""
    members = []
    try:
        if not stat.S_ISDIR(active.parent.lstat().st_mode):
            raise OSError("ledger parent is not a real directory")
        if _regular_member_exists(active):
            members.append(active)
        archived, _unused_transcript_sequences = _transcript_archive_files(archive_dir_for(active))
        members.extend(archived)
        for path in members:
            if path.lstat().st_nlink != 1:
                raise OSError("ledger member is not a single regular file")
    except FileNotFoundError:
        # 缺整个家族目录是空集合；枚举中消失的成员由计划/执行指纹重验继续保守处理。
        if active.parent.exists():
            errors.append(_state_error(code, active))
    except OSError:
        errors.append(_state_error(code, active))
    return members


# LLM: 只做 lstat/目录枚举，不跟随链接、不读冷段正文；清单仍经 message_scan 原选择器解析（prepared 按已提交前缀选唯一代次）。
#   选不出唯一代次、清单引用的冷段缺失、冷段序号有空洞、出现链接或特殊文件，一律记结构化错误由调用方整会话保留。
#   prepared 暂存段名由序号决定（.<thread>.jsonl.rotation-<n>.stage，n 不超过已写出的最大冷段序号），逐个精确 lstat，
#   不扫描整个共享 messages 目录；*.lock 侧车永远不进入搬移集合。
# 函数用途: 返回一个会话 canonical 转写本的完整常规文件集合：热文件、清单、暂存段、archive/<thread>/ 下全部冷段与索引节点。
def _transcript_member_paths(messages_dir: Path, thread_id: str, errors: list[MemoryRetentionError]) -> list[Path]:
    from ..conversation.immutable_node_store import DATABASE_NAME
    from ..conversation.message_scan import transcript_manifest
    from ..conversation.transcript_position_index import (
        transcript_derived_paths,
        transcript_derived_stamp,
    )
    from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES
    from ..runtime_errors import DataCorruptionError

    hot = messages_dir / f"{thread_id}.jsonl"
    members = [hot, messages_dir / f"{thread_id}.manifest.json"]
    try:
        for path in members:
            _regular_member_exists(path)
        manifest = transcript_manifest(hot)
        archive, sequences = _transcript_archive_files(messages_dir / "archive" / thread_id)
        nodes = messages_dir / "archive" / thread_id / "index" / DATABASE_NAME
        if nodes in archive:
            members.extend(nodes.with_name(nodes.name + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)
        highest = max(sequences, default=0)
        if sorted(sequences) != list(range(1, highest + 1)):
            raise DataCorruptionError("transcript cold segment sequence has gaps")
        if manifest is not None and manifest["segment_count"] > highest:
            raise DataCorruptionError("transcript manifest references missing cold segments")
        for sequence in range(1, highest + 1):
            stage = messages_dir / f".{thread_id}.jsonl.rotation-{sequence}.stage"
            if _regular_member_exists(stage):
                members.append(stage)
        members.extend(path for path in transcript_derived_paths(hot) if transcript_derived_stamp(path) is not None)
    except (DataCorruptionError, OSError, ValueError, KeyError, TypeError) as exc:
        errors.append(
            MemoryRetentionError(
                "MEMORY_RETENTION_CONVERSATION_TRANSCRIPT_INVALID",
                str(hot),
                f"conversation transcript layout is invalid or incomplete: {type(exc).__name__}",
            )
        )
        return members
    return [*members, *archive]


# LLM: 缺失返回 False；链接、目录或特殊文件抛错，调用方据此保守保留，不把它们当作"不存在"静默跳过。
# 函数用途: 判断一个转写本成员是否为存在的普通文件。
def _regular_member_exists(path: Path) -> bool:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise OSError("conversation transcript member is not a regular file")
    return True


# LLM: archive 与本线程冷目录都须是真实目录；遍历错误显式传播，链接/特殊文件抛错，*.lock 侧车跳过不搬。
#   冷段序号只认 seg-<20 位 ASCII 数字>.jsonl 直接子项；索引节点、原子写残留等同目录普通文件一并收集。
# 函数用途: 枚举一个线程冷归档目录下的全部普通文件，并返回已写出的冷段序号。
def _transcript_archive_files(archive: Path) -> tuple[list[Path], list[int]]:
    for directory in (archive.parent, archive):
        try:
            info = directory.stat(follow_symlinks=False)
        except FileNotFoundError:
            return [], []
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("conversation transcript archive is not a regular directory")
    files: list[Path] = []
    sequences: list[int] = []

    # LLM: 遍历器回调不容忍权限等错误，防止静默漏掉冷段。
    # 函数用途: 将目录遍历错误传回扫描调用方。
    def failed(error):
        raise error

    for directory, dirs, names in os.walk(archive, followlinks=False, onerror=failed):
        base = Path(directory)
        for name in sorted((*dirs, *names)):
            info = (base / name).stat(follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise OSError("conversation transcript archive contains a symbolic link")
            if stat.S_ISDIR(info.st_mode) or name.endswith(".lock"):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise OSError("conversation transcript archive member is not a regular file")
            files.append(base / name)
            digits = name[len("seg-"):-len(".jsonl")] if name.startswith("seg-") and name.endswith(".jsonl") else ""
            if base == archive and len(digits) == 20 and digits.isascii() and digits.isdigit():
                sequences.append(int(digits))
    return files, sequences


# LLM: 唤醒目录是十万级平铺目录（生产 dedupe 7.3 万、attempts 1.9 万）；原先每个到期线程都整目录 glob 并逐个读
#   thread_id，一轮留存成为 O(线程数×目录项)。同一扫描/执行轮内按目录共享原 glob 结果：每次查询先 stat 目录，
#   代次指纹（dev/ino/size/mtime/ctime）未变且 mtime 已离开 common.cache_freshness 的粗时间窗才复用；有任何增删改名
#   就按原 glob 重列该目录，列举期间目录发生变化的结果只服务本次查询。唤醒文件按唤醒 ID 原子替换写入，所属 thread_id
#   随 ID 固定，因此复用结果与逐线程现场列举一致；只读，不移动、不改写任何唤醒记录，也不改变目录布局（回滚安全）。
# LLM: 只按每个 JSON 顶层 thread_id 判定归属；读不出的文件记 MEMORY_RETENTION_CONVERSATION_WAKE_INVALID（写入 errors），
#   不猜归属。目录：待处理的 urgent/normal、毒丸尝试账 attempts、结案 quarantine、quarantine/replayed/<id>/ 留档和
#   quarantine/archive/ 顶层的已归档结案记录（带 thread_id）。archive/ledger、archive/unreadable 与 quarantine/ledger、
#   quarantine/unreadable 一样无法归属会话，不随会话删除，由运维清理。
# 类用途: 为会话留存收集唤醒家族提供目录代次校验的共享列举，单个线程的查询不再重扫整个平铺目录。
class _WakeFamilyIndex:
    # 函数用途: 绑定一个会话的唤醒队列根目录，构造时不读盘。
    def __init__(self, wake_root: Path) -> None:
        self._wake_root = wake_root
        self._listings: dict[Path, tuple[tuple[int, int, int, int, int], Any]] = {}

    # 函数用途: 返回目录当前的列举结果；目录代次未变且已可信时复用，否则按原 glob 重新列举。
    def _listing(self, directory: Path, build):
        from ..user_space import kept_files

        if kept_files.active_dir(directory) is not None:
            tok = kept_files.change_token(directory) or 0
            stamp = (-1, -1, 0, 0, int(tok))
            cached = self._listings.get(directory)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            listing = build(directory)
            if (kept_files.change_token(directory) or 0) == tok:
                self._listings[directory] = (stamp, listing)
            else:
                self._listings.pop(directory, None)
            return listing
        before = _directory_signature(directory)
        cached = self._listings.get(directory)
        if before is not None and cached is not None and cached[0] == before:
            return cached[1]
        listing = build(directory)
        if before is not None and before == _directory_signature(directory) and cache_entry_trustworthy(before[3]):
            self._listings[directory] = (before, listing)
        else:
            self._listings.pop(directory, None)
        return listing

    def has_pending_wake(self, thread_id: str) -> bool:
        for kind in ("urgent", "normal"):
            owners, unreadable = self._listing(self._wake_root / kind, _wake_directory_owners)
            if unreadable or owners.get(thread_id):
                return True
        return False

    # 函数用途: 返回线程的唤醒去重回执候选路径，匹配规则与原 glob(f"{thread_id}.*.json") 相同。
    def dedupe_paths(self, thread_id: str) -> list[Path]:
        directory = self._wake_root / "dedupe"
        names = self._listing(directory, _sorted_json_names)
        pattern = f"{thread_id}.*.json"
        if any(char in thread_id for char in "*?["):
            return [directory / name for name in names if fnmatchcase(name, pattern)]
        prefix = f"{thread_id}."
        selected = []
        for position in range(bisect_left(names, prefix), len(names)):
            name = names[position]
            if not name.startswith(prefix):
                break
            if fnmatchcase(name, pattern):
                selected.append(directory / name)
        return selected

    # 函数用途: 返回线程名下的唤醒文件，并按原顺序补记全部读不出的唤醒文件错误。
    def wake_files(self, thread_id: str, errors: list[MemoryRetentionError]) -> list[Path]:
        wake_root = self._wake_root
        directories = (wake_root / "urgent", wake_root / "normal", wake_root / "attempts", wake_root / "quarantine",
                       wake_root / "quarantine" / "archive",
                       *self._listing(wake_root / "quarantine" / "replayed", _sorted_subdirectories))
        paths: list[Path] = []
        for directory in directories:
            owners, unreadable = self._listing(directory, _wake_directory_owners)
            errors.extend(unreadable)
            paths.extend(owners.get(thread_id, ()))
        return paths


# 函数用途: 读取目录的代次指纹；目录缺失或不可读时返回 None，调用方每次按原 glob 重新列举。
def _directory_signature(directory: Path) -> tuple[int, int, int, int, int] | None:
    try:
        return cache_stat_signature(os.stat(directory))
    except OSError:
        return None


# 函数用途: 按原 glob 列出目录里的 *.json 名并排序，供按线程前缀二分查找。
def _sorted_json_names(directory: Path) -> list[str]:
    from ..user_space import kept_files

    if kept_files.active_dir(directory) is not None:
        names = set(kept_files.listing(directory, "*.json"))
        if os.path.isdir(directory):
            names.update(path.name for path in directory.glob("*.json"))
        return sorted(names)
    return sorted(path.name for path in directory.glob("*.json"))


# 函数用途: 按原规则列出重放留档目录下的子目录。
def _sorted_subdirectories(directory: Path) -> tuple[Path, ...]:
    return tuple(sorted(path for path in directory.glob("*") if path.is_dir()))


# 函数用途: 按原 glob 列举一个唤醒目录并读出每个文件所属线程，读不出的文件记为结构化错误。
def _wake_directory_owners(directory: Path) -> tuple[dict[str, list[Path]], tuple[MemoryRetentionError, ...]]:
    from ..user_space import kept_files

    owners: dict[str, list[Path]] = {}
    unreadable: list[MemoryRetentionError] = []
    if kept_files.active_dir(directory) is not None:
        seen_names: set[str] = set()
        for name in kept_files.listing(directory, "*.json"):
            seen_names.add(name)
            path = directory / name
            owners.setdefault(_wake_file_thread(path, unreadable), []).append(path)
        if os.path.isdir(directory):
            for path in directory.glob("*.json"):
                if path.name not in seen_names:
                    owners.setdefault(_wake_file_thread(path, unreadable), []).append(path)
        return owners, tuple(unreadable)
    if directory.exists():
        for path in directory.glob("*.json"):
            owners.setdefault(_wake_file_thread(path, unreadable), []).append(path)
    return owners, tuple(unreadable)


# LLM: 读不出的文件把结构化错误追加进 errors 并返回空串（空串不会等于任何真实 thread_id）。
# 函数用途: 读出一个唤醒相关文件顶层记录的 thread_id。
def _wake_file_thread(path: Path, errors: list[MemoryRetentionError]) -> str:
    report = read_json_object_report(path, context="memory_retention.conversation_wake")
    if report.load_error is None:
        return str(report.payload.get("thread_id") or "")
    errors.append(MemoryRetentionError("MEMORY_RETENTION_CONVERSATION_WAKE_INVALID", str(path), "wake state is unreadable"))
    return ""


# LLM: 单次lstat判类型和mtime；包括链接检查阶段的IO失败均记诊断，不因Python版本把错误吞为空文件。
# 函数用途: 规划过期文件，必要时使用原可恢复回收站。
def _expired_file_actions(
    *,
    category: str,
    root: Path,
    days: int,
    pattern: str,
    now: datetime,
    excluded_roots: frozenset[Path],
    errors: list[MemoryRetentionError],
    protection: tuple[_RetentionPins, object] | None = None,
) -> list[MemoryRetentionAction]:
    if days <= 0 or not root.exists():
        return []
    cutoff = now.timestamp() - days * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    for path in sorted(root.rglob(pattern)):
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            errors.append(_state_error("MEMORY_RETENTION_FINGERPRINT_INVALID", path))
            continue
        if stat.S_ISLNK(info.st_mode):
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_SYMLINK_SKIPPED",
                    str(path),
                    "retention never follows symbolic links",
                )
            )
            continue
        if not stat.S_ISREG(info.st_mode) or _inside_any(path, excluded_roots):
            continue
        if info.st_mtime >= cutoff:
            continue
        if protection is not None and protection[0].protects(path, errors):
            continue
        trash_home = protection[1] if protection is not None and category in {"daily", "compact"} else None
        actions.append(
            _action(
                category=category,
                operation="trash_file" if trash_home is not None else "delete_file",
                path=path,
                reason=f"older_than_{days}_days",
                destination=(_trash_destination(trash_home, category=category, path=path, now=now)
                             if trash_home is not None else None),
                proof=_ActionProof(
                    source_fingerprint=file_fingerprint(path),
                    cutoff_timestamp=cutoff,
                ),
            )
        )
    return actions


# LLM: 任意类型的pending保护件或读取失败均拒清理；未确认提交不能只靠trashed墓碑取得删除权。
# 函数用途: 观察回收事务是否仍持有未完成保护，不修改或清理保护件。
def _trash_transaction_pending(container):
    try:
        (container / _TRASH_COMMIT_PENDING).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


# LLM: purge只接受明确trashed、moved_at及已移除的pending；未知状态或未确认提交先保留，再复核引用。
# 函数用途: 规划回收站最终删除，保留宽限期内重新被引用的材料。
def _trash_actions(
    *,
    home: object,
    days: int,
    now: datetime,
    errors: list[MemoryRetentionError],
    conversation_roots: tuple[Path, ...] = (),
    protection: tuple[_RetentionPins, bool] | None = None,
) -> list[MemoryRetentionAction]:
    root = Path(home.owner_trash_dir)
    if days <= 0 or not root.exists():
        return []
    cutoff = now.timestamp() - days * _DAY_SECONDS
    actions: list[MemoryRetentionAction] = []
    retention_root = root / "retention"
    for tombstone in sorted(retention_root.glob("*/*/tombstone.json")) if retention_root.exists() else ():
        report = read_json_object_report(tombstone, context="memory_retention.trash_tombstone")
        moved = _timestamp(report.payload.get("moved_at")) if report.load_error is None else None
        if moved is None:
            errors.append(_state_error("MEMORY_RETENTION_TOMBSTONE_INVALID", tombstone))
            continue
        if (report.payload.get("status") != "trashed" or "restore" in report.payload
                or _trash_transaction_pending(tombstone.parent)):
            continue
        # 旧记忆与Compact回收副本仍须可恢复；最终移除留给D-173-RESTORE，不能继续按龄清除。
        if report.payload.get("category") in {"daily", "curator_run", "compact"}:
            continue
        if moved < cutoff:
            container = tombstone.parent
            if protection is None:
                protection = current_retention_pins(home, conversation_roots, errors, now=now)
            pins, complete = protection
            if (not complete and not pins.complete_for(container, errors)) or trash_payload_pinned(pins, container, errors):
                continue
            actions.append(
                _action(
                    category="trash",
                    operation="delete_tree",
                    path=container,
                    reason=f"trashed_older_than_{days}_days",
                    proof=_ActionProof(
                        authority_path=tombstone,
                        authority_fingerprint=file_fingerprint(tombstone),
                        source_fingerprint=tree_fingerprint(container),
                        cutoff_timestamp=cutoff,
                    ),
                )
            )
    return actions


def _workspace_thread_roots(home, previous=None):
    """Remember membership only within the existing pin snapshot, bound to this database's identity and revision."""
    from ..user_space import kept_files
    from ..user_space.kept_file_families import _valid_wildcard_value

    owner = Path(home.owner_home_dir)
    workspace = Path(home.owner_workspace_dir)
    if workspace != owner / "workspace":
        return None, ()
    try:
        with kept_files.readonly_probe_scope(owner) as connection:
            conn = connection()
            if conn is None or not kept_files.is_name_marked(owner, "user_ws_conv_thread"):
                return None, ()
            row = conn.execute(
                "SELECT changes FROM kept_families WHERE family='user_ws_conv_thread' AND enabled=1"
            ).fetchone()
            if row is None:
                raise OSError("committed workspace thread family lost its revision")
            info = kept_files.db_path_for_root(owner, "user").stat(follow_symlinks=False)
            stamp = (info.st_dev, info.st_ino, int(row[0]))
            if previous is not None and stamp == previous[0]:
                return previous
            roots = []
            for name in kept_files.probe_wildcard_prefixes(owner, "user_ws_conv_thread"):
                if not _valid_wildcard_value(name):
                    raise OSError("invalid workspace name in committed thread family")
                root = workspace / "runtime/workspaces" / name / "conversations"
                kept_files.verify_directory_path(owner, root / "threads")
                roots.append(root)
            return stamp, tuple(roots)
    except sqlite3.Error as exc:
        raise OSError("committed workspace thread scope is unreadable") from exc


# LLM: 用scandir传播发现错误；目录与缺失threads也登记pin失效源，新建会话根不能漏掉，链接仍拒绝。
# 函数用途: 严格发现标准ConversationStore根（含直连与runtime布局），保证pin发现完整性。
def _conversation_roots(home: object, explicit: tuple[Path, ...]) -> tuple[Path, ...]:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import resolve_kept_dir_ref

    discovered = list(explicit)
    owner_home = getattr(home, "owner_home_dir", None)
    if owner_home is not None:
        discovered.append(Path(owner_home) / "conversations")
    runtime = Path(home.owner_workspace_dir) / "runtime" / "workspaces"
    watch_pin_source(runtime)
    try:
        runtime.stat()
    except FileNotFoundError:
        pass
    else:
        if runtime.is_symlink():
            raise OSError("retention discovery root is a symlink")
        with os.scandir(runtime) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise OSError("retention discovery child is a symlink", entry.path)
                if entry.is_dir(follow_symlinks=False):
                    discovered.append(Path(entry.path) / "conversations")
    if owner_home is not None:
        _, committed = _workspace_thread_roots(home)
        discovered.extend(committed)
    result: list[Path] = []
    for raw in dict.fromkeys(discovered):
        path = Path(raw).expanduser()
        watch_pin_source(path)
        watch_pin_source(path / "threads")
        try:
            info = (path / "threads").stat(follow_symlinks=False)
        except FileNotFoundError:
            ref = resolve_kept_dir_ref(path / "threads")
            if ref is None or owner_home is None or ref.root != Path(owner_home):
                continue
            kept_files.verify_directory_path(ref.root, path / "threads")
            with kept_files.readonly_probe_scope(ref.root):
                if not kept_files.is_family_marked(ref.root, ref.family):
                    continue
                names, _, _ = kept_files.listing_page(path / "threads", "*.json", limit=1)
            if not names:
                continue
        else:
            if not stat.S_ISDIR(info.st_mode):
                raise OSError("retention conversation root is unsafe")
        if path == Path(path.anchor) or path.is_symlink():
            raise OSError("retention conversation root is unsafe")
        result.append(path.resolve(strict=False))
    return tuple(dict.fromkeys(result))


# LLM: 证明字段把规划动作绑定到精确权威与来源快照，供执行时重新验证，不能凭动作类别猜证据。
# 类用途: 聚合 retention 动作的状态权威、指纹、记录编号、截止时间和关联路径。
@dataclass(frozen=True)
class _ActionProof:
    authority_path: Path | None = None
    authority_status: str = ""
    authority_fingerprint: str = ""
    source_fingerprint: str = ""
    record_id: str = ""
    cutoff_timestamp: float | None = None
    related_paths: tuple[Path, ...] = ()
    curator_cursor: str | None = None
    curator_enabled: bool | None = None
    curator_switch: ExtractionSwitchRead | None = None


# LLM: 动作构造器统一生成稳定 ID，防止各扫描器自行定义互相冲突的幂等语义。
# 函数用途: 将基础动作字段与可重验证证据组合成完整 retention 动作。
def _action(
    *,
    category: str,
    operation: str,
    path: Path,
    reason: str,
    destination: Path | None = None,
    proof: _ActionProof | None = None,
) -> MemoryRetentionAction:
    evidence = proof or _ActionProof()
    return MemoryRetentionAction(
        action_id=retention_action_id(
            category=category,
            operation=operation,
            path=path,
            record_id=evidence.record_id,
            cutoff_timestamp=evidence.cutoff_timestamp,
        ),
        category=category,
        operation=operation,
        path=path,
        reason=reason,
        destination=destination,
        authority_path=evidence.authority_path,
        authority_status=evidence.authority_status,
        authority_fingerprint=evidence.authority_fingerprint,
        source_fingerprint=evidence.source_fingerprint,
        record_id=evidence.record_id,
        cutoff_timestamp=evidence.cutoff_timestamp,
        related_paths=evidence.related_paths,
        curator_cursor=evidence.curator_cursor,
        curator_enabled=evidence.curator_enabled,
        curator_switch=evidence.curator_switch,
    )


# LLM: 状态读取不容忍坏 JSON 或空对象；调用方据此保护相应目录。
# 函数用途: 加载 task/subagent state 并记录稳定错误。
def _read_state(
    path: Path,
    errors: list[MemoryRetentionError],
    *,
    code: str,
) -> dict[str, Any] | None:
    report = read_json_object_report(path, context="memory_retention.state")
    if report.load_error is not None or not report.payload:
        from ..user_space.run_workspace import empty_workspace_state

        if empty_workspace_state(path, missing_ok=path.with_name("run_workspace.json").is_file()):
            return None  # 未写状态没有回收资格，引用扫描另核冻结身份。
        errors.append(_state_error(code, path))
        return None
    return report.payload


# LLM: 任务输出目录只认规范 work/blobs 和已有 subagent artifacts 结构，不按正文或文件名猜任务状态。
# 函数用途: 找出一个任务下可按终态清理的工具大输出目录。
def _task_tool_output_dirs(task_root: Path) -> tuple[Path, ...]:
    canonical = task_root / "work" / "blobs" / "tool_outputs"
    found = [canonical] if canonical.is_dir() and not canonical.is_symlink() else []
    agents = task_root / "work" / "agents"
    if agents.exists():
        found.extend(
            path
            for path in agents.glob("*/artifacts/tool_outputs")
            if path.is_dir() and not path.is_symlink()
        )
    return tuple(sorted(dict.fromkeys(found), key=str))


# LLM: canonical_state 优先于 state，二者都不存在时不猜子代理终态。
# 函数用途: 定位子代理唯一可用状态权威。
def _subagent_state_path(run_root: Path) -> Path | None:
    for name in ("canonical_state.json", "state.json"):
        path = run_root / name
        if path.is_file() and not path.is_symlink():
            return path
    return None


# LLM: trash 目标绑定时间、类别和源路径 hash；绝不能落到 owner_trash_dir 之外。
# 函数用途: 为可恢复删除生成唯一目标目录。
def _trash_destination(home: object, *, category: str, path: Path, now: datetime) -> Path:
    digest = hashlib.sha256(str(path.resolve(strict=False)).encode("utf-8")).hexdigest()[:12]
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    return Path(home.owner_trash_dir) / "retention" / category / f"{stamp}-{path.name}-{digest}"


# LLM: 只有严格小写64hex可作删除证据；missing/unreadable及任何非字符串都拒绝。
# 函数用途: 校验指纹是否为完整SHA256摘要。
def valid_fingerprint(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


# LLM: 同一FD读前/读后身份须相同且绑定原路径；非阻塞nofollow打开防FIFO替换挂起，不漂白读错。
# 函数用途: 用64KiB块计算稳定普通文件的SHA256，分别返回missing或unreadable。
def _transcript_sqlite_fingerprint(path: Path, *, plan=False) -> str | None:
    if path.parent.name != "messages" or ".dedupe.sqlite3" not in path.name:
        return None
    from ..conversation.transcript_position_index import (
        transcript_derived_hot,
        transcript_derived_paths,
        transcript_derived_stamp,
    )

    hot = transcript_derived_hot(path)
    if hot is None or path not in transcript_derived_paths(hot)[1:]:
        return None
    try:
        info = transcript_derived_stamp(path)
    except OSError:
        return "unreadable"
    if info is None:
        return "missing"
    return _stat_fingerprint(info, plan=plan)


def _stat_fingerprint(info: os.stat_result, *, plan: bool) -> str:
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_nlink, info.st_mtime_ns)
    if plan:
        identity += (info.st_ctime_ns,)
    return hashlib.sha256(repr(identity).encode("ascii")).hexdigest()


# LLM: 会话的节点库和旧用量库可能正被本进程别的线程连着，关闭同 inode 的任一描述符会释放那些连接的全部记录锁。
#   规划不持任何门，所以这些库连同旁车只比身份；正文摘要只在执行方排空连接后算（见 retention_apply._drain_node_store）。
# 函数用途: 返回会话家族里一个 SQLite 文件的规划身份；不是 SQLite 文件时返回 None。
def _sqlite_member_identity(path: Path) -> str | None:
    if _SQLITE_MEMBER.search(path.name) is None:
        return None
    try:
        info = path.lstat()
    # absent: 库刚被整理掉；按缺失使本次动作失效，下一轮重新规划
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    return _stat_fingerprint(info, plan=True) if stat.S_ISREG(info.st_mode) else "unreadable"


def file_fingerprint(path: Path) -> str:
    from ..user_space import kept_files

    if kept_files.active_ref(path) is not None:
        try:
            found = kept_files.read_with_stat(path)
        except OSError:
            return "unreadable"
        if found is None:
            return "missing"
        return hashlib.sha256(found[0]).hexdigest()
    observed = _transcript_sqlite_fingerprint(path)
    if observed is not None:
        return observed
    try:
        with _fingerprint_chunks(path) as (descriptor, chunks):
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                return "unreadable"
            digest = hashlib.sha256()
            for chunk in chunks:
                digest.update(chunk)
            after = os.fstat(descriptor)
            current = path.stat(follow_symlinks=False)
        if _file_identity(before) != _file_identity(after) or _file_identity(after) != _file_identity(current):
            return "unreadable"
        return digest.hexdigest()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


# LLM: 换库门（sqlite_connections_locked_out）自己就开着旧用量库：另开再关会把门上的锁一起放掉，所以借它的描述符读，
#   不移动它的读位置也不关闭它。其它文件照旧自己打开。
# 函数用途: 交出要读的描述符和按 64KiB 分块的正文。
@contextmanager
def _fingerprint_chunks(path: Path):
    if path.name.endswith(".sqlite3"):
        info = path.lstat()
        held, _header = scan_open_sqlite_header((info.st_dev, info.st_ino))
        if held is not None:
            yield held, _borrowed_chunks(held)
            return
    with _fingerprint_source(path) as source:
        yield source.fileno(), iter(partial(source.read, 65536), b"")


def _borrowed_chunks(descriptor: int):
    offset = 0
    while chunk := os.pread(descriptor, 65536, offset):
        yield chunk
        offset += len(chunk)


# LLM: 不跟随最终链接并非阻塞打开，再由调用者fstat验证普通文件；fdopen失败也关闭原FD。
# 函数用途: 为流式指纹取得安全二进制句柄，避免FIFO使维护无限阻塞。
def _fingerprint_source(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    try:
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


# LLM: ctime补强同大小改写检测；与任务要求的dev/ino/size/mtime_ns同时核对，不授予写权限。
# 函数用途: 提取文件快照身份供流式读取验证。
def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


# LLM: 任一来源或权威摘要无效即取消动作并记录路径级诊断，目录组合也不能漂白坏成员。
# 函数用途: 为所有扫描类别统一执行指纹准入门。
def _validated_actions(actions, errors):
    accepted = []
    for action in actions:
        checks = ([(action.path, action.source_fingerprint)] if action.operation != "candidate_delete" else [])
        if action.authority_path is not None:
            checks.append((action.authority_path, action.authority_fingerprint))
        bad = [path for path, digest in checks if not valid_fingerprint(digest)]
        if bad:
            errors.extend(_state_error("MEMORY_RETENTION_FINGERPRINT_INVALID", path) for path in bad)
        else:
            accepted.append(action)
    return accepted


# LLM: 目录枚举/任一成员缺失或不可读都返回无效标记，成员检查集中于_tree_member_material，不漂白错误。
# 函数用途: 计算目录快照，失败关闭并且不跟随链接。
def tree_fingerprint(path: Path) -> str:
    try:
        info = path.stat(follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            return file_fingerprint(path)
        if not stat.S_ISDIR(info.st_mode):
            return "unreadable"
        material: list[str] = []
        for item in _walk_files(path, include_dirs=True):
            material.append(_tree_member_material(path, item))
        return hashlib.sha256("\n".join(sorted(material)).encode("utf-8")).hexdigest()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


# LLM: 仅普通目录或有效摘要普通文件可进入组合；链接/特殊文件/坏hash抛错令外层无效。
# 函数用途: 为目录指纹生成一个成员的安全材料。
def _tree_member_material(root: Path, item: Path) -> str:
    relative = item.relative_to(root)
    member = item.stat(follow_symlinks=False)
    if stat.S_ISDIR(member.st_mode):
        return f"D:{relative}"
    if stat.S_ISREG(member.st_mode):
        digest = file_fingerprint(item)
        if valid_fingerprint(digest):
            return f"F:{relative}:{digest}"
    raise OSError("retention tree member is unreadable")


# LLM: 多路径摘要仅组合真实有效文件hash；任何坏成员都使外层无效。
# 函数用途: 安全计算一组精确文件的稳定指纹。
def paths_fingerprint(paths: tuple[Path, ...], *, member_fingerprints: dict[Path, str] | None = None,
                      transcript_hot: Path | None = None) -> str:
    if transcript_hot is not None:
        from ..common.json_io import locked_json_path
        from ..conversation.transcript_position_index import transcript_derived_paths

        sqlite_members = set(transcript_derived_paths(transcript_hot)[1:]).intersection(paths)
        try:
            lock_path = transcript_hot.with_name(transcript_hot.name + ".lock")
            if sqlite_members and _regular_member_exists(lock_path):
                with locked_json_path(transcript_hot, blocking=False):
                    sqlite_identities = {
                        path: _transcript_sqlite_fingerprint(path, plan=True) for path in sqlite_members
                    }
            else:
                # 只读计划不创建新锁。执行仍在真实消息锁及 SQLite 排它门内复核。
                sqlite_identities = {
                    path: _transcript_sqlite_fingerprint(path, plan=True) for path in sqlite_members
                }
                if sqlite_members and _regular_member_exists(lock_path):
                    return "unreadable"
        except OSError:
            return "unreadable"
    else:
        # 执行方已持原消息锁。非 SQLite 成员的指纹仍按原完整字节计算。
        sqlite_identities = {path: value for path in paths
                             if (value := _transcript_sqlite_fingerprint(path, plan=True)) is not None}
    material = []
    for path in sorted(paths, key=str):
        sqlite_digest = sqlite_identities.get(path) or _sqlite_member_identity(path)
        digest = file_fingerprint(path) if sqlite_digest is None else sqlite_digest
        if not valid_fingerprint(digest):
            return "unreadable"
        if member_fingerprints is not None:
            # 回收清单里一直记正文摘要，新旧版本都按它核对搬回来的文件。
            member = digest if sqlite_digest is None else file_fingerprint(path)
            if not valid_fingerprint(member):
                return "unreadable"
            member_fingerprints[path] = member
        material.append(f"{path}:{digest}")
    return hashlib.sha256("\n".join(material).encode("utf-8")).hexdigest()


# LLM: os.walk错误显式传播；记录发现目录与缺失根，变化使阶段pin视图失效，不跟随链接。
# 函数用途: 严格枚举目录，供指纹和pin来源扫描复用。
def _walk_files(root: Path, *, include_dirs: bool = False, recursive: bool = True):
    watch_pin_source(root)
    try:
        info = root.stat(follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("retention root is not a regular directory")
    # LLM: 遍历器回调不容忍权限等错误，防止静默漏文件。
    # 函数用途: 将目录遍历错误传回扫描调用方。
    def failed(error):
        raise error
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=failed):
        base = Path(directory)
        watch_pin_source(base)
        for name in sorted(dirs):
            child = base / name
            if child.is_symlink():
                raise OSError("retention never follows symbolic links")
            if include_dirs:
                yield child
        for name in sorted(files):
            child = base / name
            if child.is_symlink():
                raise OSError("retention never follows symbolic links")
            yield child
        if not recursive:
            dirs.clear()


# LLM: pin为单次扫描临时投影，不是第二份权威；仅解析结构化引用字段，绝不解析正文。
# 类用途: 保存被引用的路径和记录ID，供扫描与执行阶段统一保护文件。
class _PinPaths(MutableSet):
    """写入时维护路径哈希投影，查询无需补扫历史；共享祖先按引用数移除。"""

    def __init__(self, values=()):
        self.values = set()
        self.ancestors = Counter()
        self.update(values)

    def __contains__(self, value):
        return str(value) in self.values

    def __iter__(self):
        return map(Path, self.values)

    def __len__(self):
        return len(self.values)

    def add(self, value):
        from .retention import _path_and_ancestor_keys

        value = str(value)
        if value in self.values:
            return
        self.values.add(value)
        self.ancestors.update(_path_and_ancestor_keys((Path(value).parent,)))

    def discard(self, value):
        value = str(value)
        if value in self.values:
            self.values.remove(value)
            self._forget(value)

    def _forget(self, value):
        from .retention import _path_and_ancestor_keys

        for key in _path_and_ancestor_keys((Path(value).parent,)):
            self.ancestors[key] -= 1
            if not self.ancestors[key]:
                del self.ancestors[key]

    def pop(self):
        value = self.values.pop()
        self._forget(value)
        return Path(value)

    def update(self, values=(), extra_values=()):
        for items in (values, extra_values):
            for value in items:
                self.add(value)

    def clear(self):
        self.values.clear()
        self.ancestors.clear()

    def overlaps(self, path):
        from .retention import _path_and_ancestor_keys, _path_keys

        return (any(key in self.ancestors for key in _path_keys(path))
                or bool(_path_and_ancestor_keys((path,)) & self.values))


@dataclass
class _RetentionPins:
    home: Path
    paths: set[Path] = field(default_factory=set)
    ids: set[str] = field(default_factory=set)
    completed_task_children: dict[Path, tuple[tuple[int, ...] | None, frozenset[str]]] = field(default_factory=dict)
    held_task_ids: frozenset[str] = frozenset()
    complete: bool = True
    curator_complete: bool = True
    curator_threads: set[str] = field(default_factory=set)
    curator_cursors: dict[str, str] = field(default_factory=dict)
    curator_switch: ExtractionSwitchRead | None = None
    curator_sources: dict[Path, tuple | None] = field(default_factory=dict)
    curator_retirements: dict[Path, dict] = field(default_factory=dict)
    curator_unpublished: set[Path] = field(default_factory=set)
    curator_journal_source: tuple[Path, tuple | None] | None = None
    curator_unresolved: set[str] = field(default_factory=set)
    target_rebuild: Any = field(default=None, repr=False)
    verified_targets: set[Path] = field(default_factory=set, repr=False)
    resolutions: set[tuple[str, str, bool]] = field(default_factory=set, repr=False)
    _projection: Any = field(default=None, repr=False, compare=False)
    _digest: str = field(default="", repr=False, compare=False)
    deferred_reason: str = ""

    def content_digest(self) -> str:
        return self._digest or f"{sum(_pin_item_hash(k, v.encode('utf-8', 'surrogatepass')) for k, s in ((0, self.ids), (1, self.paths.values)) for v in s) % (1 << 256):064x}"

    def still_current(self) -> bool:
        if self._projection is None or (s := self._projection()) is None or s.closed or not s.lock.acquire(blocking=False):
            return self.complete if self._projection is None else False
        try:
            with s.kept_files.readonly_probe_scope(self.home):
                if s.closed or s.value is None or s.value[0] is not self or s._batch_sweep():
                    return not s.closed and s.value is not None and s.value[0] is self
                same = s.assembled is not None and s.assembled[0] is self
                s._reopen_verification()
                s.budget = RetentionScanBudget.default(s.config)
                return bool(same and (res := s.current(errs := [])) and not errs and res[1] and res[0] is self)
        finally:
            s.lock.release()

    def __setattr__(self, name, value):
        if name == "paths" and not isinstance(value, _PinPaths):
            value = _PinPaths(value)
        object.__setattr__(self, name, value)

    # LLM: 只为确切目标重核全体来源；仅开读前追加可采用新FD快照，损坏/不可读/读中变化始终False。
    # 函数用途: 将无关的读取起点竞态与目标保护解耦，绝不从源位置猜没有引用。
    def complete_for(self, path: Path, errors: list[MemoryRetentionError]) -> bool:
        target = path.resolve(strict=False)
        if self.complete or target in self.verified_targets:
            return True
        if self.target_rebuild is None:
            return False
        with target_pin_read():
            recovered, complete = self.target_rebuild(errors)
        if not complete:
            return False
        self.paths.update(recovered.paths)
        self.ids.update(recovered.ids)
        self.verified_targets.add(target)
        return True

    # LLM: 只收引用元数据；相对路径同时按owner和来源目录解释，保守多保护、不扩大删除范围。
    # 函数用途: 递归收集引用容器里的路径和ID，忽略摘要等正文。
    def collect(self, value: object, source: Path, *, reference: bool = False) -> None:
        for _ in self.collect_steps(value, source, reference=reference):
            pass

    def collect_steps(self, value: object, source: Path, *, reference: bool = False):
        # 容器遍历每步都检查时间，实际引用叶子另计条目；空元数据不挤占候选记录的条目预算。
        yield 0
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"content", "summary", "quote", "text", "reason", "note"}:
                    continue
                if key == "source_range" and isinstance(item, dict) and item.get("kind") == "input":
                    messages = item.get("messages")
                    if isinstance(messages, dict):
                        for thread_id in messages:
                            if isinstance(thread_id, str) and thread_id:
                                self.ids.add(thread_id)
                                yield 1
                selected = reference or key in {"source", "path", "file_path", "cold_detail_ref"} or any(
                    part in key for part in ("_ref", "_source", "checkpoint", "legal_hold"))
                yield from self.collect_steps(item, source, reference=selected)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from self.collect_steps(item, source, reference=reference)
        elif reference and isinstance(value, str) and value:
            yield 1
            self.ids.add(value)
            text = value.removeprefix("file://").removeprefix("file:").split("#", 1)[0]
            if "/" in text or text.endswith((".json", ".jsonl")):
                path, allow_dir = Path(text), ".." not in Path(text).parts and Path(text).name not in ("", ".", "..")
                for written in ((root / path) for root in ((self.home, source.parent) if not path.is_absolute() else (Path("/"),))):
                    self.paths.add(resolved := written.resolve(strict=False))
                    self.resolutions.add((str(written.parent), str(parent), False) if allow_dir and not os.path.lexists(parent := written.parent.resolve(strict=False)) else (str(written), str(resolved), True))

    # LLM: 路径重叠双向保护；content_path仅供trash读取真实payload，不读取墓碑声明的外部原路径。
    # 函数用途: 判断文件或目录是否被引用；坏记录不按零引用处理。
    def protects(self, path: Path, errors: list[MemoryRetentionError], *, content_path: Path | None = None) -> bool:
        resolved = path.resolve(strict=False)
        if self.paths.overlaps(resolved):
            return True
        if path.name in self.ids or path.stem in self.ids:
            return True
        if not self.ids or path.suffix not in {".json", ".jsonl"}:
            return False
        try:
            with closing(_pin_rows(content_path or path, jsonl=path.suffix == ".jsonl")) as rows:
                return any(_row_has_pinned_id(row, self.ids) for row in rows)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            errors.append(_state_error("MEMORY_RETENTION_PIN_SOURCE_UNREADABLE", path))
            return True


# LLM: ID只取结构化身份字段；不搜索content/summary字符串，引用不能成为语义授权。
# 函数用途: 检查过期Daily/Compact行身份是否仍被引用。
def _row_has_pinned_id(value: object, ids: set[str]) -> bool:
    if isinstance(value, list):
        return any(_row_has_pinned_id(item, ids) for item in value)
    if not isinstance(value, dict):
        return False
    for key, item in value.items():
        if (key == "id" or key.endswith("_id")) and isinstance(item, str) and item in ids:
            return True
        if isinstance(item, (dict, list)) and _row_has_pinned_id(item, ids):
            return True
    return False


# LLM: 仅源代次变化可重试，权限/坏JSON不靠重试漂白；filename用于只隔离依赖域。
# 类用途: 区分正常并发追加与真正不可读取的pin来源。
class _PinReadChanged(OSError):
    pass


class _CandidatePinSourceUnreadable(OSError):
    """候选权威账格式损坏；维护入口必须保留原整份拒绝边界。"""


def _resolution_unchanged(entry: tuple[str, str, bool], checked: dict) -> bool:
    if entry not in checked:
        checked[entry] = (actual := str(Path(entry[0]).resolve(strict=False))) == entry[1] and (entry[2] or not os.path.lexists(actual))
    return checked[entry]


# LLM: 借用真实二进制源，仅对解析已读取的字节做摘要；不额外读文件，不把读前完成当作读后完成。
# 类用途: 比对JSON解析流和读前观察（小文件整份、大文件切片），抓住预验后或读中的粗时钟改写。
class _PinDigestReader(io.RawIOBase):
    # LLM: 绑定来自该路径读前观察，post进度由解析后recheck作废，外层拥有原reader的关闭责任。
    # 函数用途: 准备不持有正文副本的流式摘要器。
    def __init__(self, path, raw, binding):
        super().__init__()
        self.path, self.raw, self.binding = path, raw, binding
        self.verified = False

    # LLM: 只读包装器，不改变FD身份。
    # 函数用途: 告知缓冲包装器可以读取。
    def readable(self):
        return True

    # LLM: 返回底层真实FD供_pin_rows首末验证。
    # 函数用途: 保留FD身份检查入口。
    def fileno(self):
        return self.raw.fileno()

    # LLM: 每次只消费包装器请求的实际字节交绑定摘要，EOF必须与读前观察一致。
    # 函数用途: 在正常解析读取中流式校验，不另开来源或重复读取正文。
    def readinto(self, buffer):
        raw = self.raw.read1(min(len(buffer), reference_pins._pin_source_chunk_bytes()))
        if not raw:
            self.verify()
            return 0
        buffer[:len(raw)] = raw
        self.binding.update(raw)
        return len(raw)

    # LLM: 只有真实EOF及长度、整份摘要或全部切片相等才接受解析流，变化清掉切片状态并走原有有界竞态重试。
    # 函数用途: 禁止旧解析结果与新来源摘要配对。
    def verify(self):
        if self.verified:
            return
        if not self.binding.matches():
            raise _PinReadChanged(11, "pin source changed while reading", str(self.path))
        self.verified = True


# LLM: 读前预验partial禁止打开解析器；post阶段已有完整基线时可重解析，由流式切片比对保证正文等于基线。
#   目标复核只容同inode非缩短的打开前追加并重置来源，解析流与读后都须验证。
# 函数用途: 流式严格读取pin来源，防止把旧解析结果与读后新摘要组成缓存。
def _pin_rows(path: Path, *, required: bool = False, jsonl: bool | None = None):
    if path.name == "task.json":
        from ..user_space import kept_files
        from ..user_space.kept_file_families import resolve_kept_path

        ref = resolve_kept_path(path)
        if ref is not None and ref.family.name == "user_runtime_fact_task" and kept_files.is_family_marked(ref.root, ref.family):
            row = json.loads(kept_files.read(path))
            if not isinstance(row, dict):
                raise ValueError("stored runtime fact is not an object")
            yield row
            return
    try:
        before = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        watch_pin_source(path)
        if required:
            raise
        return
    if not stat.S_ISREG(before.st_mode):
        raise OSError("pin source is not a regular file")
    watch_pin_source(path)
    sources = reference_pins._SOURCES.get()
    if (sources is not None and path in sources and not reference_pins._is_complete_stamp(sources[path])
            and reference_pins._RESUMABLE_DIGESTS.get(path, {}).get("phase") != "post"):
        raise reference_pins._PartialPinVerification("MEMORY_RETENTION_PIN_SOURCE_UNREADABLE")
    raw = _fingerprint_source(path)
    try:
        opened = os.fstat(raw.fileno())
        if target_pin_read_enabled() and (before.st_dev, before.st_ino, before.st_mode) == (
                opened.st_dev, opened.st_ino, opened.st_mode) and opened.st_size >= before.st_size:
            if _file_identity(before) != _file_identity(opened):
                before = opened
                reference_pins.rebaseline_watched_pin_source(path)
                if sources is not None and not reference_pins._is_complete_stamp(sources.get(path)):
                    raise reference_pins._PartialPinVerification("MEMORY_RETENTION_PIN_SOURCE_UNREADABLE")
        if _file_identity(before) != _file_identity(opened):
            raise _PinReadChanged(11, "pin source changed before reading", str(path))
        binding = reference_pins.ParsedPinBytes(path)
        verifier = _PinDigestReader(path, raw, binding) if binding.bound else None
        reader = io.BufferedReader(verifier) if verifier is not None else raw
        with io.TextIOWrapper(reader, encoding="utf-8") as source:
            is_jsonl = jsonl if jsonl is not None else path.suffix == ".jsonl"
            if not is_jsonl and before.st_size == 0:
                rows = (_unwritten_task_pin(path),)
            else:
                rows = (json.loads(line) for line in source if line.strip()) if is_jsonl else (json.load(source),)
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("pin source contains non-object rows")
                yield row
            if verifier is not None:
                verifier.verify()
            if _file_identity(before) != _file_identity(os.fstat(source.fileno())):
                raise _PinReadChanged(11, "pin source changed while reading", str(path))
    finally:
        raw.close()
    if _file_identity(before) != _file_identity(path.stat(follow_symlinks=False)):
        raise _PinReadChanged(11, "pin source changed while reading", str(path))
    reference_pins.recheck_pin_sources((path,))
    watch_pin_source(path)


def _unwritten_task_pin(path: Path) -> dict:
    from ..user_space.run_workspace import unwritten_workspace_state

    state = unwritten_workspace_state(path)
    if not state:
        raise ValueError(f"空状态无法核实运行身份 {path}")
    # 预览不写盘，只保护这一棵。留存执行和运行目录维护共用原状态写门。
    return state


# LLM: JSON对象入口完整耗尽读取器以核对首末FD和路径，不允许未验证首行充当权威状态。
# 函数用途: 读取唯一pin状态对象，缺失或多对象拒绝。
def _pin_object(path: Path) -> dict[str, Any]:
    contents = reference_pins._SOURCE_CONTENTS.get()
    buffered = contents.get("object_input") if contents is not None else None
    if buffered is not None and buffered[0] == path and buffered[1] == b"":
        return _unwritten_task_pin(path)
    rows = ([json.loads(buffered[1].decode("utf-8"))] if buffered is not None and buffered[0] == path
            else list(_pin_rows(path, required=True)))
    if len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError("pin source requires exactly one object")
    return rows[0]


# LLM: 墓碑声明只作pin路径映射，正文只读当前容器payload；坏墓碑或坏正文关闭purge，绝不读source外部文件。
# 函数用途: 保护回收站中仍被原路径、实际路径或记录ID引用的材料。
def _curator_source_current(path, expected):
    try:
        stamp = reference_pins._metadata_stamp(path.stat(follow_symlinks=False))
    except FileNotFoundError:
        stamp = None
    except OSError:
        return False
    return stamp == expected


def curator_dependency_proof_current(pins, current):
    return (pins.curator_complete and current == pins.curator_switch and current.state != "unknown"
            and all(_curator_source_current(path, stamp) for path, stamp in pins.curator_sources.items()))


def _retired_conversation_matches(owner, row, container, meta):
    from .retired_thread_journal import _validate_row

    try:
        _validate_row(row)
    except (ValueError, TypeError):
        return False
    source = owner / row["conversation_root"] / "threads" / (row["thread_id"] + ".json")
    return (owner / row["trash_container"] == container
            and meta.get("schema_version") == "my-agent.memory-retention-tombstone.v2"
            and meta.get("category") == "conversation" and meta.get("status") == "trashed"
            and meta.get("source_path") == str(source) and meta.get("authority_path") == str(source)
            and meta.get("payload_path") == str(container / "payload")
            and meta.get("action_id") == row["action_id"]
            and _timestamp(meta.get("moved_at")) == row["retired_at"]
            and (not _trash_transaction_pending(container) or _curator_restore_started(container, row, meta)))


def _curator_restore_started(container, row, meta):
    if "restore" in meta:
        return True
    if not _trash_transaction_pending(container):
        return False
    action_id = retention_action_id(category="trash", operation="conversation_restore",
                                    path=container, record_id=row["thread_id"])
    expected = (action_id + "\n").encode("ascii")
    try:
        return read_bytes_beneath(container, (_TRASH_COMMIT_PENDING,), max_bytes=len(expected)) == expected
    except (OSError, ValueError):
        return False


def _trash_curator_dependency(pins, container, meta, config=None, budget=None):
    if meta.get("category") != "conversation":
        return "settled"
    if pins.curator_switch is None:
        return "unknown"
    path = Path(meta["source_path"])
    if path.parent.name != "threads" or path.suffix != ".json":
        return "unknown"
    if path.stem in pins.curator_threads:
        return "needed"
    if not pins.curator_complete or pins.curator_switch.state == "unknown":
        return "unknown"
    if pins.curator_switch.state == "disabled":
        return "settled"
    from ..conversation.store import ConversationStore

    payload = container / "payload"
    report = read_json_object_report(payload / "threads" / path.name, context="memory_retention.trash_thread")
    try:
        if report.load_error is not None:
            return "unknown"
        thread = ConversationThread.from_dict(report.payload)
        if thread.thread_id != path.stem:
            return "unknown"
        if _curator_thread_excluded(thread, frozenset()):
            return "settled"
        tail = _learnable_tail(ConversationStore(payload, initialize=False), thread.thread_id,
                               pins.curator_cursors.get(thread.thread_id, ""),
                               budget or RetentionScanBudget.default(config))
    except (OSError, TypeError, ValueError):
        return "unknown"
    return {"curated": "settled", "uncurated": "needed"}.get(tail, "unknown")


def _curator_restore_actions(pins, errors):
    for thread_id in sorted(pins.curator_unresolved):
        errors.append(MemoryRetentionError("MEMORY_RETENTION_CURATOR_SOURCE_PURGED", thread_id,
                                           "Curator source is unresolved because its committed trash payload was purged"))
    for container, row in pins.curator_retirements.items():
        tombstone = container / "tombstone.json"
        yield _action(category="trash", operation="conversation_restore", path=container,
                      destination=pins.home / row["conversation_root"],
                      reason="unfinished_curator_conversation", proof=_ActionProof(
                          authority_path=tombstone, authority_fingerprint=file_fingerprint(tombstone),
                          source_fingerprint=tree_fingerprint(container), record_id=row["thread_id"],
                          curator_switch=pins.curator_switch))


def trash_payload_pinned(pins: _RetentionPins, container: Path, errors: list[MemoryRetentionError]) -> bool:
    try:
        row = _pin_object(container / "tombstone.json")
        original = row.get("source_path")
        if row.get("status") != "trashed" or not isinstance(original, str) or not original:
            return True
        payload = container / "payload"
        protected = pins.ids | pins.held_task_ids if pins.held_task_ids else pins.ids
        if row.get("category") == "completed_task":
            proof = row.get("workspace_identity")
            proved = isinstance(proof, dict) and proof.get("schema") == "completed-task-children.v1"
            if proved:
                identities = proof.get("ids")
                if ("agents_generation" not in proof or not isinstance(identities, list) or not identities
                        or any(not isinstance(identity, str) or not identity for identity in identities)
                        or not protected.isdisjoint(identities)):
                    return True
                if payload.exists():
                    generation = task_children_generation(payload)
                    if proof.get("agents_generation") != (list(generation) if generation is not None else None):
                        return True
            if payload.exists() or not proved:
                raw = read_bytes_beneath(container, ("payload", "work", "state.json"),
                                         max_bytes=STORAGE_LANE_SLICE_BYTES)
                task = json.loads(raw) if raw is not None else None
                if not isinstance(task, dict):
                    raise ValueError("completed task trash authority is unreadable")
                if task.get("task_id") in protected or completed_task_tree_protected(task, protected):
                    return True
                if not proved and task_children_generation(payload) is not None:
                    # 旧证明只在空投影时写入，不能覆盖非空但不完整的历史投影。
                    children = proof.get("legacy_children") if isinstance(proof, dict) else None
                    if (task.get("child_run_ids") not in (None, []) or not isinstance(children, list)
                            or any(not isinstance(child, str) or not child for child in children)
                            or not protected.isdisjoint(children)):
                        return True
        if row.get("category") in {"tool_output", "subagent_scratch"}:
            source = Path(original)
            paths = subagent_scratch_paths(pins.home, source)
            if (paths is not None and not _retired_scratch_identity_allows(pins, paths, row)
                    and subagent_scratch_currently_protected(pins.home, paths, protected)):
                return True
            if paths is None and row.get("category") == "subagent_scratch":
                raise ValueError("subagent scratch trash source is invalid")
        # S2-3g：会话回收把线程及其相关文件按会话根相对路径移进 payload/ 目录，原线程正文在 payload/threads/<名>
        #   （与 _trash_curator_dependency 同一读法）；其余类别的 payload 就是原文件本身。此前把目录当正文读必然失败，
        #   只要引用视图里有任一 ID，会话回收容器就被判为受保护（每拍记一条不可读错误），永远不会清除。
        content = payload / "threads" / Path(original).name if row.get("category") == "conversation" else payload
        return (_trash_curator_dependency(pins, container, row) != "settled"
                or pins.protects(payload, errors) or pins.protects(Path(original), errors, content_path=content))
    except (OSError, ValueError, TypeError, IndexError):
        errors.append(_state_error("MEMORY_RETENTION_PIN_SOURCE_UNREADABLE", container))
        return True


# 引用证明统一由有界投影构建；未知或代次变化只能续扫，不能退回同步全量重建。
def current_retention_pins(home: object, roots: tuple[Path, ...], errors: list[MemoryRetentionError],
                           *, now: datetime, scan_budget: RetentionScanBudget | None = None,
                           config: object = None, batch: object = None) -> tuple[_RetentionPins, bool]:
    """推进一片规范引用投影；未完成只返回保护视图，不允许按目标退回全量扫描。"""
    owner = Path(home.owner_home_dir)
    budget = scan_budget if scan_budget is not None else RetentionScanBudget.default(config)
    policy, error = _load_policy(Path(home.owner_retention_json))
    if error is not None or policy is None or policy.legal_hold:
        if error is not None:
            errors.append(error)
        reason = "legal_hold" if policy is not None and policy.legal_hold else ""
        return _RetentionPins(owner, complete=False, deferred_reason=reason), False
    # 工作区目录发现由投影迭代器推进，不能在每动作固定前奏同步枚举所有workspace。
    roots = tuple(dict.fromkeys((*(Path(root).absolute() for root in roots), owner / "conversations")))
    retired = []
    with _PIN_BUILDS_LOCK:
        snapshot = _CURRENT_PIN_BUILDS.get(owner)
        # 已关闭的投影（异常退休路径漏摘）同失配处理：丢掉重建，不在关闭的投影上永久返回不完整。
        if snapshot is not None and (snapshot.closed or not snapshot._roots_route(roots)
                or snapshot.context.policy != policy
                or snapshot.contents["chunk_bytes"] != getattr(config, "memory_reference_pin_chunk_bytes",
                                                               reference_pins._PIN_SOURCE_CHUNK_BYTES)):
            _retire_pin_build(_CURRENT_PIN_BUILDS.pop(owner), retired)
            snapshot = None
        while len(_CURRENT_PIN_BUILDS) >= _pin_capacity() and snapshot is None:
            _, old = _CURRENT_PIN_BUILDS.popitem(last=False)
            _retire_pin_build(old, retired)
        if snapshot is None:
            context = _RetentionScanContext(home, SimpleNamespace(path=Path(home.owner_memory_candidates_jsonl)), policy, roots, now,
                                            scan_budget=budget, config=config)
            snapshot = _PinProjection(context)
            _CURRENT_PIN_BUILDS[owner] = snapshot
        _CURRENT_PIN_BUILDS.move_to_end(owner)
    for old in retired:
        old.close()
    # 同owner并发只做非阻塞借用；维护线程不能排队持锁等待别的扫描切片。
    if not snapshot.lock.acquire(blocking=False):
        return _RetentionPins(owner, complete=False, deferred_reason="pin_lock_busy"), False
    try:
        if snapshot.closed:
            return _RetentionPins(owner, complete=False), False
        from ..user_space import kept_files

        with kept_files.readonly_probe_scope(owner):
            snapshot.budget = budget
            if batch is not None and snapshot.verified_batch is not batch:
                from ..settings.live_switches import refresh_live_config

                # 计划移交的投影可跨批复用，但搬移前必须观察配置来源的变更。
                refresh_live_config(config)
            # A caller token is not source evidence. A different caller can use the same
            # complete publication only after the same fresh commit proof; unresolved/hot
            # units and outstanding retirements still need the full settlement machinery.
            mixed_roots = snapshot.requested_roots != roots
            # No execution batch has checked a planner publication yet. Do not attempt its
            # synchronous whole-owner shortcut when even the known source count is larger
            # than the remaining entry budget; advance the resumable verifier instead.
            inherited_fits = (snapshot.verified_batch is not None
                              or len(snapshot.sources) <= budget.max_entries - budget.entries)
            batched = batch is not None and snapshot.value is not None and inherited_fits and (
                snapshot._roots_published(roots, config) if mixed_roots else
                snapshot.verified_batch is batch or snapshot._can_commit_new_batch(config))
            if batched:
                if budget.exhausted():
                    return _RetentionPins(owner, complete=False), False
                budget.charge(entries=1)
                if snapshot._batch_sweep():
                    snapshot.verified_batch = batch
                    return snapshot.value
            if snapshot.value is not None:
                # 已解析引用只复核来源，不逐候选重建；复核也受同一预算并跨调用续进。
                snapshot._reopen_verification(policy)
                # A failed follow-up sweep stops an established execution batch. A new
                # caller only tried a shortcut: verify its sources in the remaining
                # budget rather than report an unstarted action before doing that work.
                if batched and snapshot.verified_batch is batch:
                    return _RetentionPins(owner, complete=False), False
            result = snapshot.current(errors)
            if result is None or (mixed_roots and not snapshot._roots_published(roots, config)):
                return _RetentionPins(owner, complete=False), False
            snapshot.verified_batch = batch if result[1] else None
            return result
    except (CandidateStoreCorruptError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        with _PIN_BUILDS_LOCK:
            _unregister_pin_build(owner, snapshot)
        if not isinstance(exc, _PinReadChanged):
            errors.append(_pin_source_error(exc))
        return _RetentionPins(owner, complete=False), False
    except Exception:
        # 其余异常（如超深嵌套 JSON 的 RecursionError）同样退休本次构建，不把已死的生成器留给下一次调用。
        with _PIN_BUILDS_LOCK:
            _unregister_pin_build(owner, snapshot)
        raise
    finally:
        snapshot.lock.release()
        retired = []
        with _PIN_BUILDS_LOCK:
            if _CURRENT_PIN_BUILDS.get(owner) is not snapshot:
                _retire_pin_build(snapshot, retired)
        for old in retired:
            old.close()


def owner_protected_ref_ids(
    owner_root: Path, current: float, *, scan_budget: RetentionScanBudget | None = None,
) -> set[str]:
    """通过规范留存投影读取保护 ID，扫描未完成或来源未知时延期清理。"""
    try:
        home = owner_retention_view(Path(owner_root).resolve())
        errors: list[MemoryRetentionError] = []
        pins, complete = current_retention_pins(
            home, (), errors, now=datetime.fromtimestamp(current, timezone.utc), scan_budget=scan_budget,
        )
        if complete:
            return _derived_owner_pin_ids(home, pins)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        detail = redact_sensitive_text(str(exc))[:200]
        raise OSError(f"MEMORY_RETENTION_PIN_SOURCE_UNREADABLE ({type(exc).__name__}: {detail}): "
                      "本次未清理，请核对引用来源后继续维护。") from exc
    if errors:
        error = errors[0]
        source = redact_sensitive_text(error.message)[:300]
        reason = f"{error.error_code}: {source}"
    else:
        reason = pins.deferred_reason or "MEMORY_RETENTION_PIN_SCAN_PENDING"
    raise OSError(f"MEMORY_RETENTION_PIN_SOURCE_UNREADABLE ({reason}): "
                  "本次未清理，请续扫引用或修复不可读来源。")


# LLM: 只补当前owner内已被原pin扫描保护的恢复根身份，不读pin声明的任意外部文件，不从目录名猜ID。
# 函数用途: 合并显式来源引用及活跃/受引用恢复任务的结构化ID。
def _derived_owner_pin_ids(home, pins):
    ids = set(pins.ids)
    for root in pins.paths:
        if not root.is_relative_to(home.owner_home_dir):
            continue
        state = root / "work" / "state.json"
        try:
            payload = _pin_object(state)
        except (FileNotFoundError, NotADirectoryError):
            # 本版整目录打包的运行原目录已退役：同一份状态从月段读（run_dir_pack），运行身份照样受保护。
            payload = _packed_pin_state(state)
            if payload is None:
                # 规范任务根可以是从未建过work/的无状态任务目录（tasks/<日>/<名>），它没有运行身份可补；
                # 只有work/已存在而state缺失（写入中或被破坏）才按引用不完整拒绝清理。
                if canonical_task_root(home.owner_home_dir, root) is not None and (root / "work").exists():
                    raise
                continue
        ids.update(derived_run_keys(payload))
    return ids


# 函数用途: 已整目录打包的运行状态（原件缺失才读）；没有包返回 None，包坏抛 OSError（调用方按来源不可读延期）。
def _packed_pin_state(state: Path) -> dict[str, Any] | None:
    from ..user_space import read_packed_run_file

    raw = read_packed_run_file(state)
    if raw is None:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("pin source requires exactly one object")
    return payload


# LLM: 时间只用于保留期 cutoff，不参与长期事实冲突或真伪判定。
# 函数用途: 将 epoch 或 ISO 时间转换为 UTC epoch。
def _timestamp(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if float(value) > 0 else None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (OverflowError, ValueError):
        return None


# LLM: 路径包含检查使用 resolve，不接受简单字符串前缀。
# 函数用途: 判断目标是否位于一个权威根目录内。
def _safe_child(path: Path, root: Path) -> bool:
    try:
        relative = path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return False
    return bool(relative.parts)


# LLM: 已整体选中的 task 不再生成内部文件动作，避免双删和状态歧义。
# 函数用途: 判断一个文件是否落在任一排除目录内。
def _inside_any(path: Path, roots: frozenset[Path]) -> bool:
    resolved = path.resolve(strict=False)
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


# LLM: mtime 读取失败返回正无穷，保证扫描不会把不可 stat 文件误判为很旧。
# 函数用途: 读取文件修改时间用于按龄类别。
def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return float("inf")


# 引用读取失败只说明引用视图不完整，不能抹去已执行的其它独立清理，也不能将未知引用当空。
def _pin_source_error(exc: Exception) -> MemoryRetentionError:
    """保留精确来源和脱敏异常原因，明确本次拒绝范围及完整性恢复动作。"""
    chain = []
    path = ""
    current = exc
    for _ in range(4):
        if current is None:
            break
        path = path or str(getattr(current, "filename", "") or "")
        chain.append(f"{type(current).__name__}: {redact_sensitive_text(str(current))[:200]}")
        current = current.__cause__
    return MemoryRetentionError(
        ("MEMORY_RETENTION_CANDIDATES_UNREADABLE" if isinstance(exc, _CandidatePinSourceUnreadable)
         else "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE"), path,
        "; ".join(chain) + "；引用视图不完整，依赖该视图的删除未获准，其它动作结果见 actions。"
        "下一步：核实 path 对应来源及其权威根引用，恢复来源完整性后重跑 retention；"
        "不得删除未知引用或将损坏来源当空。",
    )


# LLM: 状态错误保持稳定 code/path，不泄露状态文件正文。
# 函数用途: 构造一条状态损坏诊断。
def _state_error(code: str, path: Path) -> MemoryRetentionError:
    return MemoryRetentionError(code, str(path), "structured retention state is invalid")


__all__ = [
    "build_retention_plan",
    "file_fingerprint",
    "paths_fingerprint",
    "release_owner_pin_builds",
    "tree_fingerprint",
]
