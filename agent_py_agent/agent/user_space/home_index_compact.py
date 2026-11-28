# LLM: 两遍流式与原四索引/key/锁内tail保持唯一；正C只运输原producer同步提交门，W/受限host不能改共享投影或sidecar。
# 模块用途: 按key保留最后原字节，长扫描在门外，canonical与sidecar沿同一原C末门推进，Count0原顺序不变。
"""global_index 只追加索引的**内部按 key 压缩**（纯投影，可重建）。

## 背景

`global_index/{owners,active_tasks,active_runs,active_agents}.jsonl` 是四份**只追加**的
查找投影：权威状态在各自的 owner home 里，这几份文件只是"按 key 取最新一行"的快捷方式
（见 ``home_indexes`` 模块头注释）。题主只增不减，生产上四份合计 0.93 GB，而原先只有手动
``home-index-rebuild --apply`` 才会压缩——那条路要重扫全部 owner 权威文件，实测分钟级，
挂进维护循环太重。

本模块**不读任何权威文件**，只在索引文件内部把"同一个 key 的旧行"丢掉，保留每个 key
最后一次出现的那一行。手动 rebuild 仍是权威修复工具，保持不变。

## 为什么"保留最后一行"不会改变任何查询结果

读取方 ``home_indexes._latest_unique_refs`` 的顺序是：``read_jsonl_objects_report`` 按文件
顺序拿到全部记录 → ``reversed`` → 遇到某 key 第一次出现就取它、之后的同类跳过。也就是
"**文件里最后出现的那个 key 赢**，返回顺序按 key 最后一次出现的先后倒序"。

所以只要压缩时**按原顺序、原字节**只把"不是该 key 最后一行"的行丢掉，读取侧自然会得到
逐条相同的结果和相同的顺序——这是构造保证，不是巧合。

## 两遍流式（内存只与"key 数量"同阶）

第一遍：只按 **LF** 切行扫一遍，记下每个 key 最后一次出现的行号（解析 key 需要 JSON，
但每条解析完立即丢弃，不积攒记录）。
第二遍：再扫一遍，按原顺序写出"行号 ∈ 最后一次出现集合"的那些行，**原字节照抄**、
不重新序列化。

这样峰值内存与文件大小无关（只与 key 数、行号集合有关），而不是把整个前缀读进来再解析成
dict（那正是第一版把 145 MB 文件吃出 952 MB 峰值的原因）。

## 两个必须守住的边界

- **只按 LF 切行。** ``str.splitlines()`` 会在 U+000B/U+000C/U+001C–U+001E/U+0085/U+2028/
  U+2029 处切开，而这些字符可以是合法 JSON 字符串的内容——一整条记录会被静默丢掉。
  仓库规矩见 ``json_io.jsonl_lines``。
- **每个文件用自己的 key_fields。** 四份索引的读取键各不相同（owners 是 owner_id；
  tasks 是 owner_id+task_id；runs 是 owner_id+run_id；agents 是 owner_id+agent_id）。
  用一套统一的 fields 会导致 runs 的两个 task_id 版本被当成两个 key，"旧状态复活"。
"""

from __future__ import annotations

import json
import math
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

try:  # Windows 无 fcntl：分拍暂存不加共享锁，陈旧暂存清扫整体跳过（宁可留文件，不删可能在用的暂存）。
    import fcntl
except ImportError:  # pragma: no cover - 仅 Windows
    fcntl = None


# LLM: 只拒真实W或受限host，不把C角色、路径或callback当管理员许可；公开共享写入口必须在锁/tmp/文件I/O前调用。
# 函数用途: 保持默认Count0原调用，并阻止受限执行器直接改全局索引。
def _require_coordinator_writer():
    from ..common.global_write_guard import require_global_writer
    from ..gateway_parts.multiprocess_global_write import GlobalWriteError
    from ..gateway_parts.multiprocess_mode import current_worker_partition

    if current_worker_partition() is not None:
        raise GlobalWriteError("coordinator_required", "global_index_compact")
    require_global_writer("global_index_compact")


# LLM: 只认原异常类型，不解析error_code或文本；聚合维护不能把真实未结/缺源/拒写吞成io_error或让后续自动重放。
# 函数用途: 原样重抛共享写拒绝和四类执行合同错误，普通单文件失败仍沿原隔离行为。
def _raise_index_contract_error(error):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError
    from ..common.global_write_guard import GlobalWriteInWorkerError
    from ..common.request_execution_ports import (
        RequestExecutionContextUnavailable,
        RequestExecutionOutcomeUncertainError,
    )
    from ..common.tool_write_context import ToolWriteContextUnavailable
    from ..gateway_parts.multiprocess_global_write import GlobalWriteError

    if isinstance(error, (GlobalWriteError, GlobalWriteInWorkerError, RequestExecutionContextUnavailable,
                          RequestExecutionOutcomeUncertainError, ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError)):
        raise error


# LLM: 临时文件写失败必须被清掉，别在索引目录里留垃圾。
# 函数用途: 尽力删除一个临时文件。
def _discard(tmp: Path) -> None:
    try:
        os.unlink(tmp)
    except OSError:
        pass

# LLM: 阈值与冷却都是**内部常量**，不新增用户参数（参数中心正在减量）；量级依据见下方注释。
# 函数用途: 低于这个大小不压缩，避免对小文件白跑一遍 IO。
COMPACT_MIN_BYTES = 64 * 1024 * 1024

# LLM: 冷却按小时算：压缩本身是 O(文件) 的流式扫描，压完文件只剩几 MB，
#   下一次触发靠"大小涨到上次的 2 倍"，所以冷却只是防止极端抖动下频繁重扫。
# 函数用途: 两次压缩之间的最小间隔。
COMPACT_COOLDOWN_SECONDS = 6 * 60 * 60

# LLM: 流式扫描时每这么多行让出一次 GIL，避免连续几秒拖慢请求线程（维护跑在 Gateway 里）。
# 函数用途: 让出执行权的行间隔。
_YIELD_EVERY_LINES_COUNT = 20_000


@dataclass(frozen=True)
class IndexCompactResult:
    """一次压缩的结果（给 tick summary / 诊断用，不泄露正文）。"""

    path: Path
    compacted: bool
    reason: str
    before_bytes: int = 0
    after_bytes: int = 0
    kept_lines: int = 0
    dropped_lines: int = 0
    bad_lines: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "compacted": self.compacted,
            "reason": self.reason,
            "before_bytes": self.before_bytes,
            "after_bytes": self.after_bytes,
            "kept_lines": self.kept_lines,
            "dropped_lines": self.dropped_lines,
            "bad_lines": self.bad_lines,
        }


# LLM: 路径 → (上次压缩后大小, 上次压缩时间)，供下一轮的零扫描判据使用。
#   必须**持久化**：只记进程内的话，Gateway 每次重启后第一次 tick 都会不受冷却限制地压一遍。
#   放在索引同目录的一个小 sidecar 里（派生数据，丢了按"无记录"处理）。
_LAST_COMPACT_BYTES: dict[str, int] = {}
_LAST_COMPACT_AT: dict[str, float] = {}
_LAST_RETIRE_KEY: dict[str, tuple[str, ...]] = {}
# 两份派生缓存成对更新、读取与淘汰；512项容纳近期索引，不随历史owner永久增长。
_MAX_COMPACT_CACHE_ENTRIES = 512
_COMPACT_CACHE_LOCK = threading.RLock()
_SIDECAR_NAME = "compact_state.json"


# LLM: 调用方只交已完整解析的派生事实；同锁维护两份缓存，重记路径移到队尾，最早记录成对淘汰。
# 函数用途: 有界记住一份索引最近的压缩大小和时间。
def _remember_compact_state(key: str, size: int, at: float) -> None:
    with _COMPACT_CACHE_LOCK:
        _LAST_COMPACT_BYTES.pop(key, None)
        _LAST_COMPACT_AT.pop(key, None)
        _LAST_COMPACT_BYTES[key] = size
        _LAST_COMPACT_AT[key] = at
        while len(_LAST_COMPACT_BYTES) > _MAX_COMPACT_CACHE_ENTRIES:
            oldest = next(iter(_LAST_COMPACT_BYTES))
            _LAST_COMPACT_BYTES.pop(oldest)
            _LAST_COMPACT_AT.pop(oldest, None)
            _LAST_RETIRE_KEY.pop(oldest, None)


# LLM: sidecar 与索引同目录；只存路径→大小/时间，不含任何正文。
# 函数用途: 返回某份索引对应的 sidecar 路径。
def _sidecar_path(path: Path) -> Path:
    return path.parent / _SIDECAR_NAME


# LLM: 读失败一律当无记录；两个值全部解析成功后才在原缓存锁内成对保存和淘汰。
# 函数用途: 把持久化的上次压缩状态载入内存。
def load_compact_state(path: str | Path) -> None:
    target = Path(path)
    sidecar = _sidecar_path(target)
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(raw, dict):
        return
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return
    key = str(target)
    record = entries.get(key)
    if not isinstance(record, dict):
        return
    try:
        size = int(record.get("bytes") or 0)
        at = float(record.get("at") or 0.0)
    except (TypeError, ValueError):
        return
    _remember_compact_state(key, size, at)
    cursor = record.get("retire_after", [])
    if isinstance(cursor, list) and all(isinstance(item, str) for item in cursor):
        with _COMPACT_CACHE_LOCK:
            _LAST_RETIRE_KEY[key] = tuple(cursor)


# LLM: sidecar是原派生冷却事实；先拒W/受限host，缓存锁内取成对快照，C提交门与普通OSError尽力语义保持。
# 函数用途: 将当前压缩大小和时间原子保存到原sidecar，不为写失败补新账。
def save_compact_state(path: str | Path) -> None:
    _require_coordinator_writer()
    from ..common.json_io import write_text_file_atomic_unlocked

    target = Path(path)
    sidecar = _sidecar_path(target)
    key = str(target)
    with _COMPACT_CACHE_LOCK:
        if key not in _LAST_COMPACT_BYTES and key not in _LAST_COMPACT_AT:
            return
        record = {"bytes": int(_LAST_COMPACT_BYTES.get(key, 0)), "at": float(_LAST_COMPACT_AT.get(key, 0.0)),
                  "retire_after": list(_LAST_RETIRE_KEY.get(key, ()))}
    entries: dict[str, dict[str, object]] = {}
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
            entries = dict(raw["entries"])
    except (OSError, json.JSONDecodeError):
        entries = {}
    entries[key] = record
    try:
        write_text_file_atomic_unlocked(
            sidecar,
            json.dumps({"schema_version": "index-compact-state.v1", "entries": entries}, ensure_ascii=False),
        )
    except OSError:
        pass


# LLM: 读取键在四份文件里不同，用文件名查表；未知文件按"只用 owner_id"退回，绝不抛。
# 函数用途: 返回某份索引文件的 key_fields。
def key_fields_for(path: Path) -> tuple[str, ...]:
    # LLM: 键定义只有一处权威：home_indexes 的注册表。压缩与写入共用同一份，
    #   免得 spec 改了以后压缩把不同实体的行当成同一个 key 合并掉。
    # 函数用途: 按索引文件名取该文件记录的唯一键字段。
    from .home_indexes import key_fields_for_index_file

    return key_fields_for_index_file(path)


# LLM: 零扫描判据不变；有界缓存缺失时仍读原sidecar，读大小和时间必须取同一锁内快照。
# 函数用途: 判断一份索引文件现在该不该压缩，并给出原因码。
def should_compact(path: str | Path, *, now: float | None = None) -> str:
    target = Path(path)
    key = str(target)
    with _COMPACT_CACHE_LOCK:
        cached = key in _LAST_COMPACT_BYTES or key in _LAST_COMPACT_AT
    if not cached:
        load_compact_state(target)  # 进程内没有记录时，先看 sidecar（重启后也能守冷却）
    try:
        size = target.stat().st_size
    except OSError:
        return "missing"
    if size < COMPACT_MIN_BYTES:
        return "below_min_bytes"
    with _COMPACT_CACHE_LOCK:
        last_bytes = _LAST_COMPACT_BYTES.get(key, 0)
        last_at = _LAST_COMPACT_AT.get(key, 0.0)
    if size < max(COMPACT_MIN_BYTES, 2 * last_bytes):
        return "below_growth_ratio"
    current = float(now if now is not None else time.time())
    if last_at and (current - last_at) < COMPACT_COOLDOWN_SECONDS:
        return "in_cooldown"
    return "due"


# LLM: 第一遍——只按 LF 切行，记下每个 key **最后一次出现**的行号。
#   每条解析完立即丢弃，不积攒记录；内存只与 key 数量同阶。
# 函数用途: 扫一遍前缀，返回 (key→最后行号, 总行数, 坏行数)。
def _scan_last_line_per_key(
    target: Path, prefix_len: int, key_fields: tuple[str, ...]
) -> tuple[dict[tuple[str, ...], int], int, int]:
    last_line_for_key: dict[tuple[str, ...], int] = {}
    line_count = 0
    bad_lines = 0
    with target.open("rb") as handle:
        offset = 0
        line_index = 0
        while offset < prefix_len:
            raw = handle.readline()
            if not raw:
                break
            offset += len(raw)
            line_count += 1
            if line_index and line_index % _YIELD_EVERY_LINES_COUNT == 0:
                time.sleep(0)  # 让出 GIL，别连续几秒占着请求线程
            key = _record_key(raw, key_fields)
            if key is None:
                bad_lines += 1  # 坏行计数上报，不静默
            else:
                last_line_for_key[key] = line_index
            line_index += 1
    return last_line_for_key, line_count, bad_lines


# LLM: 一行原始字节 → key；不是合法 JSON 对象就返回 None（由调用方计数）。
# 函数用途: 解析一行并抽出该文件自己的 key。
def _record_key(raw: bytes, key_fields: tuple[str, ...]) -> tuple[str, ...] | None:
    stripped = raw.rstrip(b"\r\n")
    if not stripped:
        return None
    try:
        record = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    return tuple(str(record.get(field) or "") for field in key_fields)


# LLM: 第二遍——按原顺序把"是某 key 最后一行"的行流式写进临时文件，原字节照抄。
#   刻意逐行 write，不把整份结果攒进内存：否则峰值又回到 O(文件大小)。
# 函数用途: 把保留下来的行写入临时文件，返回写入行数；失败返回 None。
def _write_kept_lines(target: Path, prefix_len: int, keep: set[int], tmp: Path) -> int | None:
    kept = 0
    try:
        with target.open("rb") as src, tmp.open("wb") as dst:
            offset = 0
            line_index = 0
            while offset < prefix_len:
                raw = src.readline()
                if not raw:
                    break
                offset += len(raw)
                if line_index in keep:
                    dst.write(raw)
                    kept += 1
                line_index += 1
                if line_index % _YIELD_EVERY_LINES_COUNT == 0:
                    time.sleep(0)
    except OSError:
        return None
    return kept


# LLM: 压缩期间 `home-index-rebuild --apply` 可能整体换掉文件（inode 变）或截短它；
#   这两种情况下前缀快照已经不可信，必须放弃这次压缩而不是把陈旧内容写回去。
# 函数用途: 核对文件身份没变、长度没变短。
def _still_same_file(target: Path, stat0: object, prefix_len: int) -> bool:
    try:
        stat1 = target.stat()
    except OSError:
        return False
    return (stat1.st_ino == stat0.st_ino and
            stat1.st_dev == getattr(stat0, "st_dev", stat1.st_dev) and stat1.st_size >= prefix_len)


# LLM: 第三遍（很轻）——**在锁内**再核一次身份，然后接上窗口期追加、原子替换。
#   锁外那次核对（compact_index_file 里的 _still_same_file）只能挡住"扫描期间"被换文件；
#   rebuild（home_indexes.py 的 replace_home_index_snapshots，同样在 locked_json_path 里原子替换）
#   恰好能落在「锁外核对通过 → 这里拿到锁」之间，把陈旧前缀盖到 rebuild 的新内容上。
#   所以拿到锁之后必须再核一次，这才是真正关严的那一道。
# 函数用途: 锁内核对身份后接上窗口期新追加的字节并替换目标文件；返回新大小或失败原因。
def _append_tail_and_replace(
    target: Path, tmp: Path, prefix_len: int, stat0: object, *, validate_sources=None
) -> tuple[int | None, str]:
    """把 prefix_len 之后的追加字节接到 tmp 尾部，再原子替换目标文件。"""
    from ..common.json_io import locked_json_path

    try:
        with locked_json_path(target):
            if not _still_same_file(target, stat0, prefix_len):
                return None, "identity_changed"
            if validate_sources is not None and not validate_sources():
                return None, "canonical_changed"
            _copy_tail(target, tmp, prefix_len)
            after_bytes = tmp.stat().st_size
            tmp.replace(target)
    except OSError:
        return None, "io_error"
    return after_bytes, ""


# LLM: 前缀之后的字节必须原样保留（那是压缩窗口期别的进程追加的行）。
# 函数用途: 把源文件 prefix_len 之后的字节分块追加到 tmp 尾部。
def _copy_tail(target: Path, tmp: Path, prefix_len: int) -> None:
    with target.open("rb") as src, tmp.open("ab") as dst:
        src.seek(prefix_len)
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                return
            dst.write(chunk)


# LLM: 原两遍/LF/锁内inode与tail算法不变；长扫描在原C门外，callback仅运输唯一提交leaf而不授写权，拒绝只清本次staging并同对象上抛。
# 函数用途: 压缩一份原索引，沿真实C同步末门提交canonical和sidecar，默认Count0保持原顺序。
def compact_index_file(path: str | Path, *, now: float | None = None, commit_transition=None, retire_stale_keys=False) -> IndexCompactResult:
    _require_coordinator_writer()
    from ..common.json_io import locked_json_path

    target = Path(path)
    if not target.exists():
        return IndexCompactResult(target, False, "missing")
    key_fields = key_fields_for(target)

    # 锁内记下当前字节长度与 inode 身份，然后放锁做重活。
    with locked_json_path(target):
        stat0 = target.stat()
        prefix_len = stat0.st_size

    last_line_for_key, line_count, bad_lines = _scan_last_line_per_key(target, prefix_len, key_fields)

    retired, next_cursor = {}, ()
    if retire_stale_keys:
        from .home_index_retirement import retirement_candidates
        with _COMPACT_CACHE_LOCK:
            cursor = _LAST_RETIRE_KEY.get(str(target), ())
        retired, next_cursor = retirement_candidates(target, prefix_len, last_line_for_key,
            now=float(now if now is not None else time.time()), after=cursor)
    tmp = target.with_name(f"{target.name}.{uuid4().hex}.compact")
    kept = _write_kept_lines(target, prefix_len, set(last_line_for_key.values()) - retired.keys(), tmp)
    if kept is None:
        _discard(tmp)
        return IndexCompactResult(target, False, "io_error", before_bytes=prefix_len, bad_lines=bad_lines)

    if not _still_same_file(target, stat0, prefix_len):
        _discard(tmp)
        return IndexCompactResult(target, False, "identity_changed", before_bytes=prefix_len, bad_lines=bad_lines)

    # 锁内会再核一次身份：rebuild 换文件能落在"上面那次核对通过 → 这里拿到锁"之间。
    # LLM: 同一原producer末门只调用该同步leaf；不保存或运行另一个Context，不把callback视为可重放许可。
    # 函数用途: 在长扫描完成后提交原尾部、替换及冷却记录。
    def operation():
        if retire_stale_keys:
            from .home_index_retirement import sources_still_missing
            return _commit_compacted_file(target, tmp, (prefix_len, stat0), now,
                validate_sources=lambda: sources_still_missing(target, retired.values()), retire_after=next_cursor)
        return _commit_compacted_file(target, tmp, (prefix_len, stat0), now)

    try:
        after_bytes, failure = operation() if commit_transition is None else commit_transition(operation)
    except BaseException:
        _discard(tmp)
        raise
    if after_bytes is None:
        _discard(tmp)
        return IndexCompactResult(target, False, failure, before_bytes=prefix_len, bad_lines=bad_lines)

    dropped = line_count - kept - bad_lines

    return IndexCompactResult(
        target,
        compacted=True,
        reason="compacted",
        before_bytes=prefix_len,
        after_bytes=after_bytes,
        kept_lines=kept,
        dropped_lines=max(0, dropped),
        bad_lines=bad_lines,
    )


# LLM: 原锁内inode/tail/rename及C末门不改；缓存成对更新到sidecar保存期间不允许被其它路径淘汰。
# 函数用途: 完成一次短提交，保留main原Count0写入顺序和派生冷却语义。
def _commit_compacted_file(target, tmp, source, now, *, validate_sources=None, retire_after=None):
    prefix_len, stat0 = source
    options = {} if validate_sources is None else {'validate_sources': validate_sources}
    after_bytes, failure = _append_tail_and_replace(target, tmp, prefix_len, stat0, **options)
    if after_bytes is not None:
        current = float(now if now is not None else time.time())
        with _COMPACT_CACHE_LOCK:
            _remember_compact_state(str(target), after_bytes, current)
            if retire_after is not None:
                _LAST_RETIRE_KEY[str(target)] = retire_after
            save_compact_state(target)
    return after_bytes, failure


# LLM: 共享入口先拒受限执行器；原should_compact只负责大小/增长/冷却，不能成为写许可，真实typed不改成IO失败。
# 函数用途: 对原到期索引透传同一次C提交门，普通OSError仍返回原结构化结果。
def compact_index_if_due(path: str | Path, *, now: float | None = None, commit_transition=None) -> IndexCompactResult:
    _require_coordinator_writer()
    reason = should_compact(path, now=now)
    if reason != "due":
        return IndexCompactResult(Path(path), False, reason)
    try:
        options = {} if commit_transition is None else {"commit_transition": commit_transition}
        return compact_index_file(path, now=now, **options)
    except OSError:
        return IndexCompactResult(Path(path), False, "io_error")


# LLM: 原四索引顺序/逐文件IO隔离保持；共享拒门在聚合catch前，五类实际合同及受限host拒绝原样上抛，不能当派生IO失败洗掉责任。
# 函数用途: 按原阈值和冷却处理四份共享索引，透传真实C同步提交来源。
def compact_global_indexes_if_due(home: object, *, now: float | None = None, commit_transition=None) -> list[IndexCompactResult]:
    _require_coordinator_writer()
    results: list[IndexCompactResult] = []
    for attr in (
        "global_index_owners_jsonl",
        "global_index_active_tasks_jsonl",
        "global_index_active_runs_jsonl",
        "global_index_active_agents_jsonl",
    ):
        target = getattr(home, attr, None)
        if target is None:
            continue
        try:
            # 分拍通道可能长期不再开新 token；周期到期检查时也按锁与年龄双门清一次被遗弃的分拍暂存。
            _sweep_stale_stages(Path(target), now=now)
            options = {} if commit_transition is None else {"commit_transition": commit_transition}
            # 低于字节阈值也按六小时原冷却推进退役游标，历史唯一key不能永久躲过维护。
            load_compact_state(target)
            with _COMPACT_CACHE_LOCK:
                last_at = _LAST_COMPACT_AT.get(str(target), 0.0)
            current = float(now if now is not None else time.time())
            if not last_at or current - last_at >= COMPACT_COOLDOWN_SECONDS:
                results.append(compact_index_file(target, now=now, retire_stale_keys=True, **options))
            else:
                results.append(compact_index_if_due(target, now=now, **options))
        except Exception as error:
            _raise_index_contract_error(error)
            results.append(IndexCompactResult(Path(target), False, "io_error"))
    return results


__all__ = [
    "COMPACT_COOLDOWN_SECONDS",
    "COMPACT_MIN_BYTES",
    "IndexCompactResult",
    "compact_index_file",
    "compact_index_if_due",
    "compact_global_indexes_if_due",
    "key_fields_for",
    "load_compact_state",
    "save_compact_state",
    "should_compact",
]


# 分拍压缩暂存文件名后缀（同一游标 token 的一组文件）：staging 库、输出、SQLite DELETE 日志、在用锁文件。
#   锁另用独立文件：macOS 上 flock 与 SQLite 的 fcntl 锁互斥，直接锁 staging 会让本拍自己写库报 database is locked。
_STAGE_SUFFIXES = (".stage.sqlite3", ".stage.jsonl", ".stage.sqlite3-journal", ".stage.lock")


# LLM: 分拍暂存跨拍续用，游标 token 被调度器丢弃（新 token 首拍未落游标即抛错、整轮重开、进程重启）后再无人引用，
#   旧实现从不回收（60-TUI 2026-11-27 漂下 6 个共约 387 MB 的 .active_*.stage.sqlite3）。在用判据是本拍对该组
#   .stage.lock 持有的 flock 共享锁：清扫必须先非阻塞拿到排他锁并核对锁路径仍是同一 inode，拿不到即视为在用、
#   跳过；再叠加"整组最新 mtime 早于一个压缩冷却期"的年龄门，避免多 owner 各自游标交替推进时互删对方暂存（每拍都会
#   touch 自己的 staging）。删掉的若其实仍有游标引用，下一拍走原 compaction_staging_missing_restart_scan 重扫。
# 函数用途: 删除目标索引旁已被遗弃的分拍压缩暂存组，返回删除的组数；不跟随符号链接，任何观察错误都保守跳过。
def _sweep_stale_stages(target: Path, *, keep_token: str = "", now: float | None = None) -> int:
    if fcntl is None:
        return 0
    prefix = "." + target.name + "."
    cutoff = (time.time() if now is None else float(now)) - COMPACT_COOLDOWN_SECONDS
    newest: dict[str, float] = {}
    try:
        with os.scandir(target.parent) as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                token = next((entry.name[len(prefix):-len(suffix)] for suffix in _STAGE_SUFFIXES
                              if entry.name.endswith(suffix)), "")
                if (len(token) != 32 or token == keep_token
                        or any(ch not in "0123456789abcdef" for ch in token)):
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    newest[token] = math.inf  # 组里有符号链接/特殊文件：整组不碰
                    continue
                # 锁文件 mtime 只是建出时刻，不随每拍刷新；在用证据看被 touch 的 staging 与输出。
                seen = 0.0 if entry.name.endswith(_STAGE_SUFFIXES[3]) else info.st_mtime
                newest[token] = max(newest.get(token, 0.0), seen)
    except OSError:
        return 0
    removed = 0
    for token, mtime in newest.items():
        if mtime <= cutoff and _retire_stage_group(target, prefix + token, cutoff):
            removed += 1
    return removed


# LLM: 锁文件不存在时清扫者自己以 O_CREAT 建出再锁：与并发开拍的同一路径互斥，旧版本漂下的无锁孤儿也能收。
#   排他锁拿到后再核锁路径 inode 与 staging 年龄（扫描到加锁之间可能刚有一拍用过）；锁文件最后删。
# 函数用途: 在确认没有任何一拍持有该组时删除整组暂存。
def _retire_stage_group(target: Path, stem: str, cutoff: float) -> bool:
    lock = target.with_name(stem + _STAGE_SUFFIXES[3])
    staging = target.with_name(stem + _STAGE_SUFFIXES[0])
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held, current = os.fstat(fd), os.stat(lock, follow_symlinks=False)
        except OSError:
            return False  # 拿不到锁，或锁路径在 open 与 stat 之间被删/被换：不持有该组的活锁，不删
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            return False
        try:
            if staging.stat(follow_symlinks=False).st_mtime > cutoff:
                return False
        except FileNotFoundError:
            pass  # staging 已不在：输出/日志不可能再被续写
        except OSError:
            return False
        for suffix in _STAGE_SUFFIXES:
            _discard(target.with_name(stem + suffix))
        return True
    finally:
        os.close(fd)


# LLM: 本拍对 .stage.lock 持共享锁直到拍末，清扫者因此删不掉正在用的组；续拍不建 staging，staging 已被删时
#   返回 None 让调用方按原"暂存缺失"重扫，绝不在空库上按旧偏移续扫（那会拼出缺行输出并替换权威索引）。
#   锁路径若已换 inode（清扫者刚删完），本拍同样按缺失处理。无 flock 的平台（Windows）锁文件保护不了任何东西，
#   陈旧清扫也整体跳过；在那里打开它反而让收尾删不掉（非共享删除），每个 token 永久漂一个，故不建锁文件，
#   只建/touch staging，返回 -1（不是 FD，调用方不关闭）。
# 函数用途: 锁住本拍要用的暂存组并 touch staging 作为在用证据；不可用时返回 None。
def _hold_stage(lock: Path, staging: Path, *, create: bool) -> int | None:
    nofollow = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if fcntl is None:
        if create:
            os.close(os.open(staging, os.O_RDWR | os.O_CREAT | nofollow, 0o600))
        try:
            os.utime(staging)
        except FileNotFoundError:
            return None
        return -1
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        held, current = os.fstat(fd), os.stat(lock, follow_symlinks=False)
        if (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino):
            if create:
                os.close(os.open(staging, os.O_RDWR | os.O_CREAT | nofollow, 0o600))
            if staging.exists():
                os.utime(staging)
                return fd
            _discard(lock)  # 锁仍是本拍建/持的同一 inode，组已被收掉，顺手不留空锁文件
    except FileNotFoundError:
        pass
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


class _CompactIndexPageSourceIdentity:
    def __init__(self, generation):
        self.st_dev, self.st_ino, self.st_size, self.st_mtime_ns = generation


def compact_index_page(target: Path, *, cursor: dict, budget, commit_transition=None) -> dict:
    """分拍物理压缩；SQLite 仅保存可丢弃的扫描暂存，原 JSONL 始终是权威。"""
    import sqlite3
    from contextlib import closing

    from ..io.sqlite_pool import open_budgeted_sqlite
    from .home_indexes import key_fields_for_index_file

    _require_coordinator_writer()
    target = Path(target)
    state = dict(cursor)
    receipt = dict(cursor=state, complete=False, items=0, bytes=0)
    if budget.exhausted():
        return receipt
    try:
        stat0 = target.stat(follow_symlinks=False)
    except FileNotFoundError:
        return dict(cursor={}, complete=True, items=0, bytes=0)
    generation = [stat0.st_dev, stat0.st_ino, stat0.st_size, stat0.st_mtime_ns]
    token = state.get('token')
    if token is None:
        token = uuid4().hex
        state = dict(token=token, generation=generation, phase='scan', offset=0, written=-1)
        receipt['cursor'] = state
    if (not isinstance(token, str) or len(token) != 32
            or any(ch not in '0123456789abcdef' for ch in token)):
        return dict(cursor={}, complete=False, items=0, bytes=0,
                    errors=[{'code': 'INVALID_COMPACT_CURSOR'}])
    staging = target.with_name('.' + target.name + '.' + token + '.stage.sqlite3')
    output = target.with_name('.' + target.name + '.' + token + '.stage.jsonl')
    if staging.is_symlink() or output.is_symlink():
        return dict(cursor={}, complete=False, items=0, bytes=0,
                    errors=[{'code': 'INDEX_COMPACTION_UNSAFE_STAGING_PATH'}])
    original = state.get('generation', [])
    # 文件替换/截断时丢弃暂存；同 inode 的追加允许留到原锁内拼接。
    if (len(original) != 4 or generation[:2] != original[:2]
            or generation[2] < original[2]
            or (generation[2] == original[2] and generation[3] != original[3])):
        _discard(staging)
        _discard(output)
        return dict(cursor={}, complete=False, items=0, bytes=0,
                    skipped={'source_generation_changed': 1},
                    deferred_reason='compaction_source_generation_changed_restart_scan')
    if cursor and not staging.exists():
        # 没有 staging 的输出永远续不上，一并删掉，不再漂在索引目录。
        _discard(output)
        return dict(cursor={}, complete=False, items=0, bytes=0,
                    deferred_reason='compaction_staging_missing_restart_scan')
    fresh = token != cursor.get('token')
    if fresh:
        # 新 token 开扫前顺带清掉同一索引旁已被遗弃的暂存组（有锁与年龄双门，见 _sweep_stale_stages）。
        _sweep_stale_stages(target, keep_token=token)
    # 暂存只持派生行，0600；数据库连接和源句柄每拍关闭。续拍不再新建 staging，被删/被换即按缺失重扫。
    stem = '.' + target.name + '.' + token
    held = _hold_stage(target.with_name(stem + _STAGE_SUFFIXES[3]), staging, create=fresh)
    if held is None:
        _discard(output)
        return dict(cursor={}, complete=False, items=0, bytes=0,
                    deferred_reason='compaction_staging_missing_restart_scan')
    abandon = fresh
    try:
        result = _compact_index_page_held(target, staging, output, state, receipt, original, budget,
                                          commit_transition, closing, open_budgeted_sqlite, key_fields_for_index_file)
        # 回执不再带本 token（完成或本拍放弃）时整组暂存连同锁文件一起收尾。
        abandon = result['cursor'].get('token') != token
        return result
    finally:
        # 新 token 的首拍没交回回执时调度器不会记住该 token，暂存立刻成为孤儿，必须当场删；
        #   续拍出错时调度器保留旧游标重试，暂存留给下一拍续用。
        if abandon:
            for suffix in _STAGE_SUFFIXES:
                _discard(target.with_name(stem + suffix))
        if held >= 0:  # 无 flock 平台没有锁 FD（-1），没有可关的句柄
            os.close(held)


# LLM: compact_index_page 持有 staging 共享锁后的原分拍主体（逐字未改语义）：扫描、写出与提交三阶段。
# 函数用途: 在已锁定的暂存上推进一拍分拍压缩并返回回执。
def _compact_index_page_held(target, staging, output, state, receipt, original, budget, commit_transition,
                             closing, open_budgeted_sqlite, key_fields_for_index_file):
    with closing(open_budgeted_sqlite(staging)) as conn:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('CREATE TABLE IF NOT EXISTS kept (key TEXT PRIMARY KEY, offset INTEGER NOT NULL, raw BLOB NOT NULL)')
        conn.execute('CREATE INDEX IF NOT EXISTS kept_offset ON kept(offset)')
        if state['phase'] == 'scan':
            with target.open('rb') as source:
                source.seek(state['offset'])
                while source.tell() < original[2] and not budget.exhausted(receipt['items'], receipt['bytes']):
                    remaining = budget.max_bytes - receipt['bytes'] if budget.max_bytes is not None else 8388608
                    offset = source.tell()
                    raw = source.readline(max(1, min(remaining, original[2] - offset)))
                    receipt['bytes'] += len(raw)
                    if not raw.endswith(b'\n'):
                        conn.rollback()
                        receipt['errors'] = [{'code': 'INDEX_COMPACT_ROW_EXCEEDS_SLICE_OR_INCOMPLETE'}]
                        return receipt
                    key = _record_key(raw, key_fields_for_index_file(target))
                    # 坏行原字节保留，不以未知数据授权删除。
                    encoded = json.dumps(key) if key is not None and all(key) else 'bad:' + str(offset)
                    conn.execute('INSERT INTO kept VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET offset=excluded.offset,raw=excluded.raw',
                                 (encoded, offset, raw))
                    state['offset'] = source.tell()
                    receipt['items'] += 1
            conn.commit()
            if state['offset'] >= original[2]:
                state['phase'] = 'write'
            return receipt
        if state['phase'] == 'write':
            if not output.exists():
                state.update(written=-1, output_bytes=0)
            fd = os.open(output, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            # 每拍先恢复已确认长度；崩溃留下的未提交输出尾部不重复拼入。
            with output.open('r+b') as sink:
                sink.truncate(int(state.get('output_bytes', 0)))
                sink.seek(0, os.SEEK_END)
                while not budget.exhausted(receipt['items'], receipt['bytes']):
                    row = conn.execute('SELECT offset,raw FROM kept WHERE offset>? ORDER BY offset LIMIT 1',
                                       (state['written'],)).fetchone()
                    if row is None:
                        state['phase'] = 'commit'
                        break
                    offset, raw = row
                    if budget.max_bytes is not None and receipt['bytes'] + len(raw) > budget.max_bytes:
                        break
                    sink.write(raw)
                    receipt['items'] += 1
                    receipt['bytes'] += len(raw)
                    state['written'] = offset
                    state['output_bytes'] = sink.tell()
            return receipt
    if state['phase'] == 'commit':
        if int(state.get('output_bytes', 0)) == original[2]:
            # 所有原始行都被原字节保留时无需替换同字节文件；多owner共用全局源，
            # 空压缩若也换inode，会反复使其它owner的有界续点失效。
            _discard(staging)
            _discard(output)
            return dict(cursor={}, complete=True, items=0, bytes=0)
        remaining = budget.max_bytes if budget.max_bytes is not None else 8388608
        current = target.stat(follow_symlinks=False)
        if current.st_size - original[2] > remaining:
            state.update(phase='scan', offset=original[2], written=-1, output_bytes=0,
                         generation=[current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns])
            return receipt
        # 原函数在索引锁内核 inode、保留扫描窗口之后追加的完整尾部。
        source_identity = _CompactIndexPageSourceIdentity(original)

        def operation():
            return _append_tail_and_replace(
                target, output, original[2], source_identity,
                validate_sources=lambda: target.stat().st_size - original[2] <= remaining,
            )
        value, reason = commit_transition(operation) if commit_transition else operation()
        if value is None:
            receipt['errors'] = [{'code': 'INDEX_COMPACTION_' + reason.upper()}]
            return receipt
        _discard(staging)
        return dict(cursor={}, complete=True, items=0, bytes=max(0, value - int(state.get('output_bytes', 0))))
    return receipt
