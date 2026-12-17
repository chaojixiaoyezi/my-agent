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


# LLM: 只认原异常类型，不解析error_code或文本；聚合维护不能把真实未结/缺源/拒写吞成io_error或让后续自动重放。
# 函数用途: 原样重抛共享写拒绝和四类执行合同错误，普通单文件失败仍沿原隔离行为。
def _raise_index_contract_error(error):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError
    from ..common.owner_write_errors import ToolWriteContextUnavailable

    if isinstance(error, (
                          ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError)):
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
def compact_index_file(path: str | Path, *, now: float | None = None, commit_transition=None, retire_stale_keys=False) -> IndexCompactResult:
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
    "run_global_index_compaction_slice",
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
    return _sweep_stale_stage_groups((target,), keep={target.name: keep_token}, now=now)


# LLM: 同一目录下几份索引共用一次 scandir：目录项按各自前缀归到 (索引, token) 组，再逐组走原锁+年龄双门；
#   单文件入口 _sweep_stale_stages 是只有一份前缀的特例，判据与原实现逐条相同。keep 按索引文件名给出各自不清的 token。
# 函数用途: 删除同目录几份索引旁已被遗弃的分拍压缩暂存组，返回删除的组数；不跟随符号链接，任何观察错误都保守跳过。
def _sweep_stale_stage_groups(targets: tuple[Path, ...], *, keep: dict | None = None, now: float | None = None) -> int:
    if fcntl is None or not targets:
        return 0
    keep = keep or {}
    prefixes = tuple(("." + target.name + ".", target) for target in targets)
    cutoff = (time.time() if now is None else float(now)) - COMPACT_COOLDOWN_SECONDS
    newest: dict[tuple[Path, str], float] = {}
    try:
        with os.scandir(targets[0].parent) as entries:
            for entry in entries:
                for prefix, target in prefixes:
                    if not entry.name.startswith(prefix):
                        continue
                    token = next((entry.name[len(prefix):-len(suffix)] for suffix in _STAGE_SUFFIXES
                                  if entry.name.endswith(suffix)), "")
                    if (len(token) != 32 or token == keep.get(target.name, "")
                            or any(ch not in "0123456789abcdef" for ch in token)):
                        break
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        newest[(target, token)] = math.inf  # 组里有符号链接/特殊文件：整组不碰
                        break
                    # 锁文件 mtime 只是建出时刻，不随每拍刷新；在用证据看被 touch 的 staging 与输出。
                    seen = 0.0 if entry.name.endswith(_STAGE_SUFFIXES[3]) else info.st_mtime
                    newest[(target, token)] = max(newest.get((target, token), 0.0), seen)
                    break
    except OSError:
        return 0
    removed = 0
    for (target, token), mtime in newest.items():
        if mtime <= cutoff and _retire_stage_group(target, "." + target.name + "." + token, cutoff):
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


# LLM: 新 token 的源快照在所有写者共用的追加锁内取：锁外 stat 可能正落在别的写者追加到一半时。快照末端只取到最后一个 LF：
#   崩溃留下的撕裂残尾会被下一个写者封口（补 LF 或截回末个 LF，见 json_io.seal_private_jsonl_tail_unlocked），
#   这段字节不稳定，不能算进锁外扫描的前缀，只能在提交阶段的锁内原样接上。锁内只做 stat 与有界倒读，持锁极短。
# 函数用途: 在共享追加锁内记下源文件身份与完整行前缀长度，作为分拍压缩的源代次；文件不存在返回 None。
def _complete_lines_generation(target: Path) -> list[int] | None:
    from ..common.json_io import complete_jsonl_end, locked_json_path

    with locked_json_path(target):
        try:
            info = target.stat(follow_symlinks=False)
        except FileNotFoundError:
            return None
        end = info.st_size
        if end:
            with target.open('rb') as source:
                end = complete_jsonl_end(source, end)
    return [info.st_dev, info.st_ino, end, info.st_mtime_ns]


# LLM: 游标 token 只属于持有该游标的唯一推进者；同组四个文件（含 .stage.lock 与 SQLite 日志）必须一起收，
#   只删 staging/输出会把锁文件和日志永久漂在索引目录。token 不合法时不拼路径、不删任何东西。
# 函数用途: 删除某个合法游标 token 的整组分拍暂存文件。
def _discard_stage_group(target: Path, token) -> None:
    if (not isinstance(token, str) or len(token) != 32
            or any(ch not in '0123456789abcdef' for ch in token)):
        return
    stem = '.' + target.name + '.' + token
    for suffix in _STAGE_SUFFIXES:
        _discard(target.with_name(stem + suffix))


def compact_index_page(target: Path, *, cursor: dict, budget, commit_transition=None) -> dict:
    """分拍物理压缩；SQLite 仅保存可丢弃的扫描暂存，原 JSONL 始终是权威。"""
    from contextlib import closing

    from ..io.sqlite_pool import open_budgeted_sqlite
    from .home_indexes import key_fields_for_index_file

    target = Path(target)
    state = dict(cursor)
    receipt = dict(cursor=state, complete=False, items=0, bytes=0)
    if budget.exhausted():
        return receipt
    token = state.get('token')
    if token is None:
        generation = _complete_lines_generation(target)
        if generation is None:
            return dict(cursor={}, complete=True, items=0, bytes=0)
        token = uuid4().hex
        state = dict(token=token, generation=generation, phase='scan', offset=0, written=-1)
        receipt['cursor'] = state
    else:
        try:
            stat0 = target.stat(follow_symlinks=False)
        except FileNotFoundError:
            _discard_stage_group(target, token)
            return dict(cursor={}, complete=True, items=0, bytes=0)
        generation = [stat0.st_dev, stat0.st_ino, stat0.st_size, stat0.st_mtime_ns]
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
    # 文件替换/截断时丢弃暂存；同 inode 的追加允许留到提交阶段续接。
    if (len(original) != 4 or generation[:2] != original[:2]
            or generation[2] < original[2]
            or (generation[2] == original[2] and generation[3] != original[3])):
        _discard_stage_group(target, token)
        return dict(cursor={}, complete=False, items=0, bytes=0,
                    skipped={'source_generation_changed': 1},
                    deferred_reason='compaction_source_generation_changed_restart_scan')
    if cursor and not staging.exists():
        # 没有 staging 的输出永远续不上，连同锁文件和日志一并删掉，不再漂在索引目录。
        _discard_stage_group(target, token)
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
        _discard_stage_group(target, token)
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


# LLM: compact_index_page 持有 staging 共享锁后的分拍主体：扫描、写出与提交三阶段。每页至少推进一个单位，预算在本页
#   已推进后才生效（时间片在首行前耗尽不能让同一游标原样返回）。提交阶段不再打开 SQLite。
# 函数用途: 在已锁定的暂存上推进一拍分拍压缩并返回回执。
def _compact_index_page_held(target, staging, output, state, receipt, original, budget, commit_transition,
                             closing, open_budgeted_sqlite, key_fields_for_index_file):
    if state['phase'] == 'commit':
        return _commit_compacted_page(target, staging, output, state, receipt, original, budget, commit_transition)
    with closing(open_budgeted_sqlite(staging)) as conn:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('CREATE TABLE IF NOT EXISTS kept (key TEXT PRIMARY KEY, offset INTEGER NOT NULL, raw BLOB NOT NULL)')
        conn.execute('CREATE INDEX IF NOT EXISTS kept_offset ON kept(offset)')
        if state['phase'] == 'scan':
            key_fields = key_fields_for_index_file(target)
            with target.open('rb') as source:
                source.seek(state['offset'])
                while source.tell() < original[2]:
                    if receipt['items'] and budget.exhausted(receipt['items'], receipt['bytes']):
                        break
                    remaining = budget.max_bytes - receipt['bytes'] if budget.max_bytes is not None else 8388608
                    offset = source.tell()
                    raw = source.readline(max(1, min(remaining, original[2] - offset)))
                    if not raw.endswith(b'\n'):
                        # 本页余量放不下下一整行：已扫的行照常提交，下一页从这一行开头续扫。旧实现在这里回滚本页写入，
                        #   游标却保留已前进的偏移，整页的行从暂存里消失、提交后从索引里丢失。只有整页预算都放不下的首行才报错。
                        if receipt['items']:
                            break
                        receipt['errors'] = [{'code': 'INDEX_COMPACT_ROW_EXCEEDS_SLICE_OR_INCOMPLETE'}]
                        return receipt
                    receipt['bytes'] += len(raw)
                    key = _record_key(raw, key_fields)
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
            if not _output_covers(output, int(state.get('output_bytes', 0))):
                state.update(written=-1, output_bytes=0)
            fd = os.open(output, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            # 每拍先恢复已确认长度（只截短、不补零）；崩溃留下的未提交输出尾部不重复拼入。
            with output.open('r+b') as sink:
                sink.truncate(int(state.get('output_bytes', 0)))
                sink.seek(0, os.SEEK_END)
                # 一条语句按 offset 顺序惰性逐行步进，不再每写一行单独执行一次 LIMIT 1 查询。
                rows = conn.execute('SELECT offset,raw FROM kept WHERE offset>? ORDER BY offset', (state['written'],))
                for offset, raw in rows:
                    if receipt['items'] and (budget.exhausted(receipt['items'], receipt['bytes'])
                                             or (budget.max_bytes is not None
                                                 and receipt['bytes'] + len(raw) > budget.max_bytes)):
                        break
                    sink.write(raw)
                    receipt['items'] += 1
                    receipt['bytes'] += len(raw)
                    state['written'] = offset
                    state['output_bytes'] = sink.tell()
                else:
                    state['phase'] = 'commit'
                # 游标随回执发布之前本页输出先落盘：已确认长度只会落后、不会超前于暂存的耐久内容。
                sink.flush()
                os.fsync(sink.fileno())
            return receipt
    return receipt


# LLM: 已确认长度之后的未确认尾部可以截掉；暂存比已确认长度短（崩溃丢了已确认的页）时前缀已不可信，绝不能 truncate
#   补零续用，只能由可信的暂存库从头重写。只 stat 不读正文，不在共享追加锁内做整文件校验。
# 函数用途: 判断暂存输出是否仍覆盖已确认长度；输出缺失视为不覆盖。
def _output_covers(output: Path, confirmed: int) -> bool:
    try:
        return os.stat(output, follow_symlinks=False).st_size >= confirmed
    except FileNotFoundError:
        return False


# LLM: 提交阶段发现源已被替换或截短到已接位置之前：本轮作废，游标清空让调用方从新快照重扫（整组暂存由 compact_index_page 收尾）。
# 函数用途: 生成"源代次已变、重扫"的分拍回执。
def _restart_compaction(receipt: dict) -> dict:
    return dict(cursor={}, complete=False, items=receipt['items'], bytes=receipt['bytes'],
                skipped={'source_generation_changed': 1},
                deferred_reason='compaction_source_generation_changed_restart_scan')


# LLM: 锁外续接只接到最后一个 LF：LF 之前的字节只会被追加、不会被改写；撕裂残尾可能被写者封口截回，只能在锁内接。
#   句柄身份与长度在读之前核对；短读（封口截掉了 LF 之后的残尾）只接已读到的完整行，不算源变化。
# 函数用途: 把源文件 [tail, tail+size) 中到最后一个 LF 为止的字节原样写到输出的已确认末尾；源身份不符返回 None。
def _append_complete_lines(target: Path, output: Path, identity, tail: int, confirmed: int, size: int) -> int | None:
    with target.open('rb') as source:
        held = os.fstat(source.fileno())
        if (held.st_dev, held.st_ino) != (identity.st_dev, identity.st_ino) or held.st_size < tail:
            return None
        source.seek(tail)
        chunk = source.read(size)
    cut = chunk.rfind(b'\n') + 1
    if cut:
        with output.open('r+b') as sink:
            sink.seek(confirmed)
            sink.write(memoryview(chunk)[:cut])
            # 推进后的 tail/output_bytes 随回执发布之前先落盘，与写出阶段同一耐久边界。
            sink.flush()
            os.fsync(sink.fileno())
    return cut


# LLM: 写出阶段结束后，输出 = 快照前缀按 key 保留的行（原字节、原顺序）。提交不再因窗口期追加超过一片就整轮重扫并重写输出
#   （持续追加下永不收敛）：锁外按片把快照之后追加的完整行原字节接到输出末尾，每片核对路径与句柄仍是同一 inode、长度不小于
#   已接位置；剩余尾差不超过一片（且在本页余量内）才进所有写者共用的 locked_json_path(target)，锁内再核身份、只接最后的尾差
#   并原子替换（_append_tail_and_replace）。锁内尾差超过一片说明拿锁前出现突发追加，放锁回到锁外续接。
#   追加速率低于每页一片即收敛；共享追加锁每次至多覆盖一片字节。游标记 tail（已接到的源偏移）与 output_bytes。
# 函数用途: 推进一页提交阶段：锁外有界追平尾部，锁内接最后尾差并替换目标文件。
def _commit_compacted_page(target, staging, output, state, receipt, original, budget, commit_transition):
    from .storage_lanes import STORAGE_LANE_SLICE_BYTES

    confirmed = int(state.get('output_bytes', 0))
    if 'tail' not in state and confirmed == original[2]:
        # 所有原始行都被原字节保留时无需替换同字节文件；空压缩若也换inode，会让各owner在途的有界续点白白失效。
        _discard(staging)
        _discard(output)
        return dict(cursor={}, complete=True, items=0, bytes=0)
    if not _output_covers(output, confirmed):
        # 暂存输出短于已确认长度：退回写出阶段由暂存库重新生成前缀，源偏移与输出偏移一起回退，源与目标都不动。
        state.pop('tail', None)
        state.update(phase='write', written=-1, output_bytes=0)
        return receipt
    slice_bytes = budget.max_bytes if budget.max_bytes is not None else STORAGE_LANE_SLICE_BYTES
    identity = _CompactIndexPageSourceIdentity(original)
    tail = int(state.get('tail', original[2]))
    # 每页先恢复已确认长度（只截短、不补零）；上一页失败或崩溃留下的未确认输出尾部不重复拼入。
    with output.open('r+b') as sink:
        sink.truncate(confirmed)
    while True:
        try:
            current = target.stat(follow_symlinks=False)
        except FileNotFoundError:
            return _restart_compaction(receipt)
        if [current.st_dev, current.st_ino] != list(original[:2]) or current.st_size < tail:
            return _restart_compaction(receipt)
        pending = current.st_size - tail
        room = budget.max_bytes - receipt['bytes'] if budget.max_bytes is not None else slice_bytes
        if pending <= min(slice_bytes, room):
            start = tail

            def operation():
                return _append_tail_and_replace(target, output, start, identity,
                                                validate_sources=lambda: target.stat().st_size - start <= slice_bytes)
            value, reason = commit_transition(operation) if commit_transition else operation()
            if value is not None:
                _discard(staging)
                return dict(cursor={}, complete=True, items=receipt['items'],
                            bytes=receipt['bytes'] + max(0, value - confirmed), freed_bytes=max(0, tail - confirmed))
            if reason == 'identity_changed':
                return _restart_compaction(receipt)
            if reason != 'canonical_changed':
                receipt['errors'] = [{'code': 'INDEX_COMPACTION_' + reason.upper()}]
                return receipt
            # 分拍提交只挂尾差校验，canonical_changed 只表示 stat 之后、拿锁之前出现超过一片的突发追加：锁已放，必须重新 stat
            #   再走锁外续接（沿用锁前的 pending 会在已追平的页上读到空窗、误报超长行）。同 inode 文件只会变长或被封口截回最后一个
            #   LF，重新 stat 后真实 pending 大于一片，必进锁外复制并推进计量；重试锁内提交另受本页时间片约束，不会空转。
            if budget.remaining_ms() <= 0:
                return receipt
            continue
        if receipt['items'] and budget.exhausted(receipt['items'], receipt['bytes']):
            return receipt
        copied = _append_complete_lines(target, output, identity, tail, confirmed, min(pending, room))
        if copied is None:
            return _restart_compaction(receipt)
        if not copied:
            # 本页余量内没有完整行：余量不足一片时留给下一页；整片都放不下一行才报原错误码。
            if receipt['items'] or room < slice_bytes:
                return receipt
            receipt['errors'] = [{'code': 'INDEX_COMPACT_ROW_EXCEEDS_SLICE_OR_INCOMPLETE'}]
            return receipt
        tail += copied
        confirmed += copied
        state.update(tail=tail, output_bytes=confirmed)
        receipt['items'] += 1
        receipt['bytes'] += copied


# 宿主级共享索引压缩通道的状态文件名：与原 compact_state.json 同在 global_index 目录（不属于任何 owner 的 data/），
#   只存在压文件名与分拍游标、上次陈旧暂存清扫时刻和失败退避，派生可丢；选举锁就是它的 locked_json_path 同名 .lock。
_COMPACTION_LANE_STATE_NAME = "compaction_lane.json"
# 宿主级共享索引压缩通道状态的结构版本。
_COMPACTION_LANE_SCHEMA = "global-index-compaction-lane.v1"
# 四份共享索引在 home 上的属性名，按原 compact_global_indexes_if_due 的次序挑选下一份到期文件。
_GLOBAL_INDEX_ATTRS = (
    "global_index_owners_jsonl",
    "global_index_active_tasks_jsonl",
    "global_index_active_runs_jsonl",
    "global_index_active_agents_jsonl",
)


# LLM: 状态是派生可丢的：坏文件、未知文件名、阶段不明的游标、非法时刻一律按空处理（被弃的暂存组由清扫按年龄收）；
#   失败退避只认四份共享文件名下的数值时刻。
# 函数用途: 读取并规整宿主压缩通道状态，返回 (原始内容, 规整后的状态)。
def _read_compaction_lane(state_path: Path, targets: dict) -> tuple[dict, dict]:
    from ..common.json_io import read_json_object_report

    stored = read_json_object_report(state_path, context='global_index.compaction_lane').payload
    name, cursor = stored.get('file'), stored.get('cursor')
    if name not in targets or not isinstance(cursor, dict) or cursor.get('phase') not in ('scan', 'write', 'commit'):
        name, cursor = '', {}
    swept_at = stored.get('swept_at')
    if type(swept_at) not in (int, float) or not math.isfinite(swept_at):
        swept_at = 0.0
    failed = stored.get('failed')
    failed = {key: value for key, value in failed.items()
              if key in targets and isinstance(value, dict) and type(value.get('retry_after')) in (int, float)
              and math.isfinite(value['retry_after'])} if isinstance(failed, dict) else {}
    return stored, {'schema_version': _COMPACTION_LANE_SCHEMA, 'file': name, 'cursor': cursor,
                    'swept_at': float(swept_at), 'failed': failed}


# LLM: 只看 stat 与原 sidecar（should_compact），不扫目录、不取锁；失败退避未到期的文件不参与挑选，其它文件照常轮到。
# 函数用途: 按固定次序返回下一份该开新一轮压缩的共享索引文件名，没有则返回 None。
def _next_due_index(targets: dict, failed: dict, current: float) -> str | None:
    for name, path in targets.items():
        failure = failed.get(name)
        if failure is not None and current < failure['retry_after']:
            continue
        if should_compact(path, now=current) == 'due':
            return name
    return None


# LLM: 陈旧暂存清扫最多每个压缩冷却期一次（时刻记在通道状态）；时钟回拨到上次清扫之前也算到期，清完即按当前时刻重记。
# 函数用途: 判断本拍是否该对四份共享索引做一次陈旧暂存清扫。
def _compaction_sweep_due(lane: dict, current: float) -> bool:
    return not 0 <= current - lane['swept_at'] < COMPACT_COOLDOWN_SECONDS


# LLM: 宿主级唯一压缩者：四份共享索引的物理压缩只走这里，不再挂在各 owner 的 global_indexes 通道里（那会让每个到期 owner
#   各开一组分拍暂存、各自全量扫同一份共享文件、轮流换 inode 互相打断）。
#   - 无锁预检：没有在压游标、没有到期且不在退避期的文件、也不到清扫周期时直接返回，不取锁、不扫目录（CLI 每轮都会走到这里）。
#   - 选举靠本通道状态文件的非阻塞 locked_json_path：拿到的一方读游标、推进一页、落状态后放锁；拿不到（Gateway 与 CLI 同时到点，
#     或同进程另一线程正在推进）只回 skipped 回执，不排队、不另开游标。
#   - 同一时刻至多一份文件在压；开新一轮沿用原 should_compact 的大小/增长/冷却判据，一轮完成（含无需替换）后按原 sidecar
#     记大小与时刻。每页预算取既有 retention_scan_slice_bytes 与 retention_scan_slice_ms，不设条数上限。
#   - 某份文件的页出错（回执带 errors，或页内异常）：该文件本轮作废，整组暂存当场删除，按原压缩冷却期退避后再试，错误留在回执
#     与状态的 failed 里；其它三份照常轮到，一份坏文件不会挡住整条通道。
#   - 陈旧暂存（含旧版各 owner 通道漂下的组）按原锁+年龄双门一次 scandir 清扫，最多每个冷却期一次；新一轮开扫时
#     compact_index_page 另会清扫本文件，本通道在压的 token 不清。
# 函数用途: 推进一页宿主级共享索引压缩并返回存储通道回执；状态落 global_index/compaction_lane.json。
def run_global_index_compaction_slice(home, *, now: float | None = None, config=None, memory_backups=False) -> dict:
    from contextlib import ExitStack

    from ..common.json_io import (
        locked_json_path,
        write_json_file_atomic_unlocked,
        write_private_json_file_atomic_unlocked,
    )
    from ..memory_store.retention_scan_budget import RetentionScanBudget
    from .storage_lanes import StorageLaneBudget

    receipt = dict(cursor={}, complete=True, items=0, bytes=0)
    index_dir = Path(home.global_index_dir)
    if not index_dir.is_dir():
        return receipt
    targets = {Path(getattr(home, attr)).name: Path(getattr(home, attr)) for attr in _GLOBAL_INDEX_ATTRS}
    state_path = index_dir / _COMPACTION_LANE_STATE_NAME
    current = float(now if now is not None else time.time())
    from .owner_maintenance import memory_backup_due, run_memory_backup_page

    stored, lane = _read_compaction_lane(state_path, targets)
    backup = stored.get('memory_backup', {})
    if not (memory_backups and memory_backup_due(home, backup, current)
            or lane['cursor'] or _compaction_sweep_due(lane, current)
            or _next_due_index(targets, lane['failed'], current) is not None):
        return receipt
    with ExitStack() as stack:
        try:
            stack.enter_context(locked_json_path(state_path, blocking=False))
        except BlockingIOError:
            return dict(cursor={}, complete=False, items=0, bytes=0, skipped={'compactor_busy': 1},
                        deferred_reason='global_index_compactor_busy')
        stored, lane = _read_compaction_lane(state_path, targets)
        name, cursor = lane['file'] or None, lane['cursor']
        if _compaction_sweep_due(lane, current):
            _sweep_stale_stage_groups(tuple(targets.values()),
                                      keep={name: str(cursor.get('token', ''))} if name else {}, now=now)
            lane['swept_at'] = current
        failed = {key: value for key, value in lane['failed'].items() if current < value['retry_after']}
        if name is None:
            name, cursor = _next_due_index(targets, failed, current), {}
        if name is not None:
            target = targets[name]
            scan = RetentionScanBudget.default(config)
            try:
                receipt = compact_index_page(target, cursor=cursor,
                                             budget=StorageLaneBudget(None, scan.max_bytes, scan.deadline))
            except Exception as error:
                _raise_index_contract_error(error)
                receipt = dict(cursor={}, complete=False, items=0, bytes=0,
                               errors=[{'code': 'INDEX_COMPACTION_PAGE_FAILED', 'reason': type(error).__name__}])
            if receipt.get('errors'):
                _discard_stage_group(target, cursor.get('token'))
                _discard_stage_group(target, receipt['cursor'].get('token'))
                receipt['errors'] = [{**error, 'path': name} for error in receipt['errors']]
                failed[name] = {'retry_after': current + COMPACT_COOLDOWN_SECONDS, 'errors': receipt['errors']}
                receipt['cursor'] = {}
            elif receipt['complete']:
                failed.pop(name, None)
                try:
                    size = target.stat().st_size
                except FileNotFoundError:
                    size = None
                if size is not None:
                    _remember_compact_state(str(target), size, current)
                    save_compact_state(target)
        active = {'file': name, 'cursor': receipt['cursor']} if receipt['cursor'] else {}
        payload = {'schema_version': _COMPACTION_LANE_SCHEMA, 'file': active.get('file', ''),
                   'cursor': active.get('cursor', {}), 'swept_at': lane['swept_at'], 'failed': failed}
        backup = stored.get('memory_backup', {})
        if memory_backups and name is None and memory_backup_due(home, backup, current):
            backup = run_memory_backup_page(home, backup, current, RetentionScanBudget.default(config))
        if backup:
            payload['memory_backup'] = backup
        if payload != stored:
            # Migration cursors can carry owner paths. Do not expose those in a
            # formerly ordinary 0644 index-sweep cursor, even under a private home.
            writer = write_private_json_file_atomic_unlocked if backup else write_json_file_atomic_unlocked
            writer(state_path, payload)
        receipt['cursor'] = active
        return receipt
