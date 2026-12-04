# LLM: 本模块只投影可信 owner 根内已提交事实；coverage 不是授权、终态、配额或 claim 证明。
# 模块用途: 为遥测、审计、调度历史和使用统计提供可删重建的有界 SQLite 读投影。
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import marshal
import math
import os
import secrets
import sqlite3
import stat
import struct
import threading
import time
import weakref
from collections import OrderedDict
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager
from operator import methodcaller
from pathlib import Path

from ..common.nofollow_fs import (
    NoFollowPathError,
    open_directory_beneath,
    open_readonly_file_beneath,
)

_SCHEMA = "owner_read_index.v1"
_DB_NAME = "owner_read_index.sqlite3"
_DB_PARTS = ("cache", _DB_NAME)
# 来源投影按 sid 分片的目录与版本化文件名；旧版只认 _DB_NAME 单文件，分片对旧版不可见。
#   v2 的遥测聚合为按日对数分桶；同 sid 的 v1 分片（逐值频次表）不再读取，新建 v2 分片或 forget 时整文件删除。
_SHARD_PARTS = ("cache", "owner_read_index")
_SHARD_SCHEMA = "owner_read_index.shard.v2"
_SHARD_SUFFIX = ".v2.sqlite3"
_SHARD_STALE_SUFFIX = ".v1.sqlite3"
# owner 只读投影数据库允许占用的最大字节数。
_OWNER_INDEX_MAX_DB_BYTES = 128 * 1024 * 1024
# 单次投影源扫描允许读取的最大字节数。
_OWNER_INDEX_MAX_READ_BYTES = 32 * 1024 * 1024
# 单条投影源记录允许解析的最大字节数。
_OWNER_INDEX_MAX_ROW_BYTES = 1024 * 1024
# 单份投影文档允许解析的最大字节数。
_OWNER_INDEX_MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
# 一次投影查询结果允许累计的最大字节数。
_OWNER_INDEX_MAX_RESULT_BYTES = 16 * 1024 * 1024
# 投影源文件每次分块读取的最大字节数。
_OWNER_INDEX_CHUNK_BYTES = 64 * 1024
# 投影批量查询一次最多接收的记录身份数量。
_MAX_BATCH_IDS = 4096
# 投影查询单页允许返回的最大记录行数。
_OWNER_INDEX_MAX_PAGE_ROWS = 1000
# 进程内投影源备忘缓存最多保留的条目数。
_MAX_MEMO_ENTRIES = 128
# 进程内投影源备忘缓存允许保留的总字节数。
_MAX_MEMO_BYTES = 32 * 1024 * 1024
# 单次投影推进最多跟踪的源身份数量。
_MAX_TRACKED_SOURCES = 128
USAGE_EVENTS = ("manual_search", "manual_get", "host_injected", "adopted", "visible", "selected", "executed")
_EVENTS = USAGE_EVENTS
# SQLite 有符号六十四位整数的最大值，属于类型边界而非可调配额。
_INT64_MAX = 2**63 - 1
# 遥测可合并聚合按 UTC 自然日分桶的秒数，属于派生聚合格式常量而非可调参数。
_UTC_DAY_SECONDS = 86400
# 投影追加见证按此字节数划分前缀摘要锚点。
_ANCHOR_BYTES = 1024
# 追加见证的头尾历史核验窗口各为8 KiB，与领域writer的16 KiB总历史读预算对应。
_APPEND_WITNESS_WINDOW_BYTES = 8 * 1024
# 旧前缀不超过2 MiB时writer整读并核验全部锚点，任意偏移的等长改写都撤销见证；更大账本才退回头中尾窗口。
_APPEND_WITNESS_FULL_PREFIX_BYTES = 256 * _APPEND_WITNESS_WINDOW_BYTES
_PROCESS_MEMOS = OrderedDict()
_PROCESS_MEMO_LOCK = threading.RLock()
# 按 owner home 弱引用分片的可重入推进锁，避免跨用户队头阻塞并在无持有/等待者时由 GC 自动回收。
_PROCESS_ADVANCE_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = weakref.WeakValueDictionary()
_PROCESS_ADVANCE_LOCKS_GUARD = threading.Lock()
_PROCESS_APPENDS = OrderedDict()


_PENDING_DIRTY = OrderedDict()
_pending_dirty_sequence = 0


def note_pending_projection_dirty(home, domain, reference=""):
    """canonical 写者只登记常驻内存提示；久未消费的提示由分片核对补偿。"""
    global _pending_dirty_sequence
    key = (str(Path(home).absolute()), domain)
    with _PROCESS_MEMO_LOCK:
        refs = _PENDING_DIRTY.setdefault(key, {})
        _PENDING_DIRTY.move_to_end(key)
        if len(refs) >= _MAX_BATCH_IDS:
            refs.clear()
            reference = ""
        _pending_dirty_sequence += 1
        refs[reference] = (os.getpid(), _pending_dirty_sequence)
        while len(_PENDING_DIRTY) > _MAX_MEMO_ENTRIES:
            _PENDING_DIRTY.popitem(last=False)


def pending_projection_changes(home, domain):
    with _PROCESS_MEMO_LOCK:
        return dict(_PENDING_DIRTY.get((str(Path(home).absolute()), domain), ()))


def acknowledge_pending_projection_changes(home, domain, observed):
    key = (str(Path(home).absolute()), domain)
    with _PROCESS_MEMO_LOCK:
        refs = _PENDING_DIRTY.get(key)
        if refs is None:
            return
        for reference, token in observed.items():
            if refs.get(reference) is token:
                del refs[reference]
        if not refs:
            del _PENDING_DIRTY[key]


# 函数用途: 获取或创建指定 owner home 的可重入推进锁；调用方必须在临界区持有返回的强引用。
def _home_advance_lock(home: object) -> threading.RLock:
    key = str(home)
    with _PROCESS_ADVANCE_LOCKS_GUARD:
        lock = _PROCESS_ADVANCE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_ADVANCE_LOCKS[key] = lock
        return lock


# writer持领域锁提供稳定历史窗口；任何无效见证均撤销旧链，未知前缀仍走预算内完整复核。
def note_owner_append(home, parts, before, after, *, raw_after=None):
    if before is None or after is None:
        return
    key = (str(Path(home).absolute()), tuple(parts))
    verified = False
    try:
        verified = bool(
            OwnerReadIndex(home)._record_append_witness(
                tuple(parts), before, after, raw_after=raw_after,
            )
        )
    except (_Issue, OSError, sqlite3.Error, ValueError, TypeError):
        verified = False
    with _PROCESS_MEMO_LOCK:
        if not verified:
            _PROCESS_APPENDS.pop(key, None)
            return
        chain = _PROCESS_APPENDS.pop(key, ())
        if not chain or chain[-1][1] != before:
            chain = ()
        _PROCESS_APPENDS[key] = (*chain[-127:], (before, after))
        while len(_PROCESS_APPENDS) > _MAX_MEMO_ENTRIES:
            _PROCESS_APPENDS.popitem(last=False)

_SHA256_INIT = (
    0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
    0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19,
)
_SHA256_K = (
    0x428A2F98, 0x71374491, 0xB5C0FBCF, 0xE9B5DBA5, 0x3956C25B, 0x59F111F1, 0x923F82A4, 0xAB1C5ED5,
    0xD807AA98, 0x12835B01, 0x243185BE, 0x550C7DC3, 0x72BE5D74, 0x80DEB1FE, 0x9BDC06A7, 0xC19BF174,
    0xE49B69C1, 0xEFBE4786, 0x0FC19DC6, 0x240CA1CC, 0x2DE92C6F, 0x4A7484AA, 0x5CB0A9DC, 0x76F988DA,
    0x983E5152, 0xA831C66D, 0xB00327C8, 0xBF597FC7, 0xC6E00BF3, 0xD5A79147, 0x06CA6351, 0x14292967,
    0x27B70A85, 0x2E1B2138, 0x4D2C6DFC, 0x53380D13, 0x650A7354, 0x766A0ABB, 0x81C2C92E, 0x92722C85,
    0xA2BFE8A1, 0xA81A664B, 0xC24B8B70, 0xC76C51A3, 0xD192E819, 0xD6990624, 0xF40E3585, 0x106AA070,
    0x19A4C116, 0x1E376C08, 0x2748774C, 0x34B0BCB5, 0x391C0CB3, 0x4ED8AA4A, 0x5B9CCA4F, 0x682E6FF3,
    0x748F82EE, 0x78A5636F, 0x84C87814, 0x8CC70208, 0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2,
)


# LLM: 按FIPS 180-4处理64字节分组，供跨进程可续前缀分块摘要计算使用。
# 函数用途: 更新SHA-256的8个32位状态字。
def _sha256_compress(state, block):
    mv = memoryview(block)
    h0, h1, h2, h3, h4, h5, h6, h7 = state
    for offset in range(0, len(mv), 64):
        w = list(struct.unpack(">16I", mv[offset:offset + 64])) + [0] * 48
        for idx in range(16, 64):
            s0 = ((w[idx - 15] >> 7) | (w[idx - 15] << 25)) ^ ((w[idx - 15] >> 18) | (w[idx - 15] << 14)) ^ (w[idx - 15] >> 3)
            s1 = ((w[idx - 2] >> 17) | (w[idx - 2] << 15)) ^ ((w[idx - 2] >> 19) | (w[idx - 2] << 13)) ^ (w[idx - 2] >> 10)
            w[idx] = (w[idx - 16] + s0 + w[idx - 7] + s1) & 0xFFFFFFFF
        a, b, c, d, e, f, g, h = h0, h1, h2, h3, h4, h5, h6, h7
        for idx in range(64):
            s1 = ((e >> 6) | (e << 26)) ^ ((e >> 11) | (e << 21)) ^ ((e >> 25) | (e << 7))
            ch = (e & f) ^ ((~e) & g)
            t1 = (h + s1 + ch + _SHA256_K[idx] + w[idx]) & 0xFFFFFFFF
            s0 = ((a >> 2) | (a << 30)) ^ ((a >> 13) | (a << 19)) ^ ((a >> 22) | (a << 10))
            maj = (a & b) ^ (a & c) ^ (b & c)
            t2 = (s0 + maj) & 0xFFFFFFFF
            h, g, f, e, d, c, b, a = g, f, e, (d + t1) & 0xFFFFFFFF, c, b, a, (t1 + t2) & 0xFFFFFFFF
        h0 = (h0 + a) & 0xFFFFFFFF
        h1 = (h1 + b) & 0xFFFFFFFF
        h2 = (h2 + c) & 0xFFFFFFFF
        h3 = (h3 + d) & 0xFFFFFFFF
        h4 = (h4 + e) & 0xFFFFFFFF
        h5 = (h5 + f) & 0xFFFFFFFF
        h6 = (h6 + g) & 0xFFFFFFFF
        h7 = (h7 + h) & 0xFFFFFFFF
    return [h0, h1, h2, h3, h4, h5, h6, h7]


# LLM: 仅保存8个uint32状态字、已处理字节数与不足64字节尾块，支持大span在冷进程小预算下持久续算。
# 类用途: 提供与hashlib.sha256逐位一致且可安全JSON序列化的增量摘要器。
class _ResumableSha256:
    def __init__(self, state=None, count=0, tail=b""):
        self._state = list(state) if state is not None else list(_SHA256_INIT)
        self._count = int(count)
        self._tail = bytes(tail)

    def copy(self):
        return _ResumableSha256(self._state, self._count, self._tail)

    def update(self, data):
        buf = self._tail + bytes(data)
        self._count += len(data)
        cut = (len(buf) // 64) * 64
        if cut:
            self._state = _sha256_compress(self._state, buf[:cut])
        self._tail = buf[cut:]

    def hexdigest(self):
        pad = self._tail + b"\x80"
        pad += b"\x00" * ((56 - len(pad)) % 64) + struct.pack(">Q", self._count * 8)
        return "".join(f"{word:08x}" for word in _sha256_compress(list(self._state), pad))

    def to_state(self):
        return [list(self._state), self._count, self._tail.hex()]

    @classmethod
    def from_state(cls, raw, expected_count):
        if (not isinstance(raw, list) or len(raw) != 3
                or not isinstance(raw[0], list) or len(raw[0]) != 8
                or any(type(w) is not int or not 0 <= w <= 0xFFFFFFFF for w in raw[0])
                or type(raw[1]) is not int or raw[1] != expected_count
                or not isinstance(raw[2], str) or len(raw[2]) >= 128):
            raise ValueError("invalid resumable sha256 state")
        tail = bytes.fromhex(raw[2])
        if len(tail) != expected_count % 64:
            raise ValueError("invalid resumable sha256 tail length")
        return cls(raw[0], raw[1], tail)

_FIELDS = {
    "task_rounds": {"sequence": "INTEGER"},
    "telemetry": {
        "call_id": "TEXT", "tool_name": "TEXT", "owner_id": "TEXT",
        "task_id": "TEXT", "run_id": "TEXT", "parent_run_id": "TEXT",
        "root_run_id": "TEXT", "workflow_run_id": "TEXT", "step_id": "TEXT",
        "status": "TEXT", "error_code": "TEXT", "artifact_ref": "TEXT",
        "started_at": "REAL", "ended_at": "REAL", "duration_ms": "REAL",
        "output_bytes": "INTEGER",
    },
    "audit": {
        "entry_id": "TEXT", "timestamp": "REAL", "action": "TEXT",
        "user_id": "TEXT", "channel": "TEXT", "target_type": "TEXT",
        "target_id": "TEXT", "status": "TEXT", "ip_address": "TEXT",
        "user_agent": "TEXT",
    },
    "scheduler": {
        "run_id": "TEXT", "owner_id": "TEXT", "task_id": "TEXT",
        "status": "TEXT", "created_at": "TEXT", "ended_at": "TEXT",
    },
    "usage": {
        "record_type": "TEXT", "skill_id": "TEXT", "event": "TEXT",
        "kind": "TEXT", "source": "TEXT", "date": "TEXT", "at": "TEXT",
        "sequence": "INTEGER", "chars": "INTEGER",
        "body_chars": "INTEGER", "strike_epoch": "INTEGER",
        "content_sha256": "TEXT", "task_key": "TEXT",
        "incarnation_id": "TEXT", "activation_id": "TEXT",
    },
}
_TABLES = {domain: "ori_" + domain for domain in _FIELDS}
_TELEMETRY_FIELD_INDEX = {name: position for position, name in enumerate(_FIELDS["telemetry"])}
_ID_FIELDS = {
    "task_rounds": "sequence",
    "telemetry": "call_id", "audit": "entry_id",
    "scheduler": "run_id", "usage": "skill_id",
}
_TIME_FIELDS = {
    "task_rounds": "sequence",
    "telemetry": "started_at", "audit": "timestamp",
    "scheduler": "ended_at", "usage": "at",
}
# 遥测分片内的可合并聚合（旧版不读分片）：每个 owner/工具/UTC 日一行，精确调用数、成功数、最近调用、最大耗时、
#   耗时和（Shewchuk 无损部分和）、错误码计数，以及对数分桶计数（桶数受桶号范围限制，与样本数无关）。
_TELEMETRY_AGGREGATE_DDL = (
    "CREATE TABLE IF NOT EXISTS ori_telemetry_agg_days (owner_id TEXT NOT NULL, tool_name TEXT NOT NULL, "
    "day INTEGER NOT NULL, calls INTEGER NOT NULL, ok INTEGER NOT NULL, last_called REAL NOT NULL, "
    "max_duration REAL NOT NULL, total TEXT NOT NULL, codes TEXT NOT NULL, buckets TEXT NOT NULL, "
    "PRIMARY KEY (owner_id, tool_name, day)) WITHOUT ROWID",
)
_TELEMETRY_AGGREGATE_TABLES = ("ori_telemetry_agg_days",)
# 遥测耗时直方图的相对误差百分比：DDSketch 式 γ=(1+α)/(1−α) 对数分桶，持久化桶号依赖它，属于格式常量而非可调参数。
_DURATION_BUCKET_RELATIVE_ERROR_PERCENT = 1
# 遥测耗时直方图覆盖的最小正耗时（毫秒，写者三位小数精度）；更小的正值并入最低桶。
_DURATION_BUCKET_MIN_MS = 0.001
# 遥测耗时直方图覆盖的最大耗时（毫秒，约 11.6 天）；更大的值并入最高桶，报告值另受精确最大值约束。
_DURATION_BUCKET_MAX_MS = 1_000_000_000
# 由上面三个格式常量派生：γ、ln γ 与正值桶号范围 [LOW, HIGH]（-345..1037，共 1,383 个桶）。
_DURATION_GAMMA = (100 + _DURATION_BUCKET_RELATIVE_ERROR_PERCENT) / (100 - _DURATION_BUCKET_RELATIVE_ERROR_PERCENT)
_DURATION_LOG_GAMMA = math.log(_DURATION_GAMMA)
_DURATION_BUCKET_LOW = math.ceil(math.log(_DURATION_BUCKET_MIN_MS) / _DURATION_LOG_GAMMA)
_DURATION_BUCKET_HIGH = math.ceil(math.log(_DURATION_BUCKET_MAX_MS) / _DURATION_LOG_GAMMA)
# 零耗时专用桶（代表值 0.0），位于正值桶号范围之下；每个 owner/工具/日至多 HIGH-LOW+2 个桶。
_DURATION_ZERO_BUCKET = _DURATION_BUCKET_LOW - 1
_JSON_ROOTS = {
    "task_rounds": frozenset({"schema", "generation", "row"}),
    "telemetry": frozenset({"schema", "args_summary", "metadata"}),
    "audit": frozenset({"details", "metadata"}),
    "scheduler": frozenset({"schema", "metadata", "event", "result"}),
    "usage": frozenset({
        "totals", "by_skill", "daily_history", "last_sequence", "metadata",
    }),
}


# LLM: 失败类别使用固定原因码，不回显原始记录、数据库 SQL 或任意异常文本。
# 类用途: 携带投影不可用或预算未完成状态。
class _Issue(Exception):
    # LLM: partial 只能表示明确的未完成证明，不能作为成功空值。
    # 函数用途: 保存错误原因与 coverage 状态。
    def __init__(self, reason, status="unavailable"):
        super().__init__(reason)
        self.reason = reason
        self.status = status


class _ReseedCache(Exception):
    def __init__(self, parents):
        self.parents = tuple(parent[:2] for parent in parents)


# LLM: 所有事实正文读取都经过本预算；无可信追加见证时复核全部已投影分块。
# 类用途: 约束一次推进或查询的实际读取量、解码数和墙钟时间。
class _Budget:
    # LLM: 上限是模块维护边界，调用方只能收紧，不能无限放大。
    # 函数用途: 初始化一次操作的资源预算。
    def __init__(self, max_rows=25000, max_bytes=_OWNER_INDEX_MAX_READ_BYTES, max_ms=1500):
        for value in (max_rows, max_bytes, max_ms):
            if type(value) is not int or value <= 0:
                raise ValueError("budgets must be positive integers")
        self.max_rows = min(max_rows, 25000)
        self.remaining = min(max_bytes, _OWNER_INDEX_MAX_READ_BYTES)
        self.deadline = time.monotonic() + min(max_ms, 5000) / 1000
        self.decoded = 0
        self.read_bytes = 0

    # LLM: 已读缓冲可继续解析，但不能越过解码条数或时间预算。
    # 函数用途: 判断是否还能处理下一条记录。
    def active(self):
        return (
            self.decoded < self.max_rows
            and time.monotonic() < self.deadline
        )

    # LLM: pread 不共享文件游标，短读后仍须由来源稳定性检查裁决。
    # 函数用途: 从真实字节位置读取受预算约束的一块正文。
    def read(self, descriptor, offset, maximum):
        if self.remaining <= 0 or time.monotonic() >= self.deadline:
            return b""
        size = min(maximum, self.remaining, _OWNER_INDEX_CHUNK_BYTES)
        if size <= 0:
            return b""
        data = os.pread(descriptor, size, offset)
        if not data:
            raise _Issue("source_short_read")
        self.remaining -= len(data)
        self.read_bytes += len(data)
        return data


# LLM: JSON 编码固定且禁止非有限数，用于检查点、签名及独立返回正文。
# 函数用途: 生成规范紧凑 JSON。
def _json(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    )


# LLM: 五元 stamp 同时包含身份、长度及两种高精度时间。
# 函数用途: 提取来源文件的稳定性观察值。
def _stamp(info):
    return (
        int(info.st_dev), int(info.st_ino), int(info.st_size),
        int(info.st_mtime_ns), int(info.st_ctime_ns),
    )


# LLM: 不规范化穿越、不接受路径字符串冒充路径组件集合。
# 函数用途: 校验只能在可信 home 下使用的相对路径段。
def _parts(value):
    if not isinstance(value, (tuple, list)) or not value:
        raise ValueError("relative_parts must be a nonempty tuple or list")
    result = tuple(value)
    for part in result:
        if (
            not isinstance(part, str) or not part or part in {".", ".."}
            or "/" in part or "\\" in part or "\0" in part
            or Path(part).is_absolute()
        ):
            raise ValueError("invalid relative path component")
    return result


# LLM: bool 不属于领域数值，NaN、Infinity 和负计数不能进入 typed 列。
# 函数用途: 校验有限非负数。
def _number(value):
    if (
        type(value) not in (int, float)
        or (type(value) is float and not math.isfinite(value)) or value < 0
    ):
        raise _Issue("invalid_schema")
    if type(value) is int and value > _INT64_MAX:
        raise _Issue("integer_out_of_range")
    return value


# LLM: DDSketch 式映射：x 落在 (γ^(i-1), γ^i] 的桶 i，代表值 2γ^i/(γ+1) 与桶内任一值的相对误差不超过 α；
#   零耗时进专用零桶，范围外的正值夹到最低/最高桶（报告值另取不超过精确最大值）。负值与非有限值已被 _number 拒收。
# 函数用途: 返回一个非负有限耗时的直方图桶号。
def _duration_bucket(value):
    if value == 0:
        return _DURATION_ZERO_BUCKET
    index = math.ceil(math.log(value) / _DURATION_LOG_GAMMA)
    return min(max(index, _DURATION_BUCKET_LOW), _DURATION_BUCKET_HIGH)


# 函数用途: 返回直方图桶的代表耗时（零桶为 0.0）。
def _bucket_value(bucket):
    if bucket == _DURATION_ZERO_BUCKET:
        return 0.0
    return 2 * _DURATION_GAMMA ** bucket / (_DURATION_GAMMA + 1)


# LLM: Shewchuk 无损求和：部分和互不重叠，其精确和等于全部输入之和；math.fsum(部分和) 即正确舍入的总和。
# 函数用途: 把一组有限浮点数并入已有部分和，返回新的部分和列表。
def _exact_partials(partials, values):
    partials = list(partials)
    for value in values:
        count = 0
        for other in partials:
            if abs(value) < abs(other):
                value, other = other, value
            high = value + other
            low = other - (high - value)
            if low:
                partials[count] = low
                count += 1
            value = high
        partials[count:] = [value]
    return partials


# LLM: JSON 的 NaN/Infinity 扩展不是可接受事实格式。
# 函数用途: 拒绝非标准 JSON 常量。
def _reject_constant(_value):
    raise ValueError("nonfinite JSON constant")


# LLM: 只允许本模块固定 SQL；即使缓存 schema 异常也不得借 ATTACH 或函数访问外部文件。
# 函数用途: 限制 SQLite 连接的外部能力。
def _authorize(action, arg1, arg2, _database, _trigger):
    denied = {
        sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
        sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE,
    }
    if action in denied:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        name = str(arg2 or arg1 or "").lower()
        if name in {"load_extension", "readfile", "writefile"}:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


_KEYED_TABLE_DDL = {
    "ori_wake_pending": (
        "CREATE TABLE IF NOT EXISTS ori_wake_pending ("
        "owner_id TEXT NOT NULL, thread_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "next_due_at REAL, source_ref TEXT NOT NULL, generation TEXT NOT NULL, "
        "PRIMARY KEY (owner_id, thread_id, kind, source_ref))"
    ),
    "ori_pending_approvals": (
        "CREATE TABLE IF NOT EXISTS ori_pending_approvals ("
        "owner_id TEXT NOT NULL, thread_id TEXT NOT NULL, root_id TEXT NOT NULL, "
        "approval_id TEXT NOT NULL, revision INTEGER NOT NULL, created_at REAL NOT NULL, "
        "generation TEXT NOT NULL, PRIMARY KEY (owner_id, approval_id))"
    ),
    "ori_upload_registry": (
        "CREATE TABLE IF NOT EXISTS ori_upload_registry ("
        "artifact_id TEXT PRIMARY KEY, byte_offset INTEGER NOT NULL, "
        "length INTEGER NOT NULL, row_sha TEXT NOT NULL, generation TEXT NOT NULL)"
    ),
}


def _ensure_keyed_table(connection, name):
    """仅写连接增补专用键表，缺表时刷新领域代，原 ORI 绑定不变。"""
    ddl = _KEYED_TABLE_DDL[name]
    connection.execute("SAVEPOINT keyed_projection")
    try:
        existing = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,),
        ).fetchone()
        changed = existing is None or existing[0] != ddl.replace(" IF NOT EXISTS", "", 1)
        if changed:
            if existing is not None:
                connection.execute(f"DROP TABLE {name}")
            connection.execute(ddl)
        key = "domain_generation:" + name
        generation = connection.execute("SELECT value FROM ori_meta WHERE key=?", (key,)).fetchone()
        if changed or generation is None or not generation[0]:
            connection.execute(
                "INSERT INTO ori_meta(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, secrets.token_hex(16)),
            )
        connection.execute("RELEASE keyed_projection")
    except BaseException:
        connection.execute("ROLLBACK TO keyed_projection")
        connection.execute("RELEASE keyed_projection")
        raise


# LLM: 只从已观察异常类型和 SQLite 错误码分类，不猜测权限或隔离原因。
# 函数用途: 将底层错误映射为固定 coverage 原因。
def _failure(error):
    if isinstance(error, _Issue):
        return error.status, error.reason
    if isinstance(error, NoFollowPathError):
        return "unavailable", "unsafe_path"
    if isinstance(error, PermissionError):
        return "unavailable", "permission_denied"
    if isinstance(error, FileNotFoundError):
        return "unavailable", "source_or_cache_missing"
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return "unavailable", "sqlite_busy"
        if code == sqlite3.SQLITE_INTERRUPT:
            return "partial", "sqlite_budget"
        return "unavailable", "sqlite_error"
    if isinstance(error, OSError):
        return "unavailable", "io_error"
    return "unavailable", "invalid_input"

# LLM: 旧list或int接口不能表达未知，异常保存独立coverage而非把故障变零。
# 类用途: 表示尚未取得完整来源覆盖证明。
class OwnerReadUnavailable(ValueError):
    # LLM: 只暴露固定原因，不把来源正文和底层异常文本带入日志。
    # 函数用途: 携带可供调用方展示的结构化未知状态。
    def __init__(self, coverage):
        self.coverage = copy.deepcopy(coverage)
        super().__init__('owner read incomplete: ' + str(coverage.get('reason', 'unknown')))


# LLM: partial或unavailable不能转换成旧接口的成功空值。
# 函数用途: 检查完整性后原样返回查询报告。
def require_complete(result):
    coverage = result.get('coverage') or {'status': 'unavailable', 'reason': 'missing_coverage'}
    if coverage.get('status') != 'complete':
        raise OwnerReadUnavailable(coverage)
    return result


# LLM: 构造只绑定宿主提供的 home；不从来源目录猜 owner，不连接数据库或创建目录。
# 类用途: 管理一个可信 owner 根下的分域派生读投影。
class OwnerReadIndex:
    # LLM: 实例状态只保存有界证明和未解码片段，不保存 lifetime ID 集合。
    # 函数用途: 纯绑定 owner 根、可选身份及实例级同步状态。
    def __init__(self, owner_home, *, owner_id=""):
        if not isinstance(owner_id, str):
            raise ValueError("owner_id must be a string")
        self._home = Path(os.path.abspath(os.path.expanduser(os.fspath(owner_home))))
        self._owner_id = owner_id
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._memo = OrderedDict()
        self._memo_bytes = 0
        self._seen = set()
        self._seen_saturated = False
        self._revoked = {}

    # LLM: source ID 绑定 home 内相对来源、领域和 owner 过滤配置。
    # 函数用途: 生成数据库内稳定的来源键。
    def _source_id(self, domain, parts):
        value = _json([domain, list(parts), self._owner_id]).encode("utf-8")
        return hashlib.sha256(value).hexdigest()

    # LLM: validator 版本变化应重建；普通函数的闭包计数器不属于格式版本。
    # 函数用途: 为校验器生成可持久化的格式标识。
    def _validator_tag(self, validator):
        if validator is None:
            return "builtin-v1"
        if not callable(validator):
            raise ValueError("validator must be callable")
        explicit = getattr(validator, "owner_read_index_schema", None)
        if isinstance(explicit, str) and explicit:
            return "explicit:" + explicit
        code = getattr(validator, "__code__", None)
        if code is not None:
            identity = marshal.dumps(code)
        else:
            cls = type(validator)
            identity = (cls.__module__ + ":" + cls.__qualname__).encode("utf-8")
        return hashlib.sha256(identity).hexdigest()

    # LLM: 共享证明取出时锁内复制hasher，释放锁后才读取正文和推进，避免并发修改同一对象。
    # 函数用途: 获取一个有界内存证明或片段。
    def _memo_get(self, key):
        if key[0] == 'proof':
            shared = (str(self._home), self._owner_id, key)
            with _PROCESS_MEMO_LOCK:
                item = _PROCESS_MEMOS.get(shared)
                if item is not None:
                    _PROCESS_MEMOS.move_to_end(shared)
                    return (*item[:-1], item[-1].copy() if item[-1] is not None else None) if item is not True else True
            return None
        with self._lock:
            item = self._memo.get(key)
            if item is not None:
                self._memo.move_to_end(key)
                return item[0]
        return None

    # LLM: 证明发布时锁内复制hasher；其余大正文仅交换不可变引用并在锁外释放淘汰项。
    # 函数用途: 有界保存片段和可续前缀证明。
    def _memo_put(self, key, value, cost=0):
        if key[0] == 'proof':
            shared = (str(self._home), self._owner_id, key)
            with _PROCESS_MEMO_LOCK:
                _PROCESS_MEMOS[shared] = ((*value[:-1], value[-1].copy() if value[-1] is not None else None)
                                           if value is not True else True)
                _PROCESS_MEMOS.move_to_end(shared)
                while len(_PROCESS_MEMOS) > _MAX_MEMO_ENTRIES:
                    _PROCESS_MEMOS.popitem(last=False)
            return
        discarded = []
        with self._lock:
            old = self._memo.pop(key, None)
            if old is not None:
                self._memo_bytes -= old[1]
                discarded.append(old)
            if cost <= _MAX_MEMO_BYTES:
                self._memo[key] = (value, cost)
                self._memo_bytes += cost
            while (
                len(self._memo) > _MAX_MEMO_ENTRIES
                or self._memo_bytes > _MAX_MEMO_BYTES
            ):
                _, item = self._memo.popitem(last=False)
                self._memo_bytes -= item[1]
                discarded.append(item)
        discarded.clear()

    # LLM: 来源元数据有硬界且不淘汰已见事实；每源只需撤销当前检查点，旧代由DB代次拒绝。
    # 函数用途: 跟踪有限来源及其最新撤销代次，耗尽时显式partial而不遗忘。
    def _mark(self, sid, generation=None):
        with self._lock:
            if sid not in self._seen and len(self._seen) >= _MAX_TRACKED_SOURCES:
                self._seen_saturated = True
                raise _Issue('source_tracking_budget', 'partial')
            self._seen.add(sid)
            if generation:
                self._revoked[sid] = generation

    # LLM: 耗尽后不再为未知来源作首次不存在判断，防止漏记的存在被后来删除掩盖。
    # 函数用途: 查询保守的来源存在标记或当前撤销代次。
    def _marked(self, sid, generation=None):
        with self._lock:
            return (
                (sid in self._seen or self._seen_saturated) if generation is None
                else self._revoked.get(sid) == generation
            )

    # LLM: view 由本实例签名，调用方不能改 through 或把 partial 改成 complete。
    # 函数用途: 签署可独立传递的 coverage 字典。
    def _sign(self, value):
        result = dict(value)
        result.pop("_signature", None)
        result["_signature"] = hmac.new(
            self._key, _json(result).encode("utf-8"), hashlib.sha256,
        ).hexdigest()
        return result

    # LLM: through 是已投影的真实字节边界；完整性只属于本次捕获范围。
    # 函数用途: 创建固定上界的查询 view。
    def _view(self, domain, parts, sid, checkpoint, status, reason, source_size=0):
        checkpoint = checkpoint or {}
        return self._sign({
            "view_version": 1,
            "domain": domain,
            "owner_id": self._owner_id,
            "source_parts": list(parts),
            "source_id": sid,
            "generation": checkpoint.get("generation", ""),
            "through": checkpoint.get("through", 0),
            "source_size": source_size,
            "status": status,
            "captured_status": status,
            "reason": reason,
            "skipped_records": checkpoint.get("skipped_records", 0),
            "record_errors": checkpoint.get("record_errors", []),
        })

    # LLM: 临时复核不足不能篡改原始捕获范围或完整性证据。
    # 函数用途: 返回一次查询的 coverage 状态。
    def _coverage(self, view, status=None, reason=None):
        value = dict(view)
        if status is not None:
            value["status"] = status
        if reason is not None:
            value["reason"] = reason
        return self._sign(value)

    # LLM: 先验签再使用路径、领域和 SQL 参数，不接受跨实例或篡改 view。
    # 函数用途: 验证一个查询 view。
    def _validate_view(self, view):
        if not isinstance(view, dict):
            raise _Issue("invalid_view")
        value = dict(view)
        signature = value.pop("_signature", None)
        expected = hmac.new(
            self._key, _json(value).encode("utf-8"), hashlib.sha256,
        ).hexdigest()
        if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
            raise _Issue("invalid_view")
        domain = value.get("domain")
        if domain not in _TABLES or value.get("view_version") != 1:
            raise _Issue("invalid_view")
        parts = _parts(value.get("source_parts"))
        if (
            value.get("owner_id") != self._owner_id
            or value.get("source_id") != self._source_id(domain, parts)
            or type(value.get("through")) is not int or value["through"] < 0
        ):
            raise _Issue("invalid_view")
        return dict(view), parts

    # LLM: 各 prefix 均复用 strict no-follow 原语，不把一次 resolve 当安全打开。
    # 函数用途: 捕获 home 到指定父目录的身份及目录变更时间。
    def _directories(self, parts, *, private=False):
        result = []
        for length in range(len(parts) + 1):
            descriptor = open_directory_beneath(
                self._home, parts[:length], require_dir_fd=True,
            )
            try:
                info = os.fstat(descriptor)
                if private:
                    self._private(info, directory=True)
                result.append((info.st_dev, info.st_ino, info.st_ctime_ns))
            finally:
                os.close(descriptor)
        return tuple(result)

    # LLM: 初始 FD 与返回前路径均须仍为同一单链接普通文件。
    # 函数用途: 打开一个只读来源并捕获本次来源稳定性边界。
    def _open_source(self, parts):
        parents = self._directories(parts[:-1])
        descriptor = open_readonly_file_beneath(self._home, parts)
        try:
            current = _stamp(os.fstat(descriptor))
            self._check_source(descriptor, parts, current, parents)
            return descriptor, current, parents
        except BaseException:
            os.close(descriptor)
            raise

    # LLM: 打开旧 FD 不证明真实来源仍在；所有成功出口都重核规范路径和父链。
    # 函数用途: 验证一次读取前后来源身份、内容元数据和附着状态未改变。
    def _check_source(self, descriptor, parts, expected, parents):
        held = os.fstat(descriptor)
        if (
            not stat.S_ISREG(held.st_mode) or held.st_nlink != 1
            or _stamp(held) != expected
        ):
            raise _Issue("source_changed")
        current_parents = self._directories(parts[:-1])
        if tuple(x[:2] for x in current_parents) != tuple(x[:2] for x in parents):
            raise _Issue("source_parent_changed")
        check = open_readonly_file_beneath(self._home, parts)
        try:
            if _stamp(os.fstat(check)) != expected:
                raise _Issue("source_changed")
        finally:
            os.close(check)

    # cache 是多个模块共用的历史目录，可为0755；内容仍由0600数据库保护。
    # 目录必须归宿主所有且不可被其它用户写入，不修改既有目录权限。
    def _private(self, info, *, directory=False):
        correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
        forbidden_permissions = 0o022 if directory else 0o077
        if (
            not correct_type or stat.S_IMODE(info.st_mode) & forbidden_permissions
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
            or (not directory and info.st_nlink != 1)
        ):
            raise _Issue("unsafe_cache_permissions")

    # LLM: 分片只装一个来源，容量随该来源字节增长：保留原 owner 库上限作底，再按原"库上限/单次读取上限"比例
    #   给每个来源字节配额，任一来源变大都不挤占其它来源或领域；来源未知（已删除）时只用原上限。
    # 函数用途: 返回主库或某来源分片的目录段、文件段、容量上限与 schema 标识。
    def _target(self, shard=None, source_bytes=None):
        if shard is None:
            return ("cache",), _DB_PARTS, _OWNER_INDEX_MAX_DB_BYTES, _SCHEMA
        cap = _OWNER_INDEX_MAX_DB_BYTES + (source_bytes or 0) * (
            _OWNER_INDEX_MAX_DB_BYTES // _OWNER_INDEX_MAX_READ_BYTES
        )
        return _SHARD_PARTS, (*_SHARD_PARTS, shard + _SHARD_SUFFIX), cap, _SHARD_SCHEMA

    # LLM: MEMORY journal 不需要磁盘侧文件；任何既有侧文件都不能被静默跟随或清理。
    # 函数用途: 拒绝数据库 journal、WAL 和 SHM 侧文件。
    def _reject_sidefiles(self, parts=_DB_PARTS):
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                descriptor = open_readonly_file_beneath(
                    self._home, (*parts[:-1], parts[-1] + suffix),
                )
            except FileNotFoundError:
                continue
            else:
                os.close(descriptor)
                raise _Issue("sqlite_sidefile_present")

    # LLM: 主文件 FD 跨 connect 存活，目录和叶身份在 SQL 前再次核验。
    # 函数用途: 检查 SQLite 仍使用本次绑定的私有缓存位置。
    def _check_database(self, descriptor, cache_fd, parents, expected, *, opening=False, target=None,
                        private_parents=False):
        directory, parts, cap, _schema = target or self._target()
        cache = os.fstat(cache_fd)
        self._private(cache, directory=True)
        if (cache.st_dev, cache.st_ino) != parents[-1][:2]:
            raise _Issue("cache_parent_changed")
        held = os.fstat(descriptor)
        self._private(held)
        if (held.st_dev, held.st_ino) != expected[:2]:
            raise _Issue("cache_changed")
        if held.st_size > cap:
            raise _Issue("cache_size_limit")
        current_parents = self._directories(directory, private=private_parents)
        if parts != _DB_PARTS:
            # 分片目录由多个来源共享，其它来源建/删分片会改其目录时间：只核验该目录身份；home/cache 全量、本分片叶身份与侧文件仍逐项核验。
            current_parents = (*current_parents[:-1], current_parents[-1][:2])
            parents = (*parents[:-1], parents[-1][:2])
        if current_parents != parents:
            raise _Issue("cache_parent_changed")
        check = open_readonly_file_beneath(self._home, parts)
        try:
            actual = os.fstat(check)
            self._private(actual)
            if (actual.st_dev, actual.st_ino) != expected[:2]:
                raise _Issue("cache_changed")
            if opening and (
                _stamp(actual) != expected or _stamp(held) != expected
            ):
                raise _Issue("cache_changed_during_connect")
        finally:
            os.close(check)
        self._reject_sidefiles(parts)

    # LLM: schema 只包含固定四域 typed 表及来源检查点，不承载领域写事实；分片只建检查点表，领域表由 advance 惰性建立。
    # 函数用途: 在同一事务中初始化派生数据库。
    def _initialize(self, connection, binding, publish_schema, schema=_SCHEMA):
        shard = schema == _SHARD_SCHEMA
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "CREATE TABLE ori_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                """CREATE TABLE ori_sources (
                    sid TEXT PRIMARY KEY, domain TEXT NOT NULL,
                    parts TEXT NOT NULL, validation TEXT NOT NULL,
                    generation TEXT NOT NULL, revision INTEGER NOT NULL,
                    stamp TEXT NOT NULL, through INTEGER NOT NULL,
                    sealed INTEGER NOT NULL, complete INTEGER NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE ori_spans (
                    sid TEXT NOT NULL, generation TEXT NOT NULL,
                    start INTEGER NOT NULL, stop INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    PRIMARY KEY (sid, generation, start)
                )"""
            )
            if not shard:
                for domain in _FIELDS:
                    self._initialize_domain(connection, domain)
                connection.execute(
                    "CREATE INDEX ori_telemetry_duration ON ori_telemetry"
                    "(sid, generation, duration_ms, pos, stop)"
                )
            connection.executemany(
                "INSERT INTO ori_meta(key,value) VALUES (?,?)",
                [("schema", schema), ("binding", binding)],
            )
            if not shard:
                _ensure_keyed_table(connection, "ori_wake_pending")
                _ensure_keyed_table(connection, "ori_pending_approvals")
            if publish_schema is not None:
                publish_schema(connection)
        except BaseException:
            connection.rollback()
            raise

    @contextmanager
    def upload_registry_transaction(self):
        """使用既有 owner 数据库与写锁同时提交上传索引和水位。"""
        try:
            with _home_advance_lock(self._home), self._database(create=True, write=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    _ensure_keyed_table(connection, "ori_upload_registry")
                    # 兼容曾在 ORI 内留下旧进度表的缓存，独立旧库不再打开。
                    connection.execute("DROP TABLE IF EXISTS progress")
                    yield connection
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        except (_Issue, sqlite3.Error, OSError) as error:
            status, reason = _failure(error)
            raise OwnerReadUnavailable({"status": status, "reason": reason}) from error

    def _pending_meta(self, connection, key):
        table = ("ori_wake_pending" if key == "wake_coverage" or key.startswith("wake_schedule:")
                 else "ori_pending_approvals")
        table_facts = connection.execute(
            "SELECT m.value FROM ori_meta m JOIN sqlite_master t ON t.name=? AND t.type='table' WHERE m.key=?",
            (table, "domain_generation:" + table),
        ).fetchone()
        if table_facts is None:
            return None
        row = connection.execute("SELECT value FROM ori_meta WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        try:
            receipt = json.loads(row[0])
        except (ValueError, TypeError):
            return None
        if not isinstance(receipt, dict) or receipt.pop("table_generation", None) != table_facts[0]:
            return None
        return receipt

    def pending_wake_summary(self, *, deadline=None):
        """同一读事务返回修复收据以及当前最早待处理时间。"""
        try:
            with self._database(deadline=deadline) as connection:
                connection.execute("BEGIN")
                receipt = self._pending_meta(connection, "wake_coverage")
                if receipt is None:
                    return None, False, None
                row = connection.execute(
                    "SELECT next_due_at FROM ori_wake_pending WHERE owner_id=? AND kind='subagent' "
                    "ORDER BY next_due_at LIMIT 1", (self._owner_id,),
                ).fetchone()
                return receipt, row is not None, row[0] if row is not None else None
        except (_Issue, sqlite3.Error, OSError, ValueError):
            return None, False, None

    def pending_subagent_references(self, limit):
        try:
            with self._database() as connection:
                return [row[0] for row in connection.execute(
                    "SELECT source_ref FROM ori_wake_pending WHERE owner_id=? AND kind='subagent' "
                    "ORDER BY next_due_at LIMIT ?", (self._owner_id, limit),
                )]
        except (_Issue, sqlite3.Error, OSError):
            return None

    def pending_schedule_summary(self, key, *, deadline=None):
        try:
            with self._database(deadline=deadline) as connection:
                connection.execute("BEGIN")
                receipt = self._pending_meta(connection, key)
                if not isinstance(receipt, dict) or not receipt["complete"]:
                    return receipt, False, None
                initial = (self._owner_id, receipt["generation"])
                signal = connection.execute(
                    "SELECT 1 FROM ori_wake_pending WHERE owner_id=? AND generation=? AND kind='signal' LIMIT 1",
                    initial,
                ).fetchone()
                due = connection.execute(
                    "SELECT next_due_at FROM ori_wake_pending WHERE owner_id=? AND generation=? "
                    "AND kind='progress' ORDER BY next_due_at LIMIT 1", initial,
                ).fetchone()
                return receipt, signal is not None, due[0] if due is not None else None
        except (_Issue, sqlite3.Error, OSError, ValueError, KeyError):
            return None, False, None

    def pending_approval_page(self, key, *, after="", limit=1, operation_id="", root_id=None):
        """用同一读事务绑定原审批页和它的覆盖收据。"""
        try:
            with self._database() as connection:
                connection.execute("BEGIN")
                receipt = self._pending_meta(connection, key)
                if not isinstance(receipt, dict) or not receipt.get("complete"):
                    return receipt, []
                where = ["a.owner_id=?"]
                parameters = [self._owner_id]
                if root_id is not None:
                    where.append("a.root_id=?")
                    parameters.append(root_id)
                else:
                    where.append("a.generation=?")
                    parameters.append(receipt["generation"])
                if operation_id:
                    where.append("a.approval_id=?")
                    parameters.append(operation_id)
                else:
                    where.append("a.approval_id>?")
                    parameters.append(after)
                rows = connection.execute(
                    "SELECT a.*, m.value AS projection FROM ori_pending_approvals a "
                    "LEFT JOIN ori_meta m ON m.key='approval_row:'||a.approval_id "
                    f"WHERE {' AND '.join(where)} ORDER BY a.approval_id LIMIT ?",
                    (*parameters, limit),
                ).fetchall()
                return receipt, rows
        except (_Issue, sqlite3.Error, OSError, ValueError, KeyError):
            return None, []

    def write_pending_wakes(self, expected, receipt, references, rows, *, key="wake_coverage"):
        return self._write_pending_projection(key, expected, receipt, references, rows)

    def write_pending_approvals(self, key, expected, receipt, *, rows=()):
        return self._write_pending_projection(key, expected, receipt, (), rows)

    def _write_pending_projection(self, key, expected, receipt, references, rows):
        """推进单份覆盖收据，页数据与游标同提交，冲突时低成本重读原事实。"""
        try:
            with _home_advance_lock(self._home), self._database(
                create=True, write=True, publish_schema=None,
            ) as connection:
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                _ensure_keyed_table(connection, "ori_wake_pending")
                _ensure_keyed_table(connection, "ori_pending_approvals")
                if self._pending_meta(connection, key) != expected:
                    return False
                if key == "wake_coverage" or key.startswith("wake_schedule:"):
                    self._write_pending_wakes(connection, key, receipt, references, rows)
                    table = "ori_wake_pending"
                else:
                    self._write_pending_approvals(connection, key, receipt, rows)
                    table = "ori_pending_approvals"
                table_generation = connection.execute(
                    "SELECT value FROM ori_meta WHERE key=?", ("domain_generation:" + table,),
                ).fetchone()[0]
                connection.execute(
                    "INSERT INTO ori_meta(key,value) VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, _json({**receipt, "table_generation": table_generation})),
                )
                connection.commit()
                return True
        except (_Issue, sqlite3.Error, OSError, ValueError):
            return False

    def _write_pending_wakes(self, connection, key, receipt, references, rows):
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ori_wake_pending_due ON ori_wake_pending(owner_id,kind,next_due_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ori_wake_pending_source ON ori_wake_pending(owner_id,source_ref)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ori_wake_pending_schedule "
            "ON ori_wake_pending(owner_id,generation,kind,next_due_at)"
        )
        connection.executemany(
            "DELETE FROM ori_wake_pending WHERE owner_id=? AND source_ref=?",
            ((self._owner_id, reference) for reference in references),
        )
        connection.executemany(
            "INSERT INTO ori_wake_pending (owner_id,thread_id,kind,next_due_at,source_ref,generation) "
            "VALUES (?,?,?,?,?,?)", ((self._owner_id, *row, receipt["generation"]) for row in rows),
        )
        if receipt["complete"]:
            # 同一代补写过的当前事实保留；被移除的旧来源在整轮完成时卸下。
            if key == "wake_coverage":
                connection.execute(
                    "DELETE FROM ori_wake_pending WHERE owner_id=? AND kind='subagent' AND generation<>?",
                    (self._owner_id, receipt["generation"]),
                )
            else:
                prefix = key + ":"
                connection.execute(
                    "DELETE FROM ori_wake_pending WHERE owner_id=? AND source_ref>=? AND source_ref<? AND generation<>?",
                    (self._owner_id, prefix, key + ";", receipt["generation"]),
                )

    def _write_pending_approvals(self, connection, key, receipt, rows):
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ori_pending_approvals_root "
            "ON ori_pending_approvals(owner_id,root_id,approval_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ori_pending_approvals_page "
            "ON ori_pending_approvals(owner_id,generation,approval_id)"
        )
        connection.executemany(
            "INSERT INTO ori_pending_approvals "
            "(owner_id,thread_id,root_id,approval_id,revision,created_at,generation) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(owner_id,approval_id) DO UPDATE SET thread_id=excluded.thread_id,"
            "root_id=excluded.root_id,revision=excluded.revision,created_at=excluded.created_at,"
            "generation=excluded.generation",
            ((self._owner_id, *row[:5], receipt["generation"]) for row in rows),
        )
        connection.executemany(
            "INSERT INTO ori_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (("approval_row:" + row[2], _json(row[5])) for row in rows),
        )
        if key == "approval_list_coverage" and receipt["complete"]:
            connection.execute(
                "DELETE FROM ori_meta WHERE key IN (SELECT 'approval_row:'||approval_id "
                "FROM ori_pending_approvals WHERE owner_id=? AND generation<>?)",
                (self._owner_id, receipt["generation"]),
            )
            connection.execute(
                "DELETE FROM ori_pending_approvals WHERE owner_id=? AND generation<>?",
                (self._owner_id, receipt["generation"]),
            )

    # 同一建表叶同时服务新库与旧缓存的惰性扩展，不另开连接或管理第二套索引。
    def _domain_validation(self, connection, domain, validator):
        validation = self._validator_tag(validator)
        if domain == 'usage' and validator is None:
            validation += ':method-stages-v2'
        row = connection.execute('SELECT value FROM ori_meta WHERE key=?', ('domain_generation:' + domain,)).fetchone()
        return validation + (':domain:' + row[0] if row else '')

    def _initialize_domain(self, connection, domain, shard=False):
        """缺失派生表换代；旧源逐项在原 advance 预算内重建，不批量清空历史水位。"""
        connection.execute('SAVEPOINT domain_projection')
        try:
            missing = connection.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?',
                                         ('table', _TABLES[domain])).fetchone() is None
            self._initialize_domain_table(connection, domain)
            if shard and domain == "telemetry":
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS ori_telemetry_duration ON ori_telemetry"
                    "(sid, generation, duration_ms, pos, stop)"
                )
                for statement in _TELEMETRY_AGGREGATE_DDL:
                    connection.execute(statement)
            if missing:
                connection.execute('INSERT INTO ori_meta(key,value) VALUES(?,?) '
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    ('domain_generation:' + domain, secrets.token_hex(16)))
            connection.execute('RELEASE domain_projection')
        except BaseException:
            connection.execute('ROLLBACK TO domain_projection')
            connection.execute('RELEASE domain_projection')
            raise

    def _initialize_domain_table(self, connection, domain):
        table = _TABLES[domain]
        columns = ", ".join(name + " " + kind for name, kind in _FIELDS[domain].items())
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (sid TEXT NOT NULL, generation TEXT NOT NULL, "
            f"pos INTEGER NOT NULL, stop INTEGER NOT NULL, payload TEXT NOT NULL, {columns}, "
            "PRIMARY KEY (sid, generation, pos, stop))"
        )
        existing = {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for name, kind in _FIELDS[domain].items():
            if name not in existing:
                default = "''" if kind == "TEXT" else "0"
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {name} {kind} NOT NULL DEFAULT {default}"
                )
        for label, field in (("identity", _ID_FIELDS[domain]), ("time", _TIME_FIELDS[domain])):
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS {table}_{label} ON {table}"
                f"(sid, generation, {field}, pos, stop)"
            )

    def _device_rebound(self, stored, binding):
        try:
            previous = json.loads(stored)
            root = previous["root"]
            if (not isinstance(root, list) or len(root) != 2
                    or any(type(value) is not int or value < 0 for value in root)
                    or root[0] == binding["root"][0]):
                return False
            # 旧版只持久化 owner 根身份。路径、inode、分片与旧格式都必须精确一致。
            prior_binding = {**binding, "root": [root[0], binding["root"][1]]}
            return stored == _json(prior_binding)
        except (KeyError, TypeError, ValueError):
            return False

    def _unlink_cache(self, descriptor, cache_fd, parents, expected, target):
        try:
            import fcntl
        except ImportError:
            raise _Issue("cache_reseed_lock_unavailable") from None
        # 锁住旧 inode，避免其它进程在同一叶名已重建后再删一次。
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Issue("cache_busy", "partial") from None
        self._check_database(
            descriptor, cache_fd, parents, expected, opening=True, target=target,
            private_parents=True,
        )
        os.unlink(target[1][-1], dir_fd=cache_fd)

    def _discard_cache(self, descriptor, cache_fd, parents, expected, target):
        self._unlink_cache(descriptor, cache_fd, parents, expected, target)
        raise _ReseedCache(parents)

    # LLM: timeout 为零；无 ATTACH、无全库 VACUUM、无磁盘临时表或磁盘 journal。
    # 函数用途: 提供始终关闭的、带身份检查和执行预算的短 SQLite 连接。
    @contextmanager
    def _database(self, *, create=False, write=False, deadline=None, publish_schema=methodcaller("commit"),
                  shard=None, source_bytes=None, reset=None):
        deadline = deadline if deadline is not None else time.monotonic() + 1.5
        with ExitStack() as stack:
            options = dict(create=create, write=write, deadline=deadline, publish_schema=publish_schema,
                           shard=shard, source_bytes=source_bytes)
            try:
                connection = stack.enter_context(self._open_database(**options, reset=reset, reseed=write))
            except _ReseedCache as rebound:
                connection = stack.enter_context(self._open_database(**options, rebound_parents=rebound.parents))
            yield connection

    @contextmanager
    def _open_database(self, *, create, write, deadline, publish_schema, shard, source_bytes,
                       reset=None, reseed=False, rebound_parents=None):
        from ..io.sqlite_pool import open_budgeted_sqlite
        target = self._target(shard, source_bytes)
        directory, parts, cap, schema = target
        cache_fd = descriptor = -1
        connection = None
        try:
            create_directories = create and rebound_parents is None
            if shard is not None:
                # 分片目录建在共享 cache 下：先按原口径核验 cache 本身不可被其它用户写入，再建/开分片目录。
                parent = open_directory_beneath(self._home, ("cache",), create=create_directories, require_dir_fd=True)
                try:
                    self._private(os.fstat(parent), directory=True)
                finally:
                    os.close(parent)
            cache_fd = open_directory_beneath(
                self._home, directory, create=create_directories, require_dir_fd=True,
            )
            cache = os.fstat(cache_fd)
            self._private(cache, directory=True)
            try:
                descriptor = open_readonly_file_beneath(self._home, parts)
            except FileNotFoundError:
                if not create and rebound_parents is None:
                    raise
                attached = tuple(parent[:2] for parent in self._directories(directory))
                if (attached[-1] != (cache.st_dev, cache.st_ino)
                        or rebound_parents is not None and attached != rebound_parents):
                    raise _Issue("cache_parent_changed") from None
                self._reject_sidefiles(parts)
                try:
                    seed = os.open(
                        parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600, dir_fd=cache_fd,
                    )
                except FileExistsError:
                    pass
                else:
                    os.close(seed)
                    if shard is not None:
                        # 同源旧版分片不再读取，首次创建新版分片时按原规则回收。
                        try:
                            os.unlink(shard + _SHARD_STALE_SUFFIX, dir_fd=cache_fd)
                        except FileNotFoundError:
                            pass
                descriptor = open_readonly_file_beneath(self._home, parts)
            held = os.fstat(descriptor)
            self._private(held)
            oversized = held.st_size > cap
            discard_shard = reseed and create and shard is not None and (reset or oversized)
            if oversized and not discard_shard:
                raise _Issue("cache_size_limit")
            # 超额分片仅开放一次元数据核验，丢弃前仍须确认绑定。
            if oversized:
                target = directory, parts, held.st_size, schema
            self._reject_sidefiles(parts)
            expected = _stamp(held)
            parents = self._directories(directory)
            if rebound_parents is not None and tuple(parent[:2] for parent in parents) != rebound_parents:
                raise _Issue("cache_parent_changed")
            binding = {"home": str(self._home), "root": list(parents[0][:2])}
            if shard is not None:
                binding["shard"] = shard
            encoded_binding = _json(binding)
            if held.st_size:
                header = os.pread(descriptor, 20, 0)
                if (
                    len(header) != 20
                    or header[:16] != b"SQLite format 3\0"
                    or header[18:20] != b"\x01\x01"
                ):
                    raise _Issue("unsupported_or_corrupt_cache")
            address = self._home.joinpath(*parts).as_uri()
            address += "?mode=" + ("rw" if write else "ro")
            connection = open_budgeted_sqlite(
                self._home.joinpath(*parts), address, uri=True, timeout=0.0, isolation_level=None,
            )
            self._check_database(
                descriptor, cache_fd, parents, expected, opening=True, target=target,
            )
            connection.row_factory = sqlite3.Row
            connection.set_authorizer(_authorize)
            connection.enable_load_extension(False)
            connection.execute("PRAGMA busy_timeout=0")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("PRAGMA mmap_size=0")
            connection.execute("PRAGMA cache_size=-2048")
            connection.execute("PRAGMA foreign_keys=ON")
            steps = 0

            # LLM: 执行中断是明确 partial，不被包装成查询成功零行。
            # 函数用途: 限制数据库虚拟机工作量及墙钟时间。
            def progress():
                nonlocal steps
                steps += 1000
                return int(steps > 2_000_000 or time.monotonic() >= deadline)

            connection.set_progress_handler(progress, 1000)
            if hasattr(connection, "setlimit"):
                connection.setlimit(
                    sqlite3.SQLITE_LIMIT_LENGTH, _OWNER_INDEX_MAX_DOCUMENT_BYTES + 65536,
                )
                connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            if held.st_size:
                metadata = dict(
                    connection.execute("SELECT key,value FROM ori_meta WHERE key IN ('schema','binding')").fetchall()
                )
                if metadata != {"schema": schema, "binding": encoded_binding}:
                    if not (reseed and metadata.get("schema") == schema
                            and self._device_rebound(metadata.get("binding"), binding)):
                        raise _Issue("cache_binding_mismatch")
                    self._discard_cache(descriptor, cache_fd, parents, expected, target)
                if reset:
                    generation = connection.execute(
                        "SELECT generation FROM ori_sources WHERE sid=?", (shard,),
                    ).fetchone()
                    if generation is None or generation[0] != reset:
                        raise _Issue("stale_generation", "partial")
                if discard_shard:
                    self._discard_cache(descriptor, cache_fd, parents, expected, target)
            if write:
                mode = connection.execute("PRAGMA journal_mode=MEMORY").fetchone()[0]
                if str(mode).lower() != "memory":
                    raise _Issue("unsupported_journal_mode")
                connection.execute("PRAGMA synchronous=FULL")
            else:
                connection.execute("PRAGMA query_only=ON")
            if held.st_size == 0:
                if not write:
                    raise _Issue("empty_cache")
                self._initialize(connection, encoded_binding, publish_schema, schema)
            if write:
                page_size = connection.execute("PRAGMA page_size").fetchone()[0]
                connection.execute(
                    "PRAGMA max_page_count=" + str(cap // page_size)
                )
            self._check_database(descriptor, cache_fd, parents, expected, target=target)
            yield connection
            self._check_database(descriptor, cache_fd, parents, expected, target=target)
        finally:
            try:
                if connection is not None:
                    connection.close()
            finally:
                try:
                    if descriptor >= 0:
                        os.close(descriptor)
                finally:
                    if cache_fd >= 0:
                        os.close(cache_fd)

    # LLM: 检查点损坏不能被解释成冷空库，且 through 必须落在原真实来源边界内。
    # 函数用途: 读取并验证一个来源的已提交检查点。
    def _checkpoint(self, connection, sid, domain, parts):
        row = connection.execute(
            "SELECT * FROM ori_sources WHERE sid=?", (sid,),
        ).fetchone()
        if row is None:
            return None
        value = dict(row)
        try:
            source_stamp = tuple(json.loads(value["stamp"]))
            valid = (
                value["domain"] == domain and value["parts"] == _json(list(parts))
                and len(source_stamp) == 5
                and all(type(x) is int for x in source_stamp)
                and isinstance(value["generation"], str) and bool(value["generation"])
                and isinstance(value["validation"], str)
                and type(value["revision"]) is int and value["revision"] > 0
                and type(value["through"]) is int
                and type(value["sealed"]) is int
                and 0 <= value["sealed"] <= value["through"] <= source_stamp[2]
                and value["complete"] in (0, 1)
            )
        except (TypeError, ValueError, KeyError):
            valid = False
        if not valid:
            raise _Issue("corrupt_checkpoint")
        value["stamp"] = source_stamp
        issues = connection.execute('SELECT value FROM ori_meta WHERE key=?', ('issues:' + sid,)).fetchone()
        if issues:
            try:
                diagnostics = json.loads(issues[0])
                if (not isinstance(diagnostics, dict) or type(diagnostics.get('count')) is not int
                        or diagnostics['count'] < 0 or not isinstance(diagnostics.get('samples'), list)
                        or len(diagnostics['samples']) > 16):
                    raise ValueError()
            except (ValueError, TypeError):
                raise _Issue('corrupt_record_diagnostics') from None
            if diagnostics.get('generation') == value['generation']:
                value.update(skipped_records=diagnostics['count'], record_errors=diagnostics['samples'])
        return value

    # LLM: 首次无来源不能因探测缓存而创建目录、种子或数据库。
    # 函数用途: 只读探测一个已存在的检查点。
    def _existing_checkpoint(self, sid, domain, parts, deadline, source_bytes=None):
        try:
            with self._database(deadline=deadline, shard=sid, source_bytes=source_bytes) as connection:
                return self._checkpoint(connection, sid, domain, parts)
        except FileNotFoundError:
            return None

    # 只接受本代次、准确字节计数的增量状态和前次写后尾窗摘要；旧格式不免验。
    def _append_witness_hasher(self, proof, size, through):
        if (not isinstance(proof, dict) or proof.get('schema') != 'owner_append_windows.v1'
                or type(proof.get('tail_start')) is not int
                or proof['tail_start'] != max(0, size - _APPEND_WITNESS_WINDOW_BYTES)
                or not isinstance(proof.get('tail_digest'), str)
                or len(proof['tail_digest']) != 64
                or any(ch not in '0123456789abcdef' for ch in proof['tail_digest'])
                or through > size):
            raise ValueError('invalid append window witness')
        return _ResumableSha256.from_state(proof.get('state'), size - through)

    # 只取窗口内完整锚点；大于窗口的旧span无法安全抽样时拒绝，交回完整分块证明。
    def _verify_append_windows(self, connection, checkpoint, windows, *, tail_verified=False):
        for start, stop, raw in windows:
            if start >= stop:
                continue
            spans = connection.execute(
                'SELECT start,stop,digest FROM ori_spans WHERE sid=? AND generation=?'
                ' AND start>=? AND start<? AND stop<=? ORDER BY start',
                (checkpoint['sid'], checkpoint['generation'], start, stop, stop),
            ).fetchall()
            # 链式尾摘要已覆盖这段；不足一个锚点时可能没有完整span落在窗口内。
            if not spans and tail_verified and start > 0 and stop - start < _ANCHOR_BYTES:
                continue
            if (not spans or spans[0]['start'] - start >= _ANCHOR_BYTES
                    or (start == 0 and spans[0]['start'] != 0)):
                return False
            position = spans[0]['start']
            for span in spans:
                if span['start'] != position or not position < span['stop'] <= stop:
                    return False
                piece = raw[span['start'] - start:span['stop'] - start]
                if not hmac.compare_digest(hashlib.sha256(piece).hexdigest(), span['digest']):
                    return False
                position = span['stop']
            if stop - position >= _ANCHOR_BYTES or (stop == checkpoint['through'] and position != stop):
                return False
        return True

    # 核验有界历史锚点，未索引增量SHA状态和尾窗摘要跨进程续接；所有拒绝均持久撤销旧见证。
    def _record_append_witness(self, parts, before, after, *, raw_after=None):
        lock = _home_advance_lock(self._home)
        if not lock.acquire(blocking=False):
            return False
        try:
            return self._record_append_witness_locked(parts, before, after, raw_after=raw_after)
        finally:
            lock.release()

    def _record_append_witness_locked(self, parts, before, after, *, raw_after):
        sid = self._source_id('telemetry', parts)
        with self._database(write=True, shard=sid, source_bytes=after[2]) as connection:
            connection.execute('BEGIN IMMEDIATE')

            def reject():
                connection.execute('DELETE FROM ori_meta WHERE key=?', ('append:' + sid,))
                connection.commit()
                return False

            if before[:2] != after[:2] or before[2] >= after[2]:
                return reject()
            full = isinstance(raw_after, (bytes, bytearray))
            mid = None
            if full:
                if len(raw_after) != after[2] or before[2] > _APPEND_WITNESS_FULL_PREFIX_BYTES:
                    return reject()
                head = raw_after
                tail_start = max(0, before[2] - _APPEND_WITNESS_WINDOW_BYTES)
                tail = raw_after[tail_start:]
            elif before[2] <= _APPEND_WITNESS_FULL_PREFIX_BYTES:
                # 可整读核验的前缀不接受抽样窗口，防止旧writer降级留下窗口外盲区。
                return reject()
            elif isinstance(raw_after, tuple) and len(raw_after) in (3, 5):
                if len(raw_after) == 5:
                    head, mid_start, mid, tail_start, tail = raw_after
                    if (not isinstance(mid, bytes) or type(mid_start) is not int
                            or not 0 <= mid_start <= before[2]
                            or len(mid) != min(4096, max(0, before[2] - mid_start))):
                        return reject()
                    head_limit = 4096
                else:
                    head, tail_start, tail = raw_after
                    head_limit = _APPEND_WITNESS_WINDOW_BYTES
                if (not isinstance(head, bytes) or not isinstance(tail, bytes)
                        or type(tail_start) is not int
                        or len(head) != min(head_limit, before[2])
                        or tail_start != max(0, before[2] - _APPEND_WITNESS_WINDOW_BYTES)
                        or len(tail) != after[2] - tail_start):
                    return reject()
            else:
                return reject()
            delta = tail[before[2] - tail_start:]
            if len(delta) != after[2] - before[2]:
                return reject()
            checkpoint = self._checkpoint(connection, sid, 'telemetry', parts)
            if checkpoint is None or checkpoint['through'] > before[2]:
                return reject()
            base = [checkpoint['generation'], checkpoint['through'], list(checkpoint['stamp'])]
            value = connection.execute('SELECT value FROM ori_meta WHERE key=?', ('append:' + sid,)).fetchone()
            try:
                previous = json.loads(value[0]) if value is not None else None
                if checkpoint['stamp'] == before:
                    if not full and checkpoint['through'] != before[2]:
                        return reject()
                    hasher = _ResumableSha256()
                    if full:
                        hasher.update(raw_after[checkpoint['through']:before[2]])
                else:
                    if (not isinstance(previous, list) or len(previous) != 5
                            or previous[:3] != base or previous[3] != list(before)):
                        return reject()
                    hasher = self._append_witness_hasher(previous[4], before[2], checkpoint['through'])
                    digest = hashlib.sha256(tail[:before[2] - tail_start]).hexdigest()
                    if not hmac.compare_digest(digest, previous[4]['tail_digest']):
                        return reject()
            except (ValueError, TypeError):
                return reject()
            through = checkpoint['through']
            windows = ([(0, through, raw_after)] if full else
                       [(0, min(len(head), through), head),
                        (tail_start, min(through, before[2]), tail)])
            if mid is not None:
                windows.append((mid_start, min(through, mid_start + len(mid)), mid))
            if not self._verify_append_windows(
                connection, checkpoint, windows,
                tail_verified=not full and checkpoint['stamp'] != before,
            ):
                return reject()
            hasher.update(delta)
            next_start = max(0, after[2] - _APPEND_WITNESS_WINDOW_BYTES)
            witness = dict(schema='owner_append_windows.v1', state=hasher.to_state(),
                           tail_start=next_start,
                           tail_digest=hashlib.sha256(tail[next_start - tail_start:]).hexdigest())
            connection.execute(
                'INSERT INTO ori_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                ('append:' + sid, _json([*base, list(after), witness])),
            )
            connection.commit()
            return True

    # 进程链或新格式持久见证必须绑定准确来源stamp；旧格式、坏摘要状态回退完整证明。
    def _witnessed_append(self, connection, checkpoint, observed):
        key = (str(self._home), tuple(json.loads(checkpoint['parts'])))
        with _PROCESS_MEMO_LOCK:
            chain = _PROCESS_APPENDS.get(key, ())
            stamp = checkpoint['stamp']
            for before, after in chain:
                if before == stamp:
                    stamp = after
                    if stamp == observed:
                        return True
        saved = connection.execute('SELECT value FROM ori_meta WHERE key=?', ('append:' + checkpoint['sid'],)).fetchone()
        if saved is not None:
            try:
                proof = json.loads(saved[0])
            except (ValueError, TypeError):
                raise _Issue('corrupt_append_witness') from None
            if (isinstance(proof, list) and len(proof) == 5
                    and proof[:4] == [checkpoint['generation'], checkpoint['through'], list(checkpoint['stamp']), list(observed)]):
                try:
                    self._append_witness_hasher(proof[4], observed[2], checkpoint['through'])
                    return True
                except (ValueError, TypeError):
                    return False
        return False

    # LLM: 持久续点绑定当前generation、through和来源stamp；支持保存span内增量摘要状态供冷进程小预算续跑。
    # 函数用途: 保存当前来源stamp对应的有限分块证明水位与可选块内摘要状态。
    def _save_proof(self, connection, checkpoint, observed, position, mid_span=None):
        if connection.execute('PRAGMA query_only').fetchone()[0]:
            return
        payload = [checkpoint['generation'], checkpoint['through'], list(observed), position]
        if mid_span is not None:
            payload.append(mid_span)
        value = _json(payload)
        connection.execute(
            'INSERT INTO ori_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            ('proof:' + checkpoint['sid'], value),
        )
        self._memo_put(("proof_progress", checkpoint["sid"], checkpoint["generation"]), position)

    # 前缀复核尚未发布新记录时 through 不变；显式完整读取仍须按真实字节进展续跑。
    def _advance_progress(self, view):
        checked, _ = self._validate_view(view)
        proof = self._memo_get(("proof_progress", checked["source_id"], checked["generation"])) or 0
        return checked["through"], proof

    # LLM: 未见证的已发布字节逐块完整复核；见证只认可领域锁内写后的有界头尾核验，共享hasher锁内复制。
    # 函数用途: 有界、可跨实例且可跨冷进程地核验检查点的完整已验证前缀。
    def _prove_prefix(self, connection, descriptor, checkpoint, observed, budget):
        sid = checkpoint["sid"]
        generation = checkpoint["generation"]
        target = checkpoint["through"]
        key = (
            "proof", sid, generation, checkpoint['validation'],
            observed, target,
        )
        if self._witnessed_append(connection, checkpoint, observed):
            return True
        cached = self._memo_get(key)
        if cached is True:
            return True
        if cached is None:
            position, span_start, span_stop, digest, hasher = 0, 0, 0, "", None
            saved = connection.execute('SELECT value FROM ori_meta WHERE key=?', ('proof:' + sid,)).fetchone()
            if saved is not None:
                try:
                    proof = json.loads(saved[0])
                    if (isinstance(proof, list) and len(proof) in (4, 5)
                            and proof[:3] == [generation, target, list(observed)]
                            and type(proof[3]) is int and 0 <= proof[3] <= target):
                        position = proof[3]
                        if len(proof) == 5 and proof[4] is not None:
                            mid = proof[4]
                            if (not isinstance(mid, list) or len(mid) != 4
                                    or type(mid[0]) is not int or type(mid[1]) is not int
                                    or not 0 <= mid[0] < position < mid[1] <= target
                                    or not isinstance(mid[2], str) or len(mid[2]) != 64):
                                raise ValueError("invalid mid-span proof")
                            span_row = connection.execute(
                                """SELECT start,stop,digest FROM ori_spans
                                   WHERE sid=? AND generation=? AND start=?""",
                                (sid, generation, mid[0]),
                            ).fetchone()
                            if (span_row is None or span_row["stop"] != mid[1]
                                    or span_row["digest"] != mid[2]):
                                raise ValueError("mismatched mid-span proof")
                            span_start, span_stop, digest = mid[0], mid[1], mid[2]
                            hasher = _ResumableSha256.from_state(mid[3], position - span_start)
                except (ValueError, TypeError, IndexError):
                    raise _Issue('corrupt_prefix_proof') from None
        else:
            position, span_start, span_stop, digest, old_hasher = cached
            hasher = old_hasher.copy() if old_hasher is not None else None
        while position < target:
            if budget.remaining <= 0 or time.monotonic() >= budget.deadline:
                state = (position, span_start, span_stop, digest, hasher)
                self._memo_put(key, state)
                mid_span = ([span_start, span_stop, digest, hasher.to_state()]
                            if hasher is not None else None)
                self._save_proof(connection, checkpoint, observed, position, mid_span)
                return None
            if hasher is None:
                span = connection.execute(
                    """SELECT start,stop,digest FROM ori_spans
                       WHERE sid=? AND generation=? AND start=?""",
                    (sid, generation, position),
                ).fetchone()
                if span is None or not position < span["stop"] <= target:
                    raise _Issue("corrupt_prefix_spans")
                span_start, span_stop, digest = (
                    span["start"], span["stop"], span["digest"],
                )
                hasher = _ResumableSha256()
            data = budget.read(descriptor, position, span_stop - position)
            if not data:
                state = (position, span_start, span_stop, digest, hasher)
                self._memo_put(key, state)
                mid_span = ([span_start, span_stop, digest, hasher.to_state()]
                            if hasher is not None else None)
                self._save_proof(connection, checkpoint, observed, position, mid_span)
                return None
            # 整段一次读全时用 hashlib 核对（与可续摘要器逐位一致）；只有被预算或分块截开的段才走可续的纯 Python 摘要。
            if position == span_start and len(data) == span_stop - span_start:
                position, hasher = span_stop, None
                if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest):
                    return False
                continue
            hasher.update(data)
            position += len(data)
            if position == span_stop:
                if not hmac.compare_digest(hasher.hexdigest(), digest):
                    return False
                hasher = None
        self._save_proof(connection, checkpoint, observed, position)
        self._memo_put(key, True)
        return True

    # LLM: summary 只作为规范 JSON 文档投影，不从裁剪明细重造 lifetime。
    # 函数用途: 检查使用汇总中的累计计数和原水位。
    def _validate_summary(self, row):
        if any(
            not isinstance(row.get(key), dict)
            for key in ("totals", "by_skill", "daily_history")
        ):
            raise _Issue("invalid_schema")
        total = 0
        for event in _EVENTS:
            value = row["totals"].get(event, 0)
            if type(value) is not int or value < 0:
                raise _Issue("invalid_schema")
            total += value
        sequence = row.get("last_sequence", total)
        if type(sequence) is not int or sequence != total:
            raise _Issue("invalid_schema")
        for collection in ("by_skill", "daily_history"):
            for key, counts in row[collection].items():
                if not isinstance(key, str) or not isinstance(counts, dict):
                    raise _Issue("invalid_schema")
                for event in _EVENTS:
                    value = counts.get(event, 0)
                    if type(value) is not int or value < 0:
                        raise _Issue("invalid_schema")
        return sequence

    # LLM: typed 列只来自通过领域基本结构门的原记录，不补造正文或业务事实。
    # 函数用途: 校验四域基本结构并提取允许查询的类型化字段。
    def _typed(self, domain, row, document):
        if not isinstance(row, dict):
            raise _Issue("invalid_schema")
        values = {
            name: row.get(name, "" if kind == "TEXT" else 0)
            for name, kind in _FIELDS[domain].items()
        }
        if domain == "telemetry":
            if row.get("schema") != "tool_call_telemetry.v1":
                raise _Issue("invalid_schema")
            for key in ("call_id", "tool_name"):
                if not isinstance(row.get(key), str) or not row[key]:
                    raise _Issue("invalid_schema")
            for key in ("started_at", "ended_at", "duration_ms"):
                if key not in row:
                    raise _Issue("invalid_schema")
                values[key] = _number(row[key])
            values["output_bytes"] = _number(row.get("output_bytes", 0))
            if (
                type(values["output_bytes"]) is not int
                or values["ended_at"] < values["started_at"]
                or not isinstance(row.get('status', 'ok'), str)
                or row.get("status", "ok") not in {"ok", "error", "denied", "timeout"}
                or not isinstance(row.get("args_summary", {}), dict)
            ):
                raise _Issue("invalid_schema")
            values["status"] = row.get("status", "ok")
        elif domain == "audit":
            required = {
                "entry_id", "timestamp", "action", "user_id", "channel",
                "target_type", "target_id", "status",
            }
            optional = {"details", "ip_address", "user_agent"}
            if (
                not required.issubset(row) or set(row) - required - optional
                or not isinstance(row.get("details", {}), dict)
                or not isinstance(row["entry_id"], str) or not row["entry_id"]
            ):
                raise _Issue("invalid_schema")
            values["timestamp"] = _number(row["timestamp"])
        elif domain == "scheduler":
            # LLM: 去重 membership 保留原始 dict run_id 口径；严格公开历史校验由 validator 注入。
            # 局部用途: 提取原始调度历史键而不接管 owner 事务或终态合法性。
            run_id = row.get("run_id") or ""
            if not isinstance(run_id, (str, int, float, bool)):
                raise _Issue("invalid_schema")
            values["run_id"] = str(run_id)
            for key in ("created_at", "ended_at"):
                raw = row.get(key)
                if raw is None:
                    values[key] = ""
                elif isinstance(raw, str):
                    values[key] = raw
                elif type(raw) in (int, float) and math.isfinite(raw):
                    values[key] = str(raw)
                else:
                    raise _Issue("invalid_schema")
            for key in ("owner_id", "task_id", "status"):
                if row.get(key) is None:
                    values[key] = ""
            if "schema" in row and not isinstance(row["schema"], str):
                raise _Issue("invalid_schema")
        elif domain == "task_rounds":
            if type(row.get("sequence")) is not int or row["sequence"] < 0:
                raise _Issue("invalid_schema")
        elif document:
            values = {
                name: "" if kind == "TEXT" else 0
                for name, kind in _FIELDS[domain].items()
            }
            values["record_type"] = "summary"
            values["sequence"] = self._validate_summary(row)
        else:
            if (
                not isinstance(row.get('event'), str)
                or row.get("event") not in _EVENTS
                or not isinstance(row.get("skill_id"), str) or not row["skill_id"]
                or not isinstance(row.get('kind', 'skill'), str)
                or row.get("kind", "skill") not in {"skill", "capability_package"}
            ):
                raise _Issue("invalid_schema")
            values["record_type"] = "event"
            values["kind"] = row.get("kind", "skill")
            for key in ("at", "date", "source"):
                if not isinstance(row.get(key), str):
                    raise _Issue("invalid_schema")
            for key in ("chars", "sequence", "body_chars", "strike_epoch"):
                value = row.get(key, 0)
                if type(value) is not int or value < 0:
                    raise _Issue("invalid_schema")
                values[key] = value
            for key in ("content_sha256", "task_key", "incarnation_id", "activation_id"):
                value = row.get(key, "")
                if not isinstance(value, str):
                    raise _Issue("invalid_schema")
                values[key] = value
        for key, kind in _FIELDS[domain].items():
            if kind == "TEXT" and not isinstance(values[key], str):
                raise _Issue("invalid_schema")
            if kind == 'INTEGER':
                if type(values[key]) is not int:
                    raise _Issue('invalid_schema')
                if not -2**63 <= values[key] <= _INT64_MAX:
                    raise _Issue('integer_out_of_range')
        if domain in {"telemetry", "scheduler"}:
            owner = values["owner_id"]
            if self._owner_id and owner not in ("", self._owner_id):
                raise _Issue("owner_mismatch")
        return tuple(values[name] for name in _FIELDS[domain])

    # LLM: 每次真实 JSON 解码成功后恰调用一次 validator；取消异常不能变成假空。
    # 函数用途: 解码一条新记录并生成独立的缓存正文及 typed 值。
    def _decode(self, raw, domain, document, validator, budget):
        budget.decoded += 1
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise _Issue("invalid_utf8") from None
        try:
            row = json.loads(text, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise _Issue("invalid_json") from None
        if validator is not None:
            try:
                accepted = validator(copy.deepcopy(row))
            except CancelledError:
                raise
            except Exception:
                raise _Issue("validator_rejected") from None
            if accepted is not None and accepted is not True:
                raise _Issue("validator_rejected")
        typed = self._typed(domain, row, document)
        try:
            payload = _json(row)
            size = len(payload.encode("utf-8"))
        except (ValueError, TypeError, RecursionError):
            raise _Issue("invalid_schema") from None
        if size > (_OWNER_INDEX_MAX_DOCUMENT_BYTES if document else _OWNER_INDEX_MAX_ROW_BYTES):
            raise _Issue("record_size_limit")
        return payload, typed

    # LLM: 无 LF 末行可见但保留其起点；追加后重读该行，并保留旧 through 可见版本。
    # 函数用途: 按真实 byte offset 解析有限新记录，返回可提交前缀及未解码片段。
    def _parse(self, descriptor, checkpoint, observed, document, validator, budget, *, skip_invalid_records=False):
        domain = checkpoint["domain"]
        start = 0 if document else checkpoint["sealed"]
        if not document and checkpoint["sealed"] == checkpoint["through"]:
            start = checkpoint["through"]
        key = (
            "fragment", checkpoint["sid"], checkpoint["generation"],
            checkpoint["revision"], observed, start,
        )
        cached = self._memo_get(key)
        buffer = bytearray(cached if isinstance(cached, bytes) else b"")
        target = observed[2]
        maximum = _OWNER_INDEX_MAX_DOCUMENT_BYTES if document else _OWNER_INDEX_MAX_ROW_BYTES
        if document and target > maximum:
            raise _Issue("document_size_limit")
        if start + len(buffer) > target:
            raise _Issue("corrupt_fragment")
        cursor = start
        through = checkpoint["through"]
        sealed = checkpoint["sealed"]
        records = []
        committed = bytearray()
        error = None
        skipped = 0
        samples = []
        while budget.active():
            if document:
                if len(buffer) < target:
                    data = budget.read(descriptor, len(buffer), target - len(buffer))
                    if not data:
                        break
                    buffer.extend(data)
                    continue
                try:
                    payload, typed = self._decode(
                        bytes(buffer), domain, True, validator, budget,
                    )
                except _Issue as failure:
                    error = failure.reason
                    break
                records.append((0, target, payload, typed))
                committed.extend(buffer)
                buffer.clear()
                through = sealed = target
                break
            newline = buffer.find(b"\n")
            at_target = cursor + len(buffer) == target
            if newline < 0 and not at_target:
                if len(buffer) > maximum:
                    error = "record_size_limit"
                    break
                data = budget.read(
                    descriptor, cursor + len(buffer),
                    min(target - cursor - len(buffer), maximum + 1 - len(buffer)),
                )
                if not data:
                    break
                buffer.extend(data)
                continue
            if newline < 0:
                if not buffer:
                    break
                length = len(buffer)
                has_lf = False
            else:
                length = newline + 1
                has_lf = True
            if length > maximum:
                error = "record_size_limit"
                break
            raw = bytes(buffer[:length])
            try:
                payload, typed = self._decode(
                    raw, domain, False, validator, budget,
                )
            except _Issue as failure:
                if not skip_invalid_records or not has_lf:
                    error = failure.reason
                    break
                skipped += 1
                if len(samples) < 16:
                    samples.append({'offset': cursor, 'stop': cursor + length, 'code': failure.reason})
                # 已知坏行仅跳过投影，原字节仍进入同代次前缀证明；健康后继可继续推进。
                committed.extend(raw)
                del buffer[:length]
                cursor += length
                through = sealed = cursor
                continue
            stop = cursor + length
            records.append((cursor, stop, payload, typed))
            committed.extend(raw)
            del buffer[:length]
            cursor = stop
            through = stop
            if has_lf:
                sealed = stop
            if not has_lf:
                break
        skip = max(0, checkpoint["through"] - start)
        delta = bytes(committed[skip:])
        if len(delta) != through - checkpoint["through"]:
            raise _Issue("invalid_parse_boundary")
        return {
            "records": records,
            "delta": delta,
            "through": through,
            "sealed": sealed,
            "fragment": bytes(buffer),
            "error": error,
            "skipped_records": skipped,
            "record_errors": samples,
        }

    # LLM: 哈希和大正文准备均在 SQL 事务及内存锁外完成。
    # 函数用途: 为新发布字节生成连续、不重叠的完整摘要区间。
    def _new_spans(self, checkpoint, delta):
        result = []
        start = checkpoint["through"]
        for offset in range(0, len(delta), _ANCHOR_BYTES):
            data = delta[offset:offset + _ANCHOR_BYTES]
            stop = start + len(data)
            result.append((
                checkpoint["sid"], checkpoint["generation"],
                start, stop, hashlib.sha256(data).hexdigest(),
            ))
            start = stop
        return result

    # LLM: 来源检查点、字节摘要和正文在同一 SQLite 事务发布，旧 flight 必须通过 revision/CAS。
    # 函数用途: 原子提交一个有限批次，不修改任何规范领域来源。
    def _publish(self, connection, old, checkpoint, parsed, observed, validation):
        spans = self._new_spans(checkpoint, parsed["delta"])
        table = _TABLES[checkpoint["domain"]]
        fields = list(_FIELDS[checkpoint["domain"]])
        columns = ["sid", "generation", "pos", "stop", "payload", *fields]
        placeholders = ",".join("?" for _ in columns)
        rows = [
            (
                checkpoint["sid"], checkpoint["generation"], pos, stop,
                payload, *typed,
            )
            for pos, stop, payload, typed in parsed["records"]
        ]
        complete = not parsed["error"] and parsed["through"] == observed[2]
        updated = {
            **checkpoint,
            "revision": 1 if old is None else old["revision"] + 1,
            "stamp": observed,
            "validation": validation,
            "through": parsed["through"],
            "sealed": parsed["sealed"],
            "complete": int(complete),
        }
        connection.execute("BEGIN IMMEDIATE")
        try:
            current = connection.execute(
                "SELECT generation,revision FROM ori_sources WHERE sid=?",
                (checkpoint["sid"],),
            ).fetchone()
            if old is None:
                matches = current is None
            else:
                matches = (
                    current is not None
                    and current["generation"] == old["generation"]
                    and current["revision"] == old["revision"]
                )
            if not matches:
                raise _Issue("publication_conflict", "partial")
            if old is not None and old["generation"] != checkpoint["generation"]:
                connection.execute(
                    f"DELETE FROM {table} WHERE sid=?", (checkpoint["sid"],),
                )
                connection.execute(
                    "DELETE FROM ori_spans WHERE sid=?", (checkpoint["sid"],),
                )
            if rows:
                connection.executemany(
                    f"INSERT INTO {table} ({','.join(columns)}) "
                    f"VALUES ({placeholders})",
                    rows,
                )
            if spans:
                connection.executemany(
                    "INSERT INTO ori_spans(sid,generation,start,stop,digest)"
                    " VALUES (?,?,?,?,?)", spans,
                )
            if checkpoint["domain"] == "telemetry":
                self._publish_telemetry_aggregate(connection, old, checkpoint, parsed)
            connection.execute(
                """INSERT INTO ori_sources
                   (sid,domain,parts,validation,generation,revision,stamp,
                    through,sealed,complete)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(sid) DO UPDATE SET
                     domain=excluded.domain, parts=excluded.parts,
                     validation=excluded.validation,
                     generation=excluded.generation, revision=excluded.revision,
                     stamp=excluded.stamp, through=excluded.through,
                     sealed=excluded.sealed, complete=excluded.complete""",
                (
                    updated["sid"], updated["domain"], updated["parts"],
                    validation, updated["generation"], updated["revision"],
                    _json(list(observed)), updated["through"],
                    updated["sealed"], updated["complete"],
                ),
            )
            issue_count = checkpoint.get('skipped_records', 0) + parsed.get('skipped_records', 0)
            issue_samples = (checkpoint.get('record_errors', []) + parsed.get('record_errors', []))[:16]
            updated.update(skipped_records=issue_count, record_errors=issue_samples)
            if issue_count:
                connection.execute('INSERT INTO ori_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    ('issues:' + updated['sid'], _json(dict(generation=updated['generation'], count=issue_count, samples=issue_samples))))
            else:
                connection.execute('DELETE FROM ori_meta WHERE key=?', ('issues:' + updated['sid'],))
            # 水位和代次已在同一事务更新，旧基线追加状态不再有效。
            connection.execute('DELETE FROM ori_meta WHERE key=?', ('append:' + updated['sid'],))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        next_start = 0 if checkpoint["document"] else updated["sealed"]
        if not checkpoint["document"] and updated["sealed"] == updated["through"]:
            next_start = updated["through"]
        if parsed["fragment"]:
            fragment_key = (
                "fragment", updated["sid"], updated["generation"],
                updated["revision"], observed, next_start,
            )
            self._memo_put(
                fragment_key, parsed["fragment"], len(parsed["fragment"]),
            )
        return updated

    # LLM: 聚合与行、检查点同一事务提交，只计入带 LF 的定稿行（stop<=sealed）；无 LF 尾行由读时按行补算。
    #   水位 [generation, sealed] 必须正好接上本轮起点才增量，否则保持滞后（读时显式 partial），不猜补；
    #   owner/错误码不是文本的旧行或已存聚合无法解析时整代撤销水位，读时回退原逐行查询。
    #   每个 owner/工具/日一行：本轮按键合并旧行（主键点查）后整行写回，耗时只进对数桶与无损部分和。
    # 函数用途: 在发布轮内增量维护遥测按日/工具的可合并聚合（精确计数/最大/和，近似分位用对数分桶）。
    def _publish_telemetry_aggregate(self, connection, old, checkpoint, parsed):
        key = "aggregate:" + checkpoint["sid"]
        generation = checkpoint["generation"]
        if old is None or old["generation"] != generation:
            for table in _TELEMETRY_AGGREGATE_TABLES:
                connection.execute(f"DELETE FROM {table}")
        else:
            mark = connection.execute("SELECT value FROM ori_meta WHERE key=?", (key,)).fetchone()
            if mark is None or mark[0] != _json([generation, checkpoint["sealed"]]):
                return
        index = _TELEMETRY_FIELD_INDEX
        days = {}
        for _pos, stop, _payload, typed in parsed["records"]:
            if stop > parsed["sealed"]:
                continue
            owner, tool, code = typed[index["owner_id"]], typed[index["tool_name"]], typed[index["error_code"]]
            if type(owner) is not str or (code is not None and type(code) is not str):
                connection.execute("DELETE FROM ori_meta WHERE key=?", (key,))
                return
            started, duration = typed[index["started_at"]], float(typed[index["duration_ms"]])
            group = days.setdefault((owner, tool, int(started // _UTC_DAY_SECONDS)), [0, 0, started, duration, [], {}, {}])
            group[0] += 1
            group[1] += typed[index["status"]] == "ok"
            group[2] = max(group[2], started)
            group[3] = max(group[3], duration)
            group[4].append(duration)
            bucket = _duration_bucket(duration)
            group[5][bucket] = group[5].get(bucket, 0) + 1
            if code:
                group[6][code] = group[6].get(code, 0) + 1
        rows = []
        try:
            for (owner, tool, day), (calls, succeeded, last_called, maximum, values, buckets, codes) in days.items():
                partials = []
                previous = connection.execute(
                    "SELECT calls,ok,last_called,max_duration,total,codes,buckets FROM ori_telemetry_agg_days"
                    " WHERE owner_id=? AND tool_name=? AND day=?", (owner, tool, day),
                ).fetchone()
                if previous is not None:
                    calls += previous[0]
                    succeeded += previous[1]
                    last_called = max(last_called, previous[2])
                    maximum = max(maximum, previous[3])
                    partials = json.loads(previous[4])
                    for name, amount in json.loads(previous[5]).items():
                        codes[name] = codes.get(name, 0) + amount
                    for bucket, amount in json.loads(previous[6]):
                        buckets[bucket] = buckets.get(bucket, 0) + amount
                rows.append((
                    owner, tool, day, calls, succeeded, last_called, maximum,
                    _json(_exact_partials(partials, values)), _json(codes), _json(sorted(buckets.items())),
                ))
        except (ValueError, TypeError, AttributeError):
            connection.execute("DELETE FROM ori_meta WHERE key=?", (key,))
            return
        connection.executemany(
            "INSERT INTO ori_telemetry_agg_days(owner_id,tool_name,day,calls,ok,last_called,max_duration,total,codes,"
            "buckets) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_id,tool_name,day) DO UPDATE SET "
            "calls=excluded.calls, ok=excluded.ok, last_called=excluded.last_called, max_duration=excluded.max_duration, "
            "total=excluded.total, codes=excluded.codes, buckets=excluded.buckets",
            rows,
        )
        connection.execute(
            "INSERT INTO ori_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, _json([generation, parsed["sealed"]])),
        )

    # LLM: 新代只重建派生表，不接管事实写、due 认领、配额或领域 CAS。
    # 函数用途: 构造一个从零推进的来源代次。
    def _fresh(self, sid, domain, parts, document, validation):
        return {
            "sid": sid,
            "domain": domain,
            "parts": _json(list(parts)),
            "validation": validation,
            "generation": secrets.token_hex(16),
            "revision": 0,
            "stamp": (0, 0, 0, 0, 0),
            "through": 0,
            "sealed": 0,
            "complete": 0,
            "document": document,
        }

    def forget(self, domain, relative_parts) -> bool:
        """事务删除一个已失去来源的派生投影，不改事实文件或其它来源。"""
        if domain not in _TABLES:
            raise ValueError("unsupported domain")
        parts = _parts(relative_parts)
        sid = self._source_id(domain, parts)
        lock = _home_advance_lock(self._home)
        with lock:
            # 先核验旧主库绑定，再处理分片，避免身份不符时先删分片。
            try:
                with self._database(write=True, deadline=_Budget().deadline) as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        connection.execute(f"DELETE FROM {_TABLES[domain]} WHERE sid=?", (sid,))
                        connection.execute("DELETE FROM ori_spans WHERE sid=?", (sid,))
                        connection.execute("DELETE FROM ori_meta WHERE key IN (?,?,?)", ("append:" + sid, "proof:" + sid, "issues:" + sid))
                        deleted = connection.execute("DELETE FROM ori_sources WHERE sid=?", (sid,)).rowcount
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
            except FileNotFoundError:
                deleted = 0
            # 来源分片整文件删除即回收；旧单文件里升级前的同源投影仍按原事务删除，保持旧版回滚可读。
            removed = False
            try:
                directory = open_directory_beneath(self._home, _SHARD_PARTS, require_dir_fd=True)
            except FileNotFoundError:
                pass
            else:
                try:
                    _, shard_parts, cap, schema = self._target(sid)
                    try:
                        descriptor = open_readonly_file_beneath(self._home, shard_parts)
                    except FileNotFoundError:
                        pass
                    else:
                        try:
                            expected = _stamp(os.fstat(descriptor))
                            parents = self._directories(_SHARD_PARTS)
                            target = _SHARD_PARTS, shard_parts, max(cap, expected[2]), schema
                            self._unlink_cache(descriptor, directory, parents, expected, target)
                            removed = True
                        finally:
                            os.close(descriptor)
                    try:
                        os.unlink(sid + _SHARD_STALE_SUFFIX, dir_fd=directory)
                        removed = True
                    except FileNotFoundError:
                        pass
                finally:
                    os.close(directory)
            with self._lock:
                self._seen.discard(sid)
                self._revoked.pop(sid, None)
                # 缓存总量有界；count 的 binding 不含明文 sid，整体废弃实例备忘避免留下旧计数。
                self._memo.clear()
                self._memo_bytes = 0
            with _PROCESS_MEMO_LOCK:
                _PROCESS_APPENDS.pop((str(self._home), parts), None)
                for key in list(_PROCESS_MEMOS):
                    if key[:2] == (str(self._home), self._owner_id) and sid in key[2]:
                        _PROCESS_MEMOS.pop(key)
            return removed or bool(deleted)

    # LLM: 首次缺源是无创建的有效空；已存在后删除、坏源、busy 和预算不足都有明确 coverage。
    # 函数用途: 有界推进一个固定领域和相对来源的读投影。
    def advance(
        self, domain, relative_parts, *, validator=None,
        max_rows=25000, max_bytes=33554432, max_ms=1500, skip_invalid_records=False, deadline=None,
    ):
        lock = _home_advance_lock(self._home)
        with lock:
            return self._advance(domain, relative_parts, validator=validator,
                                 max_rows=max_rows, max_bytes=max_bytes, max_ms=max_ms,
                                 skip_invalid_records=skip_invalid_records, deadline=deadline)

    # LLM: 进程内写推进由同 owner home 的可重入锁串行；进程间仍以SQLite事务和revision比较发布。
    # 函数用途: 执行锁内一次真实来源解析及检查点发布。
    def _advance(
        self, domain, relative_parts, *, validator=None,
        max_rows=25000, max_bytes=33554432, max_ms=1500, skip_invalid_records=False, deadline=None,
    ):
        budget = _Budget(max_rows, max_bytes, max_ms)
        if deadline is not None:
            budget.deadline = min(budget.deadline, deadline)
        self._last_advance_work = dict(items=0, bytes=0)
        if domain not in _TABLES:
            raise ValueError("unsupported domain")
        try:
            parts = _parts(relative_parts)
            validation = self._validator_tag(validator)
            if domain == 'usage' and validator is None:
                # 使用账新增阶段只重验该领域派生投影，不沿用旧校验器的invalid_schema缓存。
                validation += ':method-stages-v2'
        except ValueError:
            return self._view(
                domain, (), "", None, "unavailable", "invalid_source",
            )
        sid = self._source_id(domain, parts)
        checkpoint = None
        descriptor = -1
        observed = (0, 0, 0, 0, 0)
        try:
            try:
                descriptor, observed, parents = self._open_source(parts)
            except FileNotFoundError:
                previous = self._existing_checkpoint(
                    sid, domain, parts, budget.deadline,
                )
                if previous is not None or self._marked(sid):
                    return self._view(
                        domain, parts, sid, previous,
                        "unavailable", "source_deleted",
                    )
                return self._view(
                    domain, parts, sid, None, "complete", "source_absent",
                )
            self._mark(sid)
            document = domain == "usage" and parts[-1].lower().endswith(".json")
            reset = None
            while True:
                with self._database(
                    create=True, write=True, deadline=budget.deadline,
                    shard=sid, source_bytes=observed[2], reset=reset,
                ) as connection:
                    self._initialize_domain(connection, domain, shard=True)
                    validation = self._domain_validation(connection, domain, validator)
                    checkpoint = self._checkpoint(connection, sid, domain, parts)
                    old = checkpoint
                    rebuild = checkpoint is None
                    if checkpoint is not None:
                        checkpoint = {**checkpoint, "document": document}
                        old_stamp = checkpoint["stamp"]
                        rebuild = (
                            checkpoint["validation"] != validation
                            or self._marked(sid, checkpoint["generation"])
                        )
                        if not rebuild and observed != old_stamp:
                            rebuild = (
                                document
                                or observed[:2] != old_stamp[:2]
                                or observed[2] <= old_stamp[2]
                            )
                            if not rebuild:
                                proved = self._prove_prefix(
                                    connection, descriptor, checkpoint,
                                    observed, budget,
                                )
                                self._check_source(
                                    descriptor, parts, observed, parents,
                                )
                                if proved is None:
                                    return self._view(
                                        domain, parts, sid, checkpoint,
                                        "partial", "prefix_verification_budget",
                                        observed[2],
                                    )
                                rebuild = not proved
                        if rebuild:
                            self._mark(sid, checkpoint["generation"])
                    if rebuild and old is not None and not reset:
                        # LLM: 分片只装本来源，换代时整文件作废后重开空分片从零发布；不在单事务里逐行删除
                        #   大旧代（会越过 SQLite 进度预算而永久回滚），旧代已在上方撤销，读者按代次拒绝。
                        reset = old["generation"]
                        continue
                    if rebuild:
                        checkpoint = self._fresh(
                            sid, domain, parts, document, validation,
                        )
                    elif checkpoint["complete"] and checkpoint["stamp"] == observed:
                        self._check_source(descriptor, parts, observed, parents)
                        return self._view(
                            domain, parts, sid, checkpoint,
                            "complete", "unchanged", observed[2],
                        )
                    # LLM: 每轮最多解析 _OWNER_INDEX_MAX_PAGE_ROWS 条并立即以独立事务发布检查点（through 落在原行结束位置），
                    #   后续轮次被 SQLite 进度/时间预算中断时只丢本轮，已提交前缀不回滚；下一次调用从已提交 through 续跑。
                    #   单文档来源仍是一轮整解析。每轮发布仍走原 revision/CAS，旧代次只在本代首轮删除一次。
                    while True:
                        rows_cap = budget.max_rows
                        if not document:
                            budget.max_rows = min(rows_cap, budget.decoded + _OWNER_INDEX_MAX_PAGE_ROWS)
                        try:
                            parsed = self._parse(
                                descriptor, checkpoint, observed, document, validator, budget,
                                skip_invalid_records=skip_invalid_records,
                            )
                        finally:
                            budget.max_rows = rows_cap
                        self._check_source(descriptor, parts, observed, parents)
                        before = checkpoint["through"]
                        checkpoint = self._publish(
                            connection, old, checkpoint, parsed, observed, validation,
                        )
                        old = checkpoint
                        if (document or checkpoint["complete"] or parsed["error"]
                                or checkpoint["through"] == before or not budget.active()):
                            break
                    self._check_source(descriptor, parts, observed, parents)
                    if checkpoint["complete"]:
                        status, reason = "complete", "covered"
                    elif parsed["error"]:
                        # 已观察坏源时整次新查询不可用；已提交前缀只用于修复后续推进，不当作有效空或当前全貌。
                        status = "unavailable"
                        reason = parsed["error"]
                    else:
                        status, reason = "partial", "advance_budget"
                    return self._view(
                        domain, parts, sid, checkpoint, status, reason, observed[2],
                    )
        except (_Issue, OSError, sqlite3.Error, ValueError, TypeError, OverflowError) as error:
            status, reason = _failure(error)
            return self._view(
                domain, parts, sid, checkpoint, status, reason, observed[2],
            )
        finally:
            self._last_advance_work = dict(items=budget.decoded, bytes=budget.read_bytes)
            self._last_advance_checkpoint = dict(checkpoint) if checkpoint else None
            if descriptor >= 0:
                os.close(descriptor)

    def capture_view(self, domain, relative_parts, *, validator=None,
                     generation=None, through=None, deadline=None):
        """只捕获已存在的投影；缺失和滞后不会触发修复或创建。"""
        if domain not in _TABLES:
            raise ValueError("unsupported domain")
        parts = _parts(relative_parts)
        sid = self._source_id(domain, parts)
        checkpoint, descriptor = None, -1
        try:
            try:
                descriptor, observed, parents = self._open_source(parts)
            except FileNotFoundError:
                checkpoint = self._existing_checkpoint(sid, domain, parts, deadline)
                raise
            checkpoint = self._existing_checkpoint(sid, domain, parts, deadline, observed[2])
            if checkpoint is None:
                return self._view(domain, parts, sid, None, "unavailable", "index_missing", observed[2])
            with self._database(deadline=deadline, shard=sid, source_bytes=observed[2]) as connection:
                expected_validation = self._domain_validation(connection, domain, validator)
            if checkpoint['validation'] != expected_validation:
                raise _Issue('validator_or_domain_changed')
            if generation is not None and generation != checkpoint['generation']:
                raise _Issue('stale_generation')
            if through is not None and (type(through) is not int or not 0 <= through <= checkpoint['through']):
                raise _Issue('invalid_cursor_boundary')
            # 老边界只能来自真实完整记录的 stop；不接受任意字节截断。
            if through is not None and through != checkpoint['through']:
                if through and os.pread(descriptor, 1, through - 1) != b'\n':
                    raise _Issue('cursor_boundary_unproved', 'partial')
            view = self._view(domain, parts, sid, checkpoint,
                              'complete' if checkpoint['complete'] and observed == checkpoint['stamp'] else 'partial',
                              'covered' if observed == checkpoint['stamp'] else 'index_stale', observed[2])
            if through is not None:
                view = self._sign({**view, 'through': through})
            # 使用同一只读前缀证明与来源 fence；本路径不调用 advance。
            with self._reading(view):
                pass
            self._check_source(descriptor, parts, observed, parents)
            return view
        except FileNotFoundError:
            return self._view(domain, parts, sid, checkpoint, 'unavailable',
                              'source_deleted' if checkpoint else 'source_missing')
        except (_Issue, OSError, sqlite3.Error, ValueError, TypeError) as error:
            status, reason = _failure(error)
            return self._view(domain, parts, sid, checkpoint, status, reason)
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    def query_readonly_page(self, domain, relative_parts, *, validator=None, filters=None,
                            limit=100, descending=False, cursor='', scan_limit=None):
        """可跨实例的定位游标不携带权限；每次从可信来源重建本实例签名。"""
        import base64

        parts = _parts(relative_parts)
        extra, args = self._filters(domain, filters)
        mode = _OWNER_INDEX_MAX_PAGE_ROWS if scan_limit is None else scan_limit
        scope = hashlib.sha256(_json([str(self._home), self._owner_id]).encode()).hexdigest()
        binding = hashlib.sha256(_json([extra, args, descending, mode]).encode()).hexdigest()
        locator = None
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 16384:
                    raise ValueError()
                locator = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if (set(locator) != {'v', 'scope', 'source', 'generation', 'through', 'filter', 'keys'}
                        or locator['v'] != 1 or locator['scope'] != scope
                        or locator['source'] != self._source_id(domain, parts) or locator['filter'] != binding
                        or not isinstance(locator['generation'], str)):
                    raise ValueError()
            except (ValueError, TypeError, KeyError):
                raise ValueError('invalid portable cursor scope/filter/source') from None
        view = self.capture_view(domain, parts, validator=validator,
                                 generation=locator['generation'] if locator else None,
                                 through=locator['through'] if locator else None)
        after = None
        if locator:
            internal_binding = self._cursor_binding(view, extra, args, descending) + ':bounded:' + str(mode)
            after = self._sign(dict(cursor_version=1, binding=internal_binding, keys=locator['keys']))
        page = self.query(view, filters=filters, limit=limit, descending=descending,
                          after_cursor=after, include_total=False, scan_limit=mode)
        internal = page.get('next_cursor')
        if internal:
            value = dict(v=1, scope=scope, source=view['source_id'], generation=view['generation'],
                         through=view['through'], filter=binding, keys=internal['keys'])
            page['next_cursor'] = base64.urlsafe_b64encode(_json(value).encode()).decode()
        page['scan_cursor'] = page['next_cursor']
        return page

    # LLM: 固定through与检查点、count、page、聚合共享一个读事务；源变化仍须前后复核。
    # 函数用途: 为查询建立来源fence与一致SQLite读快照。
    @contextmanager
    def _reading(self, original):
        view, parts = self._validate_view(original)
        if view["status"] == "unavailable":
            raise _Issue(view["reason"])
        if view["captured_status"] not in {"complete", "partial"}:
            raise _Issue("invalid_view")
        sid = view["source_id"]
        descriptor = -1
        try:
            try:
                descriptor, observed, parents = self._open_source(parts)
            except FileNotFoundError:
                if not view["generation"] and not self._marked(sid):
                    yield view, None, None
                    return
                raise _Issue("source_deleted") from None
            if not view["generation"]:
                raise _Issue("source_appeared")
            self._mark(sid)
            budget = _Budget()
            with self._database(deadline=budget.deadline, shard=sid, source_bytes=observed[2]) as connection:
                connection.execute('BEGIN')
                checkpoint = self._checkpoint(
                    connection, sid, view["domain"], parts,
                )
                if (
                    checkpoint is None
                    or checkpoint["generation"] != view["generation"]
                    or checkpoint["through"] < view["through"]
                    or self._marked(sid, view["generation"])
                ):
                    raise _Issue("stale_generation")
                present = connection.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?',
                                             ('table', _TABLES[view['domain']])).fetchone()
                epoch = connection.execute('SELECT value FROM ori_meta WHERE key=?',
                                           ('domain_generation:' + view['domain'],)).fetchone()
                if present is None:
                    raise _Issue('projection_table_missing')
                if epoch and not checkpoint['validation'].endswith(':domain:' + epoch[0]):
                    raise _Issue('stale_domain_generation')
                old_stamp = checkpoint["stamp"]
                if observed != old_stamp:
                    if (
                        observed[:2] != old_stamp[:2]
                        or observed[2] <= old_stamp[2]
                    ):
                        self._mark(sid, checkpoint["generation"])
                        raise _Issue("stale_generation")
                    proved = self._prove_prefix(
                        connection, descriptor, checkpoint, observed, budget,
                    )
                    self._check_source(descriptor, parts, observed, parents)
                    if proved is None:
                        raise _Issue("prefix_verification_budget", "partial")
                    if not proved:
                        self._mark(sid, checkpoint["generation"])
                        raise _Issue("stale_generation")
                yield view, connection, checkpoint
                self._check_source(descriptor, parts, observed, parents)
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    # LLM: 无 LF 尾行追加后可产生同一物理行的新版本，旧 through 仍选择当时版本。
    # 函数用途: 生成固定来源代次和字节边界的可见行条件。
    def _visible(self, view):
        table = _TABLES[view["domain"]]
        sql = (
            "r.sid=? AND r.generation=? AND r.stop<=?"
            f" AND NOT EXISTS (SELECT 1 FROM {table} v"
            " WHERE v.sid=r.sid AND v.generation=r.generation"
            " AND v.pos=r.pos AND v.stop>r.stop AND v.stop<=?)"
        )
        args = [
            view["source_id"], view["generation"],
            view["through"], view["through"],
        ]
        return table, sql, args

    # LLM: 字段及运算符由内部白名单决定；JSON 路径和值只通过绑定参数进入 SQL。
    # 函数用途: 编译等值、时间范围、最小耗时及多字段 JSON 过滤。
    def _filters(self, domain, filters):
        if filters is None:
            return "", []
        if not isinstance(filters, dict):
            raise ValueError("filters must be a dictionary")
        clauses, args = [], []
        for key, expected in filters.items():
            if key in ("since", "until", "min_duration_ms"):
                if expected is None:
                    continue
                if key == "min_duration_ms":
                    if domain != "telemetry":
                        raise ValueError("duration filter requires telemetry")
                    field, operator = "duration_ms", ">="
                    value = _number(expected)
                else:
                    field = _TIME_FIELDS[domain]
                    operator = ">=" if key == "since" else "<="
                    if domain in {"telemetry", "audit", "task_rounds"}:
                        value = _number(expected)
                    elif isinstance(expected, str):
                        value = expected
                    else:
                        raise ValueError("expected string timestamp")
                clauses.append(f"r.{field}{operator}?")
                args.append(value)
                continue
            if isinstance(key, str) and key in _FIELDS[domain]:
                if expected is None:
                    clauses.append(f"r.{key} IS NULL")
                elif type(expected) in (str, int, float, bool):
                    if type(expected) is float and not math.isfinite(expected):
                        raise ValueError("nonfinite filter")
                    clauses.append(f"r.{key}=?")
                    args.append(expected)
                else:
                    raise ValueError("typed equality requires a scalar")
                continue
            if isinstance(key, tuple):
                segments = key
            elif isinstance(key, str):
                segments = tuple(key.split("."))
            else:
                raise ValueError("unknown filter")
            if (
                not segments or len(segments) > 8
                or segments[0] not in _JSON_ROOTS[domain]
                or any(
                    not isinstance(part, str) or not part or len(part) > 512
                    or "\0" in part for part in segments
                )
            ):
                raise ValueError("unknown filter")
            path = "$" + "".join(
                "." + json.dumps(part, ensure_ascii=False) for part in segments
            )
            if expected is None:
                clauses.append("json_type(r.payload,?)='null'")
                args.append(path)
            elif isinstance(expected, (dict, list)):
                clauses.append("json_extract(r.payload,?)=json(?)")
                args.extend((path, _json(expected)))
            elif type(expected) in (str, int, float, bool):
                if type(expected) is float and not math.isfinite(expected):
                    raise ValueError("nonfinite filter")
                clauses.append("json_extract(r.payload,?)=?")
                args.extend((path, expected))
            else:
                raise ValueError("unsupported JSON equality")
        return (
            "".join(" AND " + clause for clause in clauses),
            args,
        )

    # LLM: 遥测按物理顺序；审计时间相等时始终保留原物理顺序。
    # 函数用途: 选择固定领域的稳定排序。
    def _order(self, domain, descending):
        return ",".join(
            f"{expression} {'DESC' if reverse else 'ASC'}"
            for expression, reverse in self._seek_keys(domain, descending)
        )

    # LLM: 每页正文重新解码成独立对象，调用方修改不会污染下一次查询。
    # 函数用途: 从游标读取一个受输出字节上限保护的结果页。
    def _payloads(self, cursor):
        return [row for _, row in self._decoded_payloads(cursor)]

    def _decoded_payloads(self, cursor):
        size = 0
        for record in cursor:
            payload = record["payload"]
            if not isinstance(payload, str):
                raise _Issue("corrupt_cached_payload")
            size += len(payload.encode("utf-8"))
            if size > _OWNER_INDEX_MAX_RESULT_BYTES:
                raise _Issue("result_byte_budget", "partial")
            try:
                row = json.loads(payload, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                raise _Issue("corrupt_cached_payload") from None
            if not isinstance(row, dict):
                raise _Issue("corrupt_cached_payload")
            yield record, row

    # LLM: 排序键只来自固定SQL白名单；审计同时间始终按物理位置升序，不丢掉并列行。
    # 函数用途: 给分页生成真实排序表达式与各键方向。
    def _seek_keys(self, domain, descending):
        if domain == 'audit':
            return [('r.timestamp', descending), ('r.pos', False)]
        if domain == 'scheduler':
            return [("COALESCE(NULLIF(r.ended_at,''),r.created_at)", descending),
                    ('r.run_id', descending), ('r.pos', descending)]
        return [('r.pos', descending)]

    # LLM: 游标绑定固定view、owner、来源、代次、水位、规范化过滤SQL及排序，而非调用对象地址。
    # 函数用途: 构造不可跨范围复用的分页绑定摘要。
    def _cursor_binding(self, view, extra, args, descending):
        material = [str(self._home), self._owner_id, view['domain'], view['source_id'],
                    view['generation'], view['through'], view['captured_status'], extra, args, descending]
        return hashlib.sha256(_json(material).encode('utf-8')).hexdigest()

    # LLM: 验签后才可使用键；有效签名也必须符合本次字段类型、过滤及排序绑定。
    # 函数用途: 校验seek游标并生成不依赖OFFSET的词典序范围谓词。
    def _seek_clause(self, cursor, binding, keys):
        if cursor is None:
            return '', []
        if not isinstance(cursor, dict):
            raise _Issue('invalid_cursor')
        try:
            value = dict(cursor)
            signature = value.pop('_signature', None)
            expected = self._sign(value)['_signature']
            values = value.get('keys')
            valid = (set(value) == {'cursor_version', 'binding', 'keys'}
                     and value['cursor_version'] == 1 and value['binding'] == binding
                     and isinstance(signature, str) and hmac.compare_digest(signature, expected)
                     and isinstance(values, list) and len(values) == len(keys)
                     and all(type(v) in (str, int, float) for v in values)
                     and all(not isinstance(v, float) or math.isfinite(v) for v in values)
                     and all(not isinstance(v, int) or -2**63 <= v <= _INT64_MAX for v in values))
        except (ValueError, TypeError, OverflowError):
            valid = False
        if not valid:
            raise _Issue('invalid_cursor')
        directions = [descending for _expression, descending in keys]
        if len(set(directions)) == 1:
            expressions = ','.join(expression for expression, _descending in keys)
            placeholders = ','.join('?' for _key in keys)
            operator = '<' if directions[0] else '>'
            return f' AND ({expressions}){operator}({placeholders})', values
        # 审计时间倒序、同时间位置正序：首个边界约束让时间索引可执行范围seek。
        return ' AND r.timestamp<=? AND (r.timestamp<? OR r.pos>?)', [values[0], *values]

    # LLM: 参数错误不触碰事实或隐藏为零；总数按固定view缓存，seek和旧offset分别执行。
    # 函数用途: 查询一个固定 view 的过滤分页。
    def query(
        self, view, *, filters=None, limit=100, offset=0, descending=False,
        after_cursor=None, include_total=True, scan_limit=None,
    ):
        if (
            type(limit) is not int or not 0 <= limit <= _OWNER_INDEX_MAX_PAGE_ROWS
            or type(offset) is not int or not 0 <= offset <= 10_000_000
            or type(descending) is not bool
        ):
            raise ValueError("invalid pagination")
        if after_cursor is not None and offset:
            raise ValueError('after_cursor cannot be combined with offset')
        if type(include_total) is not bool or (scan_limit is not None and
                (type(scan_limit) is not int or not 1 <= scan_limit <= _OWNER_INDEX_MAX_PAGE_ROWS or offset)):
            raise ValueError('invalid bounded pagination')
        checked = None
        try:
            checked, _ = self._validate_view(view)
            extra, filter_args = self._filters(checked["domain"], filters)
            keys = self._seek_keys(checked['domain'], descending)
            binding = self._cursor_binding(checked, extra, filter_args, descending)
            if scan_limit is not None:
                binding += ':bounded:' + str(scan_limit)
            seek, seek_args = self._seek_clause(after_cursor, binding, keys)
            with self._reading(checked) as (current, connection, _checkpoint):
                if connection is None:
                    return {
                        "rows": [], "total_count": 0 if include_total else None, 'next_cursor': None, "scanned": 0,
                        "coverage": self._coverage(current, "complete", "source_absent"),
                    }
                table, condition, args = self._visible(current)
                if scan_limit is not None:
                    if limit == 0:
                        return dict(rows=[], total_count=None, scanned=0, scan_cursor=None, next_cursor=None,
                                    coverage=self._coverage(current))
                    selected = ','.join(f'{expression} AS _key{n}' for n, (expression, _) in enumerate(keys))
                    order = self._order(current['domain'], descending)
                    # LIMIT 先截取候选窗口，稀疏谓词只在窗口内求值。
                    candidates = connection.execute(
                        f"WITH candidates AS (SELECT r.rowid AS _candidate_rowid FROM {table} r WHERE {condition}{seek} ORDER BY "
                        + order
                        + " LIMIT ?) SELECT r.payload," + selected + ", (1" + extra
                        + f") AS _match FROM candidates c JOIN {table} r ON r.rowid=c._candidate_rowid ORDER BY " + order,
                        [*args, *seek_args, scan_limit + 1, *filter_args])
                    records, scanned, last, more, size = [], 0, None, False, 0
                    byte_limited = False
                    for record in candidates:
                        if scanned >= scan_limit or len(records) >= limit:
                            more = True
                            break
                        cost = len(record['payload'].encode('utf-8'))
                        if size + cost > _OWNER_INDEX_MAX_RESULT_BYTES:
                            more, byte_limited = True, True
                            break
                        size += cost
                        scanned += 1
                        last = record
                        if record['_match']:
                            records.append(record)
                    next_cursor = self._sign(dict(cursor_version=1, binding=binding,
                        keys=[last[f'_key{n}'] for n in range(len(keys))])) if more and last else None
                    return dict(rows=self._payloads(records), total_count=None, scanned=scanned,
                                scan_cursor=next_cursor, next_cursor=next_cursor, coverage=self._coverage(
                                    current, 'partial', 'scan_byte_budget') if byte_limited else self._coverage(current))
                condition += extra
                args.extend(filter_args)
                total = None
                if include_total and current["captured_status"] == "complete":
                    count_key = ('count', binding)
                    total = self._memo_get(count_key)
                    if total is None:
                        total = connection.execute(
                            f"SELECT COUNT(*) FROM {table} r WHERE {condition}", args,
                        ).fetchone()[0]
                        self._memo_put(count_key, total)
                selected = ','.join(f'{expression} AS _key{n}' for n, (expression, _direction) in enumerate(keys))
                cursor = connection.execute(
                    f"SELECT r.payload,{selected} FROM {table} r WHERE {condition}{seek}"
                    " ORDER BY " + self._order(current["domain"], descending)
                    + (' LIMIT ? OFFSET ?' if offset else ' LIMIT ?'),
                    [*args, *seek_args, limit + 1, *([offset] if offset else [])],
                )
                records, result_size = [], 0
                for record in cursor:
                    result_size += len(record['payload'].encode('utf-8'))
                    if result_size > _OWNER_INDEX_MAX_RESULT_BYTES:
                        raise _Issue('result_byte_budget', 'partial')
                    records.append(record)
                rows = self._payloads(records[:limit])
                next_cursor = None
                if limit and len(records) > limit:
                    next_cursor = self._sign({'cursor_version': 1, 'binding': binding,
                        'keys': [records[limit - 1][f'_key{n}'] for n in range(len(keys))]})
                coverage = self._coverage(
                    current, current["captured_status"],
                    "covered" if total is not None else current["reason"],
                )
                result = {
                    "rows": rows, "total_count": total, "coverage": coverage, 'next_cursor': next_cursor,
                }
            return result
        except (_Issue, OSError, sqlite3.Error, OverflowError, TypeError) as error:
            coverage = self._failure_coverage(checked, error)
            return {"rows": [], "total_count": None, "coverage": coverage, 'next_cursor': None, "scanned": 0, "scan_cursor": None}

    # LLM: 输入只保留本批 ID；超过上限显式拒绝，不构造或复制历史全集。
    # 函数用途: 规范化有界批量查找参数。
    def _ids(self, ids):
        if isinstance(ids, (str, bytes)):
            raise ValueError("ids must be an iterable of strings")
        result = []
        seen = set()
        for value in ids:
            if not isinstance(value, str):
                raise ValueError("each id must be a string")
            if len(value) > _OWNER_INDEX_MAX_ROW_BYTES:
                raise ValueError("id too large")
            if value not in seen:
                seen.add(value)
                result.append(value)
            if len(result) > _MAX_BATCH_IDS:
                raise ValueError("too many ids")
        return result

    # LLM: 失败的空集合不代表“不存在”，只有 complete coverage 才能用于负判断。
    # 函数用途: 生成批量 API 的一致失败信封。
    def _batch_failure(self, checked, error, *, lookup=False):
        coverage = self._failure_coverage(checked, error)
        if lookup:
            return {"rows": {}, "coverage": coverage}
        return {"ids": frozenset(), "coverage": coverage}

    def _identity_rows(self, connection, view, requested, *, lookup=False):
        table, condition, args = self._visible(view)
        identity = _ID_FIELDS[view["domain"]]
        if lookup:
            select = f"SELECT r.{identity} AS identity,r.payload"
            suffix = (
                f" AND r.pos=(SELECT MAX(n.pos) FROM {table} n"
                " WHERE n.sid=r.sid AND n.generation=r.generation"
                f" AND n.{identity}=r.{identity} AND n.stop<=?)"
            )
            suffix_args = [view["through"]]
        else:
            select = f"SELECT DISTINCT r.{identity} AS identity"
            suffix = ""
            suffix_args = []
        for start in range(0, len(requested), 200):
            batch = requested[start:start + 200]
            placeholders = ",".join("?" for _ in batch)
            yield from connection.execute(
                f"{select} FROM {table} r WHERE {condition}"
                f" AND r.{identity} IN ({placeholders}){suffix}",
                [*args, *batch, *suffix_args],
            )

    def _batch_coverage(self, view):
        status = view["captured_status"]
        return self._coverage(view, status, "covered" if status == "complete" else view["reason"])

    # LLM: SQL 的 IN 只接收本批 ID；scheduler 不扫描再复制 lifetime Python set。
    # 函数用途: 返回固定 view 中命中的本批身份及覆盖状态。
    def membership(self, view, ids):
        requested = self._ids(ids)
        checked = None
        try:
            checked, _ = self._validate_view(view)
            found = set()
            with self._reading(checked) as (current, connection, _checkpoint):
                if connection is not None:
                    found.update(row["identity"] for row in self._identity_rows(connection, current, requested))
                result = {
                    "ids": frozenset(found),
                    "coverage": self._batch_coverage(current),
                }
            return result
        except (_Issue, OSError, sqlite3.Error) as error:
            return self._batch_failure(checked, error)

    # LLM: 只查请求身份，重复 call_id 按固定 through 内最后物理记录胜出，历史 query 不去重。
    # 函数用途: 批量读取遥测或其它领域的 last-wins 身份明细。
    def lookup_many(self, view, ids):
        requested = self._ids(ids)
        checked = None
        try:
            checked, _ = self._validate_view(view)
            found = {}
            with self._reading(checked) as (current, connection, _checkpoint):
                if connection is not None:
                    records = self._identity_rows(connection, current, requested, lookup=True)
                    for record, row in self._decoded_payloads(records):
                        found[record["identity"]] = row
                result = {
                    "rows": found,
                    "coverage": self._batch_coverage(current),
                }
            return result
        except (_Issue, OSError, sqlite3.Error) as error:
            return self._batch_failure(checked, error, lookup=True)

    # LLM: 精确 nearest-rank 使用 SQLite 排序样本，不以日桶或近似算法冒充 p50/p95。
    # 函数用途: 在完整固定 view 和白名单过滤下计算精确分位。
    def quantiles(
        self, view, *, field="duration_ms",
        probabilities=(0.5, 0.95), filters=None,
    ):
        probabilities = tuple(probabilities)
        if (
            len(probabilities) > 32
            or any(
                type(value) not in (int, float)
                or not math.isfinite(value) or not 0 <= value <= 1
                for value in probabilities
            )
        ):
            raise ValueError("invalid probabilities")
        checked = None
        try:
            checked, _ = self._validate_view(view)
            allowed = {
                "telemetry": {"duration_ms", "started_at", "ended_at", "output_bytes"},
                "audit": {"timestamp"},
                "scheduler": set(),
                "usage": {"sequence", "chars", "body_chars", "strike_epoch"},
            }
            if field not in allowed[checked["domain"]]:
                raise ValueError("unknown numeric field")
            extra, filter_args = self._filters(checked["domain"], filters)
            with self._reading(checked) as (current, connection, _checkpoint):
                if current["captured_status"] != "complete":
                    raise _Issue("incomplete_capture", "partial")
                if connection is None:
                    result = {
                        "values": {str(value): None for value in probabilities},
                        "total_count": 0,
                        "coverage": self._coverage(current, "complete", "source_absent"),
                    }
                else:
                    table, condition, args = self._visible(current)
                    condition += extra + f" AND r.{field} IS NOT NULL"
                    args.extend(filter_args)
                    total = connection.execute(
                        f"SELECT COUNT(*) FROM {table} r WHERE {condition}",
                        args,
                    ).fetchone()[0]
                    values = {}
                    for probability in probabilities:
                        if total == 0:
                            values[str(probability)] = None
                            continue
                        rank = max(1, math.ceil(total * probability))
                        value = connection.execute(
                            f"SELECT r.{field} FROM {table} r"
                            f" WHERE {condition}"
                            f" ORDER BY r.{field} ASC,r.pos ASC LIMIT 1 OFFSET ?",
                            [*args, rank - 1],
                        ).fetchone()
                        if value is None:
                            raise _Issue("corrupt_quantile_projection")
                        values[str(probability)] = value[0]
                    result = {
                        "values": values,
                        "total_count": total,
                        "coverage": self._coverage(current, "complete", "covered"),
                    }
            return result
        except (_Issue, OSError, sqlite3.Error) as error:
            return {"values": {}, "total_count": None, "coverage": self._failure_coverage(checked, error)}


    # LLM: 聚合失败不带业务零计数，保留真实coverage类别。
    # 函数用途: 生成聚合错误信封。
    def _rollup_failure(self, checked, error):
        return {'value': None, 'coverage': self._failure_coverage(checked, error)}

    def _failure_coverage(self, checked, error):
        status, reason = _failure(error)
        if checked is None:
            return self._view("", (), "", None, status, reason)
        return self._coverage(checked, status, reason)

    # LLM: 仅 since/until/owner_id 过滤且分片聚合水位正好接上本 view 代次与检查点 sealed 时合并聚合：view 之后新发布行
    #   （含同位置旧版本）所在日与窗口两端不完整日按可见行补算（每日至多一天的行，耗时同样在内存分桶，整体口径一致），
    #   其余整日每个 owner/工具/日读一行聚合；调用数、成功数、错误码、最近调用、最大值与均值（无损和）精确，
    #   p50/p95 保持 ceil(n/2)/ceil(0.95n) 秩定义取所在对数桶代表值（相对误差不超过 1%，不超过精确最大值）并标记近似。
    #   读取量只随窗口内 owner×工具×日行数增长，与样本数和耗时分布无关；仍受原连接 VM 预算约束，超出即 partial。
    # 函数用途: 由持久化按日聚合得出工具统计记录（分位近似）；无聚合水位或过滤超出聚合键时返回 None。
    def _telemetry_aggregate_rollup(self, connection, view, checkpoint, filters):
        filters = dict(filters or {})
        owner = filters.pop("owner_id", None)
        since, until = filters.pop("since", None), filters.pop("until", None)
        if filters or (owner is not None and type(owner) is not str):
            return None
        mark = connection.execute(
            "SELECT value FROM ori_meta WHERE key=?", ("aggregate:" + view["source_id"],),
        ).fetchone()
        if mark is None:
            return None
        if mark[0] != _json([view["generation"], checkpoint["sealed"]]):
            raise _Issue("aggregate_lag", "partial")
        sid, generation = view["source_id"], view["generation"]
        low = min(view["through"], checkpoint["sealed"])
        start = connection.execute(
            "SELECT MAX(pos) FROM ori_telemetry WHERE sid=? AND generation=? AND pos<?", (sid, generation, low),
        ).fetchone()[0] or 0
        # 记录首尾相接：stop 越过 low 的版本只可能位于 low 前最后一条记录起点之后，按主键区间取回（不走全表计划）。
        recent = connection.execute(
            "SELECT pos,stop,started_at FROM ori_telemetry WHERE sid=? AND generation=? AND pos>=?",
            (sid, generation, start),
        ).fetchall()
        moved = {pos for pos, stop, _started in recent if stop > low}
        exact = {int(started // _UTC_DAY_SECONDS) for pos, _stop, started in recent if pos in moved}
        first = last = None
        if since is not None:
            first = int(since // _UTC_DAY_SECONDS)
            if since % _UTC_DAY_SECONDS:
                exact.add(first)
                first += 1
        if until is not None:
            last = int(until // _UTC_DAY_SECONDS)
            exact.add(last)
            last -= 1
        exact = sorted(day for day in exact if (since is None or (day + 1) * _UTC_DAY_SECONDS > since)
                       and (until is None or day * _UTC_DAY_SECONDS <= until))
        stats = {}
        table, condition, args = self._visible(view)
        for day in exact:
            clause, values = condition + " AND r.started_at>=? AND r.started_at<?", [
                *args, day * _UTC_DAY_SECONDS, (day + 1) * _UTC_DAY_SECONDS]
            for name, bound in (("since", since), ("until", until), ("owner", owner)):
                if bound is not None:
                    clause += {"since": " AND r.started_at>=?", "until": " AND r.started_at<=?",
                               "owner": " AND r.owner_id=?"}[name]
                    values.append(bound)
            for tool, status, code, started, duration in connection.execute(
                f"SELECT r.tool_name,r.status,r.error_code,r.started_at,r.duration_ms FROM {table} r WHERE {clause}",
                values,
            ):
                duration = float(duration)
                item = stats.setdefault(tool, [0, 0, started, {}, duration, [], {}])
                item[0] += 1
                item[1] += status == "ok"
                item[2] = max(item[2], started)
                if code is not None and code != "":
                    item[3][code] = item[3].get(code, 0) + 1
                item[4] = max(item[4], duration)
                item[5].append(duration)
                bucket = _duration_bucket(duration)
                item[6][bucket] = item[6].get(bucket, 0) + 1
        where, values = [], []
        for clause, bound in (("owner_id=?", owner), ("day>=?", first), ("day<=?", last)):
            if bound is not None:
                where.append(clause)
                values.append(bound)
        if exact:
            where.append("day NOT IN (" + ",".join("?" for _day in exact) + ")")
            values.extend(exact)
        predicate = (" WHERE " + " AND ".join(where)) if where else ""
        try:
            for tool, calls, succeeded, last_called, maximum, total, codes, buckets in connection.execute(
                "SELECT tool_name,calls,ok,last_called,max_duration,total,codes,buckets"
                f" FROM ori_telemetry_agg_days{predicate}", values,
            ):
                item = stats.setdefault(tool, [0, 0, last_called, {}, maximum, [], {}])
                item[0] += calls
                item[1] += succeeded
                item[2] = max(item[2], last_called)
                for code, amount in json.loads(codes).items():
                    item[3][code] = item[3].get(code, 0) + amount
                item[4] = max(item[4], maximum)
                item[5].extend(json.loads(total))
                for bucket, amount in json.loads(buckets):
                    item[6][bucket] = item[6].get(bucket, 0) + amount
        except (ValueError, TypeError, AttributeError) as error:
            raise _Issue("corrupt_aggregate") from error
        records = []
        for tool in sorted(stats):
            calls, succeeded, last_called, codes, maximum, parts, buckets = stats[tool]
            ranks = ((calls + 1) // 2, (95 * calls + 99) // 100)
            seen, p50, p95 = 0, None, None
            for bucket, amount in sorted(buckets.items()):
                seen += amount
                if p50 is None and seen >= ranks[0]:
                    p50 = min(_bucket_value(bucket), maximum)
                if p95 is None and seen >= ranks[1]:
                    p95 = min(_bucket_value(bucket), maximum)
            if seen != calls:
                raise _Issue("corrupt_aggregate")
            records.append({
                "tool_name": tool, "calls": calls, "succeeded": succeeded,
                "avg_duration_ms": math.fsum(parts) / calls, "p50_duration_ms": p50,
                "p95_duration_ms": p95, "max_duration_ms": maximum, "last_called_at": last_called,
                "codes": _json(dict(sorted(codes.items()))), "percentiles_approximate": True,
            })
        return records

    # LLM: 有聚合水位时由按日聚合合并（分位取对数桶代表值，percentiles_approximate=True）；无水位或过滤超出聚合键时
    #   回退原逐行查询：样本在 SQLite 中排序，整数秩为 ceil(n/2) 与 ceil(95*n/100)，精确分位（标记 False）。
    # 函数用途: 计算固定完整遥测视图的工具统计，分位是否近似逐工具标明。
    def telemetry_rollup(self, view, *, filters=None):
        checked = None
        try:
            checked, _ = self._validate_view(view)
            if checked['domain'] != 'telemetry':
                raise ValueError('telemetry view required')
            extra, filter_args = self._filters('telemetry', filters)
            with self._reading(checked) as (current, connection, checkpoint):
                if current['captured_status'] != 'complete':
                    raise _Issue(current['reason'], 'partial')
                value = {'schema': 'tool_telemetry_stats.v1', 'total_calls': 0, 'tools': {}}
                if connection is not None:
                    cursor = self._telemetry_aggregate_rollup(connection, current, checkpoint, filters)
                if connection is not None and cursor is None:
                    _table, condition, args = self._visible(current)
                    condition += extra
                    args.extend(filter_args)
                    cursor = connection.execute(
                        f"""WITH samples AS (
                            SELECT r.tool_name,r.duration_ms,r.status,
                                   r.error_code,r.started_at,r.pos
                            FROM ori_telemetry r WHERE {condition}
                        ), ranked AS (
                            SELECT *,ROW_NUMBER() OVER (
                                PARTITION BY tool_name ORDER BY duration_ms,pos
                            ) AS rn,COUNT(*) OVER (PARTITION BY tool_name) AS n
                            FROM samples
                        ), stats AS (
                            SELECT tool_name,COUNT(*) AS calls,
                                SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS succeeded,
                                AVG(duration_ms) AS avg_duration_ms,
                                MAX(CASE WHEN rn=(n+1)/2 THEN duration_ms END) AS p50_duration_ms,
                                MAX(CASE WHEN rn=(95*n+99)/100 THEN duration_ms END) AS p95_duration_ms,
                                MAX(duration_ms) AS max_duration_ms,MAX(started_at) AS last_called_at
                            FROM ranked GROUP BY tool_name
                        ), error_counts AS (
                            SELECT tool_name,error_code,COUNT(*) AS amount FROM samples
                            WHERE error_code<>'' GROUP BY tool_name,error_code
                        ), error_maps AS (
                            SELECT tool_name,json_group_object(error_code,amount) AS codes
                            FROM error_counts GROUP BY tool_name
                        )
                        SELECT stats.*,COALESCE(error_maps.codes,'{{}}') AS codes
                        FROM stats LEFT JOIN error_maps USING(tool_name)
                        ORDER BY stats.tool_name""", args,
                    )
                if connection is not None:
                    size = 0
                    for record in cursor:
                        item = dict(record)
                        name = item.pop('tool_name')
                        item['error_codes'] = json.loads(item.pop('codes'))
                        item['failed'] = item['calls'] - item['succeeded']
                        item['success_rate'] = item['succeeded'] / item['calls']
                        item['percentiles_approximate'] = bool(item.get('percentiles_approximate', False))
                        size += len(_json([name, item]).encode('utf-8'))
                        if size > _OWNER_INDEX_MAX_RESULT_BYTES:
                            raise _Issue('result_byte_budget', 'partial')
                        value['tools'][name] = item
                        value['total_calls'] += item['calls']
                result = {'value': value, 'coverage': self._coverage(
                    current, 'complete', 'source_absent' if connection is None else 'covered',
                )}
            return result
        except (_Issue, OSError, sqlite3.Error, ValueError, TypeError) as error:
            return self._rollup_failure(checked, error)


    # LLM: 审计聚合只接受固定SQL与绑定参数，不开放路径、ATTACH或外部SQL。
    # 函数用途: 计算固定view的审计摘要或有限最近用户列表。
    def audit_rollup(self, view, *, user_id=None, recent_limit=None):
        if recent_limit is not None and (type(recent_limit) is not int or recent_limit < 0):
            raise ValueError('invalid recent-user limit')
        checked = None
        try:
            checked, _ = self._validate_view(view)
            if checked['domain'] != 'audit':
                raise ValueError('audit view required')
            extra, filter_args = self._filters('audit', {'user_id': user_id} if user_id else None)
            with self._reading(checked) as (current, connection, _checkpoint):
                if current['captured_status'] != 'complete':
                    raise _Issue(current['reason'], 'partial')
                value = [] if recent_limit is not None else {
                    'user_id': user_id, 'total_actions': 0, 'by_action': {},
                    'by_status': {}, 'last_action_time': 0,
                }
                if connection is not None:
                    _table, condition, args = self._visible(current)
                    condition += extra
                    args.extend(filter_args)
                    if recent_limit is not None:
                        cursor = connection.execute(
                            f'''SELECT r.user_id,MAX(r.timestamp) AS last_action_time
                            FROM ori_audit r WHERE {condition} GROUP BY r.user_id
                            ORDER BY last_action_time DESC,MIN(r.pos) ASC LIMIT ?''',
                            [*args, recent_limit],
                        )
                    else:
                        cursor = connection.execute(
                            f'''SELECT 'action' AS bucket,r.action AS name,
                            COUNT(*) AS amount,MAX(r.timestamp) AS last_time
                            FROM ori_audit r WHERE {condition} GROUP BY r.action
                            UNION ALL SELECT 'status',r.status,COUNT(*),MAX(r.timestamp)
                            FROM ori_audit r WHERE {condition} GROUP BY r.status''', [*args, *args],
                        )
                    size = 0
                    for record in cursor:
                        row = dict(record)
                        size += len(_json(row).encode('utf-8'))
                        if size > _OWNER_INDEX_MAX_RESULT_BYTES:
                            raise _Issue('result_byte_budget', 'partial')
                        if recent_limit is not None:
                            value.append(row)
                        else:
                            value['by_' + row['bucket']][row['name']] = row['amount']
                            if row['bucket'] == 'action':
                                value['total_actions'] += row['amount']
                            value['last_action_time'] = max(value['last_action_time'], row['last_time'] or 0)
                result = {'value': value, 'coverage': self._coverage(
                    current, 'complete', 'source_absent' if connection is None else 'covered',
                )}
            return result
        except (_Issue, OSError, sqlite3.Error, ValueError, TypeError) as error:
            return self._rollup_failure(checked, error)


__all__ = ['OwnerReadIndex', 'OwnerReadUnavailable', 'require_complete']
