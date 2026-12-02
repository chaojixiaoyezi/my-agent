"""调度历史 history.jsonl 的无损日期分段封存片，以及 store.json 升级前字节原像；只读源，不写迁移清单。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    open_readonly_file_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)

_SOURCE_PARTS = ("data", "scheduler", "history.jsonl")
_ARCHIVE_PARTS = ("data", "scheduler", "archive")
_STORE_PARTS = ("data", "scheduler", "store.json")
# 升级前 store.json 的字节原像只写一次，供回滚核对；本版本从不用它覆盖之后的合法编辑。
STORE_PREIMAGE_NAME = "store.preimage.json"


# LLM: 封存分段按记录自身终态/更新/创建时间归月；无时间的行跟随同段前一行，仍无则归 1970-01，内容不变。
# 函数用途: 计算一条历史记录所属的 YYYY-MM 分段。
def _period(record, fallback):
    if isinstance(record, dict):
        for key in ("ended_at", "updated_at", "created_at"):
            value = record.get(key)
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                try:
                    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m")
                except (OverflowError, OSError, ValueError):
                    continue
    return fallback


# LLM: 代次只认同设备同inode且首行(最多4KiB)不变；追加不改变它，替换/改写首行会换代。原地截断或改写由高水位边界复核识别。
#      新代次另带首见时的 mtime_ns，inode 被回收复用且首行相同的新文件也得到不同代次与段名标签。
# 函数用途: 读取源的物理代次身份与当前长度。
def _source_identity(handle):
    info = os.fstat(handle.fileno())
    handle.seek(0)
    head = handle.read(4096)
    cut = head.find(b"\n")
    anchor = head[: cut + 1] if cut >= 0 else head
    return f"{info.st_dev}:{info.st_ino}:{hashlib.sha256(anchor).hexdigest()}", info


# LLM: 已封存区必须仍以换行结束且未被截短；否则同身份也视作原地改写，换新代从0重封，不信任旧覆盖。
# 函数用途: 复核上一片高水位边界在当前源中仍然成立。
def _boundary_holds(handle, highwater, size):
    if highwater > size:
        return False
    if highwater == 0:
        return True
    handle.seek(highwater - 1)
    return handle.read(1) == b"\n"


# LLM: 只在本模块内把“同路径已有不同字节的封存段”映射成 SEGMENT_CONFLICT；从不覆盖或删除那个文件。
# 类用途: 标记封存段路径冲突，令整片停止且不交付任何分段。
class _SegmentConflict(OSError):
    pass


# LLM: 段名带源代次标签 sha256(代次)[:12]，换代后从偏移0重封也落不到旧代已封存段的路径上。同路径已有文件时绝不替换：
#      字节相同直接复用(重放或崩溃后重跑同一区间)，字节不同即冲突。新段先写同目录临时文件再fsync+rename+目录fsync，
#      写后按字节回读核对摘要，核对不过不交付该段。
# 函数用途: 发布或复用一个已封存的月度分段，返回清单条目以及它是否由本片新建。
def _seal_segment(owner_root, tag, period, first, end, lines):
    payload = b"".join(lines)
    parts = (*_ARCHIVE_PARTS, period, f"history-{tag}-{first}-{end}.jsonl")
    digest = hashlib.sha256(payload).hexdigest()
    existing = read_bytes_beneath(owner_root, parts)
    if existing is not None and existing != payload:
        raise _SegmentConflict(f"archive segment exists with different bytes: {'/'.join(parts)}")
    if existing is None:
        write_bytes_atomic_beneath(owner_root, parts, payload)
        if hashlib.sha256(read_bytes_beneath(owner_root, parts) or b"").hexdigest() != digest:
            raise OSError("scheduler archive segment verification failed")
    return {"relative_path": "/".join(parts), "sha256": digest, "bytes": len(payload), "rows": len(lines),
            "period": period, "first_offset": first, "end_offset": end}, existing is None


# LLM: 迁移编排器调用的调度域单片：只读 data/scheduler/history.jsonl，按 run 记录原样(payload)+源偏移写入日期分段；
#      高水位只推进到已写入并回读核验的分段末尾；源代次变化从0开新代，追加由后续片延长 snapshot_end 补追。
#      不改写、不截断源，不写清单；每行之间检查 should_yield/墙钟/行数/字节预算。
# 函数用途: 在预算内推进本域旧数据的无损封存一片（可续跑、可让步）。
def advance_scheduler_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                    deadline: float, should_yield: Callable[[], bool]) -> dict:
    owner_root = Path(owner_root)
    result = {"source_generation": "", "snapshot_end": 0, "source_highwater": 0, "new_segments": [],
              "rows": 0, "bytes": 0, "yielded": False, "complete": False, "error": None}
    try:
        descriptor = open_readonly_file_beneath(owner_root, _SOURCE_PARTS)
    except FileNotFoundError:
        result.update(source_generation="absent", complete=True)
        return result
    except OSError as exc:
        result["error"] = {"code": "SCHEDULER_ARCHIVE_SOURCE_UNREADABLE", "message": type(exc).__name__}
        return result
    sealed, created = [], []
    try:
        with os.fdopen(descriptor, "rb") as handle:
            base, info = _source_identity(handle)
            previous = str(state.get("source_generation") or "")
            same = previous == base or previous.startswith(base + ":")
            highwater = int(state.get("source_highwater") or 0) if same else 0
            if same and _boundary_holds(handle, highwater, info.st_size):
                generation, snapshot_end = previous, max(int(state.get("snapshot_end") or 0), info.st_size)
            else:
                generation = f"{base}:{info.st_mtime_ns}"
                highwater, snapshot_end = 0, info.st_size
            result.update(source_generation=generation, snapshot_end=snapshot_end, source_highwater=highwater)
            tag = hashlib.sha256(generation.encode("utf-8")).hexdigest()[:12]
            handle.seek(highwater)
            position, period, first, lines = highwater, "", highwater, []
            while position < snapshot_end:
                if result["rows"] >= max_rows or result["bytes"] >= max_bytes or time.monotonic() >= deadline:
                    break
                if should_yield():
                    result["yielded"] = True
                    break
                raw = handle.readline()
                if not raw.endswith(b"\n") or position + len(raw) > snapshot_end:
                    break
                offset, position = position, position + len(raw)
                result["bytes"] += len(raw)
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    record = raw.decode("utf-8", "replace").rstrip("\r\n")
                record_period = _period(record, period or "1970-01")
                if lines and record_period != period:
                    segment, made = _seal_segment(owner_root, tag, period, first, offset, lines)
                    sealed.append(segment)
                    created += [segment["relative_path"]] if made else []
                    lines = []
                if not lines:
                    period, first = record_period, offset
                lines.append((json.dumps({"payload": record, "source_offset": offset}, ensure_ascii=False,
                                         separators=(",", ":")) + "\n").encode("utf-8"))
                result["rows"] += 1
            if lines:
                segment, made = _seal_segment(owner_root, tag, period, first, position, lines)
                sealed.append(segment)
                created += [segment["relative_path"]] if made else []
            if _source_identity(handle)[0] != base or os.fstat(handle.fileno()).st_size < position:
                raise BlockingIOError("scheduler history changed during archive slice")
    except (OSError, ValueError) as exc:
        for relative in created:  # 本片新建且未交付的分段不留孤儿；复用的既有封存段一律不动。
            try:
                unlink_file_beneath(owner_root, tuple(relative.split("/")))
            except OSError:
                pass
        if isinstance(exc, _SegmentConflict):
            error = {"code": "SCHEDULER_ARCHIVE_SEGMENT_CONFLICT", "message": str(exc)}
        elif isinstance(exc, BlockingIOError):
            error = {"code": "SCHEDULER_ARCHIVE_SOURCE_CHANGED", "message": type(exc).__name__}
        else:
            error = {"code": "SCHEDULER_ARCHIVE_SLICE_FAILED", "message": type(exc).__name__}
        result.update(new_segments=[], rows=0, bytes=0, error=error)
        return result
    result["new_segments"] = sealed
    result["source_highwater"] = position
    result["complete"] = position >= snapshot_end
    return result


# LLM: 只在本版本首次写 store.json 之前调用，持原 store 写锁；已有原像绝不覆盖，原像不参与任何读取或恢复。
# 函数用途: 把升级前 store.json 字节原样写成一次性原像文件。
def capture_store_preimage(scheduler_root: Path) -> None:
    scheduler_root = Path(scheduler_root)
    if (scheduler_root / STORE_PREIMAGE_NAME).exists():
        return
    content = read_bytes_beneath(scheduler_root, ("store.json",))
    if content is not None:
        write_bytes_atomic_beneath(scheduler_root, (STORE_PREIMAGE_NAME,), content)


# LLM: 编排器在任何结构变化前后都可调用；尚无原像时说明本版本还没写过 store.json，现有字节即原像，持锁补拍一次。
# 函数用途: 返回 store.json 升级前原像 {relative_path, sha256, schema, revision}；没有 store.json 时返回 None。
def store_preimage_record(owner_root: Path) -> dict | None:
    scheduler_root = Path(owner_root).joinpath(*_STORE_PARTS[:-1])
    if not (scheduler_root / STORE_PREIMAGE_NAME).exists():
        if not (scheduler_root / "store.json").exists():
            return None
        with locked_json_path(scheduler_root / "store.json"):
            capture_store_preimage(scheduler_root)
    content = read_bytes_beneath(scheduler_root, (STORE_PREIMAGE_NAME,))
    if content is None:
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    return {"relative_path": "/".join((*_STORE_PARTS[:-1], STORE_PREIMAGE_NAME)),
            "sha256": hashlib.sha256(content).hexdigest(), "schema": payload.get("schema_version"),
            "revision": payload.get("updated_at")}
