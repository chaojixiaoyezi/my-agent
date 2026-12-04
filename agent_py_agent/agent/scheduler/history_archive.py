"""分片封存调度历史和 store.json 升级前原像；迁移编排器负责提交清单。"""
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
from ..contracts.storage_lane_budget import cold_segment_bucket

_SOURCE_PARTS = ("data", "scheduler", "history.jsonl")
_ARCHIVE_PARTS = ("data", "scheduler", "archive")
_STORE_PARTS = ("data", "scheduler", "store.json")
# 升级前 store.json 的字节原像只写一次，供回滚核对；本版本从不用它覆盖之后的合法编辑。
STORE_PREIMAGE_NAME = "store.preimage.json"


# LLM: 封存分段按记录自身终态/更新/创建时间归月；无时间的行跟随同段前一行，仍无则归 1970-01，内容不变。
# 函数用途: 计算一条历史记录所属的 YYYY-MM 分段。
def _period(record, fallback, *, cold_period=None):
    if isinstance(record, dict):
        for key in ("ended_at", "updated_at", "created_at"):
            value = record.get(key)
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                try:
                    if cold_period is not None:
                        return cold_segment_bucket(cold_period, value).split("-", 1)[1]
                    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m")
                except (OverflowError, OSError, ValueError):
                    continue
    return fallback if cold_period is None else cold_segment_bucket(cold_period, 0).split("-", 1)[1]


# LLM: 同设备按 inode 和首行（最多4KiB）识别代次。跨设备另核已提交边界和观察元数据。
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
def _seal_segment(owner_root, tag, period, first, end, lines, *, cold_period=None):
    payload = b"".join(lines)
    prefix = _ARCHIVE_PARTS if cold_period is None else (*_ARCHIVE_PARTS, "raw", cold_period)
    parts = (*prefix, period, f"history-{tag}-{first}-{end}.jsonl")
    digest = hashlib.sha256(payload).hexdigest()
    existing = read_bytes_beneath(owner_root, parts, max_bytes=len(payload))
    if existing is not None and existing != payload:
        raise _SegmentConflict(f"archive segment exists with different bytes: {'/'.join(parts)}")
    if existing is None:
        write_bytes_atomic_beneath(owner_root, parts, payload)
        if hashlib.sha256(read_bytes_beneath(owner_root, parts, max_bytes=len(payload)) or b"").hexdigest() != digest:
            raise OSError("scheduler archive segment verification failed")
    return {"relative_path": "/".join(parts), "sha256": digest, "bytes": len(payload), "rows": len(lines),
            "period": period, "first_offset": first, "end_offset": end}, existing is None


def _raw_source_boundary(handle, offset):
    """续点两侧只取已提交前缀的固定尾窗，源仍遵循原追加写契约。"""
    start = max(0, offset - 4096)
    handle.seek(start)
    return hashlib.sha256(handle.read(offset - start)).hexdigest()


def _remount_preserves_cursor(
    handle, info, parent, *, highwater, snapshot_end, proof, stamp, generation_mtime,
):
    if parent[0] != info.st_dev or not _boundary_holds(handle, highwater, info.st_size):
        return False
    previous_size, previous_mtime = snapshot_end, generation_mtime
    if stamp is not None:
        _, previous_parent, previous_size, previous_mtime = stamp
        if previous_parent != parent[1]:
            return False
    if info.st_size < max(snapshot_end, previous_size):
        return False
    if proof is not None and proof != _raw_source_boundary(handle, highwater):
        return False
    if info.st_size == previous_size:
        return info.st_mtime_ns == previous_mtime
    # 旧月度清单没有封存前缀的原字节窗口，增量场景不能据首行沿用续点。
    return proof is not None


# LLM: 迁移编排器调用的调度域单片：只读 data/scheduler/history.jsonl，按 run 记录原样(payload)+源偏移写入日期分段；
#      高水位只推进到已写入并回读核验的分段末尾；源代次变化从0开新代，追加由后续片延长 snapshot_end 补追。
#      不改写、不截断源，不写清单；每行之间检查 should_yield/墙钟/行数/字节预算。
# 函数用途: 在预算内推进本域旧数据的无损封存一片（可续跑、可让步）。
def advance_scheduler_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                    deadline: float, should_yield: Callable[[], bool]) -> dict:
    owner_root = Path(owner_root)
    cold_period = state.get("cold_segment_period")
    if cold_period not in (None, "day", "week"):
        raise ValueError("cold_segment_period 必须为 day 或 week")
    segment_cap = state.get("cold_segment_max_bytes", 0)
    if type(segment_cap) is not int or segment_cap < 0:
        raise ValueError("cold_segment_max_bytes 必须为非负整数")
    if cold_period is not None and segment_cap:
        max_bytes = min(max_bytes, segment_cap)
    result = {"source_generation": "", "snapshot_end": 0, "source_highwater": 0, "new_segments": [],
              "rows": 0, "bytes": 0, "yielded": False, "complete": False, "error": None}
    directories: list[tuple[int, int]] = []
    try:
        descriptor = open_readonly_file_beneath(owner_root, _SOURCE_PARTS, directory_observations=directories)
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
            identity = base if cold_period is None else f"{base}:raw:{cold_period}"
            _, _, current_key = identity.partition(":")
            previous_dev, _, previous_key = previous.partition(":")
            if cold_period is None:
                same_key = previous_key == current_key or (
                    previous_key.startswith(current_key + ":") and previous_key.removeprefix(current_key + ":").isdigit()
                )
            else:
                same_key = previous_key.startswith(current_key + ":")
            domain_state = state.get("domain_state") or {}
            boundary_key = "source_boundary" if cold_period is None else "raw_source_boundary"
            proof = domain_state.get(boundary_key)
            stamp = domain_state.get("source_stamp")
            valid_stamp = isinstance(stamp, (tuple, list)) and len(stamp) == 4 and all(
                type(value) is int for value in stamp
            )
            invalid_monthly_stamp = cold_period is None and stamp is not None and not valid_stamp
            if not valid_stamp:
                stamp = None
            highwater = int(state.get("source_highwater") or 0) if same_key else 0
            snapshot_end = int(state.get("snapshot_end") or 0)
            proof_watermark = domain_state.get("proof_watermark")
            valid_proof_watermark = type(proof_watermark) is int and proof_watermark >= 0
            invalid_proof_watermark = proof_watermark is not None and not valid_proof_watermark
            # 旧写者可推进续点却沿用 domain_state。旧格式的观察长度也能证明摘要落后于续点。
            stale_proof = proof is not None and (
                (valid_proof_watermark and proof_watermark != highwater)
                or (proof_watermark is None and stamp is not None and stamp[2] < highwater)
            )
            recorded_dev = str(stamp[0]) if stamp is not None else previous_dev
            remounted = same_key and recorded_dev != str(info.st_dev)
            same = same_key and _boundary_holds(handle, highwater, info.st_size)
            invalid_proof = invalid_monthly_stamp or invalid_proof_watermark
            legacy_monthly = cold_period is None and (not highwater or (proof is None and stamp is None))
            if remounted and (stale_proof or legacy_monthly) and not invalid_proof:
                # 陈旧证明无法覆盖当前续点，从零重封并保留既有分段。
                same = False
            elif remounted and highwater:
                suffix = previous_key.removeprefix(current_key + ":")
                generation_mtime = int(suffix) if suffix.isdigit() else None
                insufficient_cold_proof = cold_period is not None and proof is None
                if invalid_proof or insufficient_cold_proof or not _remount_preserves_cursor(
                    handle, info, directories[-1], highwater=highwater, snapshot_end=snapshot_end,
                    proof=proof, stamp=stamp, generation_mtime=generation_mtime,
                ):
                    result.update(source_generation=previous, snapshot_end=snapshot_end, source_highwater=highwater,
                                  error={
                                      "code": "SCHEDULER_ARCHIVE_SOURCE_CHANGED",
                                      "message": "设备号变化后无法核实已封存前缀，未写入分段。请核对原归档清单、源文件和续点。",
                                  })
                    return result
            if same and cold_period is not None and highwater and not remounted:
                same = not (stale_proof or invalid_proof_watermark) and proof == _raw_source_boundary(handle, highwater)
            if same:
                generation, snapshot_end = previous, max(snapshot_end, info.st_size)
            else:
                generation = f"{identity}:{info.st_mtime_ns}"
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
                if cold_period is None:
                    raw = handle.readline()
                else:
                    remaining = max_bytes - result["bytes"]
                    raw = handle.readline(remaining + 1)
                    if len(raw) > remaining:
                        if not lines and not sealed:
                            result["error"] = {
                                "code": "SCHEDULER_ARCHIVE_RECORD_TOO_LARGE",
                                "message": "原历史单条超出分片字节预算，未推进续点；提高归档分片及分段容量后重试。",
                            }
                        break
                if not raw.endswith(b"\n") or position + len(raw) > snapshot_end:
                    break
                offset, position = position, position + len(raw)
                result["bytes"] += len(raw)
                if cold_period is None and not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    record = (raw.decode("utf-8", "replace").rstrip("\r\n")
                              if cold_period is None else None)
                record_period = _period(record, period or "1970-01", cold_period=cold_period)
                if lines and record_period != period:
                    segment, made = _seal_segment(owner_root, tag, period, first, offset, lines, cold_period=cold_period)
                    sealed.append(segment)
                    created += [segment["relative_path"]] if made else []
                    lines = []
                if not lines:
                    period, first = record_period, offset
                if cold_period is None:
                    raw = (json.dumps({"payload": record, "source_offset": offset}, ensure_ascii=False,
                                      separators=(",", ":")) + "\n").encode("utf-8")
                lines.append(raw)
                result["rows"] += 1
            if lines:
                segment, made = _seal_segment(owner_root, tag, period, first, position, lines, cold_period=cold_period)
                sealed.append(segment)
                created += [segment["relative_path"]] if made else []
            final_base, final_info = _source_identity(handle)
            if final_base != base or final_info.st_size < position:
                raise BlockingIOError("scheduler history changed during archive slice")
            if cold_period is not None or remounted:
                with os.fdopen(open_readonly_file_beneath(owner_root, _SOURCE_PARTS), "rb") as current:
                    current_info = os.fstat(current.fileno())
                    if (current_info.st_dev, current_info.st_ino) != (info.st_dev, info.st_ino):
                        raise BlockingIOError("scheduler history leaf was replaced during archive slice")
                if (final_info.st_size == info.st_size
                        and (final_info.st_mtime_ns, final_info.st_ctime_ns) != (info.st_mtime_ns, info.st_ctime_ns)):
                    raise BlockingIOError("scheduler history was rewritten during archive slice")
            result["domain_state"] = {
                boundary_key: _raw_source_boundary(handle, position),
                "proof_watermark": position,
                "source_stamp": [info.st_dev, directories[-1][1], final_info.st_size, final_info.st_mtime_ns],
            }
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
