"""任务轮次的帧契约和公开入口。写入复用 owner 锁，元数据与正文共享封段事务。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
from pathlib import Path

from ..common.nofollow_fs import (
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_text_atomic_beneath,
)
from ..local_storage.owner_read_index import (
    _INT64_MAX,
    _OWNER_INDEX_MAX_ROW_BYTES,
    OwnerReadUnavailable,
)
from ..workflows.models import redact_bearer_values as redact
from .telemetry_ledger import (
    TELEMETRY_TOTAL_MAX_BYTES as TELEMETRY_TOTAL_MAX_BYTES,
)
from .telemetry_ledger import (
    TELEMETRY_VOLUME_MAX_BYTES,
    _encode,
    _lock,
    _number,
)

_RENAME_BY_DIR_FD = os.rename in os.supports_dir_fd

_SCHEMA = "task_rounds.v1"


def _frame(generation, sequence, row):
    return dict(schema=_SCHEMA, generation=generation, sequence=sequence, row=row)


# 长度由固定格式和摘要身份推导，不是新的容量或轮询参数。
_HEADER_BYTES = len(_encode(_frame("0" * 64, 0, None)).encode("utf-8"))


def _parts(task_id):
    from .task_call_inspector import _path

    path = _path(task_id)
    return (*path[:-1], path[-1][:-5] + ".rounds.jsonl")


def _validate_round(row):
    from .task_call_inspector import _usage

    if not isinstance(row, dict):
        raise ValueError("invalid task round")
    _usage(row.get("token_usage", row))
    if "duration_ms" in row:
        _number(row["duration_ms"])


def _validate_frame(frame):
    if (not isinstance(frame, dict) or frame.get("schema") != _SCHEMA
            or not isinstance(frame.get("generation"), str) or len(frame["generation"]) != 64
            or type(frame.get("sequence")) is not int or not 0 <= frame["sequence"] <= _INT64_MAX):
        raise ValueError("invalid task round frame")
    if frame["sequence"] == 0:
        if frame.get("row") is not None:
            raise ValueError("invalid task round header")
    else:
        _validate_round(frame.get("row"))


def _snapshot(home, task_id, parts=None):
    descriptor = open_readonly_file_beneath(home, parts or _parts(task_id))
    try:
        info = os.fstat(descriptor)
        raw = os.pread(descriptor, _HEADER_BYTES, 0)
        if len(raw) != _HEADER_BYTES:
            raise OSError("short task round header read")
        header = json.loads(raw)
        _validate_frame(header)
        if header["sequence"] != 0 or not raw.endswith(b"\n"):
            raise ValueError("invalid task round header")
        return header["generation"], [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    finally:
        os.close(descriptor)


def _reference(home, task_id, count, previous=None):
    generation, stamp = _snapshot(home, task_id)
    return {**(previous or {}), **dict(generation=generation, count=count, stamp=stamp)}


def _segment_parts(task_id, generation):
    if not isinstance(generation, str) or len(generation) != 64 or any(c not in '0123456789abcdef' for c in generation):
        raise ValueError('invalid task round segment generation')
    parts = _parts(task_id)
    return (*parts[:-1], parts[-1][:-6] + '.' + generation + '.jsonl')


def _rotate_rounds(home, metadata):
    """保留旧代源后切活动卷；元数据落盘前中断可从原 generation 精确恢复。"""
    reference = metadata['_rounds']
    task_id = metadata['task_id']
    target = _segment_parts(task_id, reference['generation'])
    try:
        generation, stamp = _snapshot(home, task_id)
    except FileNotFoundError:
        generation, stamp = None, None
    segments = list(reference.get('segments', []))
    if generation == reference['generation'] and stamp[2] < TELEMETRY_VOLUME_MAX_BYTES:
        return
    if generation == reference['generation']:
        if _RENAME_BY_DIR_FD:
            descriptor = open_directory_beneath(home, _parts(task_id)[:-1])
            try:
                os.rename(_parts(task_id)[-1], target[-1], src_dir_fd=descriptor, dst_dir_fd=descriptor)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        else:
            from ..common.nofollow_fs import _portable_directory
            directory = _portable_directory(home, _parts(task_id)[:-1], create=False)
            os.rename(directory / _parts(task_id)[-1], directory / target[-1])
        generation = None
    # 只认元数据原代次对应的封卷，不枚举目录或推测其它历史。
    sealed_generation, sealed_stamp = _snapshot(home, task_id, target)
    if sealed_generation != reference['generation'] or sealed_stamp[:3] != reference['stamp'][:3]:
        raise ValueError('task round rotation source conflict')
    if not generation:
        write_text_atomic_beneath(home, _parts(task_id), _encode(_frame(secrets.token_hex(32), 0, None)))
    segments.append(dict(generation=sealed_generation, stamp=sealed_stamp, end_sequence=reference['count']))
    metadata['_rounds'] = _reference(home, task_id, reference['count'], {**reference, 'segments': segments})
    _write_metadata(home, metadata)



def prepare_task_rounds(home, row, *, replace=False):
    """仅在原 writer 锁内迁移/显式替换轮次，返回尚待 JSON 原子提交的摘要与 CAS 水位。"""
    from .task_call_inspector import _sum_usage

    previous = row.get("_rounds")
    if previous and not replace:
        return row
    rounds = row["rounds"]
    task_id = row["task_id"]
    migration = hashlib.sha256(_encode(dict(task_id=task_id, rounds=rounds)).encode("utf-8")).hexdigest()
    generation = secrets.token_hex(32) if previous else migration
    frames = [_frame(generation, 0, None)]
    frames.extend(_frame(generation, sequence, value) for sequence, value in enumerate(rounds, 1))
    for frame in frames:
        _validate_frame(frame)
        if len(_encode(frame).encode("utf-8")) > _OWNER_INDEX_MAX_ROW_BYTES:
            raise ValueError("task round exceeds existing index row budget")
    blob = "".join(_encode(frame) for frame in frames)
    # 迁移输入的摘要就是代次：JSON 提交前中断时只能复用完全相同的源，不能再次追加旧轮次。
    existing = read_bytes_beneath(home, _parts(task_id)) if not previous else None
    if existing is not None and existing != blob.encode("utf-8"):
        raise ValueError("task round migration CAS conflict")
    if existing is None:
        # 轮次源是遥测投影：原子发布但不刷盘；随后的轮次追加仍逐行 fsync。
        write_text_atomic_beneath(home, _parts(task_id), blob, durable=False)
    timeline = {}
    for value in rounds:
        add_timeline_round(timeline, value)
    return {**row, "rounds": [], "token_usage": _sum_usage(rounds),
            "_rounds": _reference(home, task_id, len(rounds), {"timeline": timeline})}


def add_timeline_round(timeline: dict, data: dict) -> None:
    """沿轮次写入水位累计状态面需要的数值，同一个函数也支持旧源读取。"""
    started = data.get("started_at")
    if type(started) not in (int, float) or not math.isfinite(started) or started <= 0:
        return
    timeline.setdefault("first_started_at", started)
    timeline["model_rounds"] = timeline.get("model_rounds", 0) + 1
    for field, total in (("duration_ms", "model_total_ms"),
                         ("context_assembly_ms", "context_assembly_total_ms")):
        raw = data.get(field)
        if type(raw) in (int, float) and math.isfinite(raw) and raw >= 0:
            timeline[total] = timeline.get(total, 0.0) + round(float(raw), 1)


# LLM: 轮次追加/封卷只改水位、用量和根运行号，这些都来自已脱敏的新行；已存元数据首次保存时已脱敏，
#   所以这里不再整份重复脱敏，仍走原 _save 的结构校验与非耐久原子写。
# 函数用途: 在原 owner 锁内提交轮次摘要与 CAS 水位。
def _write_metadata(home, row):
    from .task_call_inspector import TaskCallInspector

    TaskCallInspector(home, owner_id=row["owner_id"])._save(row, sync_index=False, include_rounds=False,
                                                            redact_payload=False)


def _apply_round(home, row, data):
    from .task_call_inspector import _usage

    usage = _usage(data.get("token_usage", data))
    row["token_usage"] = {key: row["token_usage"][key] + usage[key] for key in usage}
    row["root_run_id"] = row.get("root_run_id") or str(data.get("root_run_id") or "")
    reference = row["_rounds"]
    if "timeline" in reference or reference["count"] == 0:
        add_timeline_round(reference.setdefault("timeline", {}), data)
    row["_rounds"] = _reference(home, row["task_id"], reference["count"] + 1, reference)


def append_task_round(owner_home: Path, task_id: str, row: dict[str, object]) -> None:
    """公开追加入口自己持原 owner 锁，不要求调用方复制锁管理。"""
    with _lock(Path(owner_home).absolute()):
        _append_task_round_unlocked(owner_home, task_id, row)


def _append_task_round_unlocked(owner_home, task_id, row, *, metadata=None):
    """公开轮次写入口与 Inspector 共用封段事务，沿用调用方已持有的 owner 锁。"""
    from .task_call_retention import SEGMENT_BYTES, read_task_metadata, save_packed_task

    _validate_round(row)
    if metadata is None:
        metadata = read_task_metadata(owner_home, task_id)
    if metadata is None:
        raise KeyError(task_id)
    if metadata.get('task_id') != task_id:
        raise ValueError("invalid task record")
    save_packed_task(Path(owner_home), metadata, period='day', max_bytes=SEGMENT_BYTES,
                     append=redact(dict(row)))


def read_task_rounds(owner_home: Path, task_id: str) -> list[dict[str, object]]:
    """按同一份元数据读取已合包或仍在旧路径的轮次。"""
    from .task_call_retention import full_task_rounds, read_task_metadata

    metadata = read_task_metadata(owner_home, task_id)
    if metadata is None:
        raise KeyError(task_id)
    return full_task_rounds(owner_home, metadata)


def hydrate_task_rounds(home, row):
    """按需组合完整详情，摘要落后或来源变化只签发明确的 partial。"""
    from .task_call_inspector import _append_model_run, _sum_usage

    reference = row.pop("_rounds", None)
    if reference and reference.get('retired'):
        row['rounds'] = []
        row['rounds_coverage'] = dict(status='partial', reason='task_rounds_retired')
        return row
    if reference is None:
        try:
            _snapshot(home, row["task_id"])
        except FileNotFoundError:
            return row
        row["rounds_coverage"] = dict(status="partial", reason="migration_pending")
        return row
    try:
        before = _snapshot(home, row["task_id"])
        rounds = read_task_rounds(home, row["task_id"])
        after = _snapshot(home, row["task_id"])
    except (OwnerReadUnavailable, FileNotFoundError, ValueError) as error:
        row["rounds"] = []
        row["rounds_coverage"] = getattr(error, "coverage", dict(status="unavailable", reason="rounds_source_missing_or_invalid"))
        return row
    row["rounds"], row["token_usage"] = rounds, _sum_usage(rounds)
    by_run = {run["run_id"]: run for run in row["runs"] if run.get("run_id")}
    for data in rounds:
        _append_model_run(row, data, runs_by_id=by_run)
    complete = (before == after == (reference["generation"], reference["stamp"]) and len(rounds) == reference["count"])
    row["rounds_coverage"] = dict(status="complete" if complete else "partial", reason="covered" if complete else "metadata_lag")
    return row


def missing_task_metadata(home, task_id, owner_id):
    """首次 JSON 提交失败也不能把已存在的轮次源报成没有任务，不推测缺失的生命周期。"""
    from .task_call_inspector import TaskCallRecord

    try:
        _snapshot(home, task_id)
    except FileNotFoundError:
        return None
    row = TaskCallRecord(task_id, owner_id=owner_id).to_dict()
    row.update(status=None, rounds_coverage=dict(status="unavailable", reason="task_metadata_missing"))
    return row


def read_task_rounds_page(owner_home: Path, task_id: str, *, limit: int = 20, cursor: str = '') -> dict[str, object]:
    """按 owner 和任务身份读取一页轮次。"""
    from .task_call_retention import packed_rounds_page
    return packed_rounds_page(owner_home, task_id, limit=limit, cursor=cursor)
