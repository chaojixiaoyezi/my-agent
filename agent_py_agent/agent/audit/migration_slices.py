# LLM: 存储迁移协调器的 audit / tools 两个域步骤：只读热源 JSONL（logs/audit/audit.jsonl、data/telemetry/tool_calls.jsonl），
#   把已完整落盘（LF 结尾）的行按原样封进按月目录的段文件，不改写、不截断、不删除热源，也不写协调器清单。
#   源代次 = dev:ino:头部长度:头部摘要（头部按首片长度固定，追加不改变代次）；同代从 source_highwater 续读，换代从 0 重来。
#   每行写成 {"payload": 原记录, "source_offset": 原偏移}；非 JSON 或非 UTF-8 行以 raw_b64 原字节保留，做到无损。
# 模块用途: 在预算内推进审计与工具遥测热源的无损封存一片（可续跑、可让步）。
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

_AUDIT_SOURCE = ('logs', 'audit', 'audit.jsonl')
_AUDIT_ARCHIVE = ('logs', 'audit', 'archive')
_TOOLS_SOURCE = ('data', 'telemetry', 'tool_calls.jsonl')
_TOOLS_ARCHIVE = ('data', 'telemetry', 'archive')
# 源代次头部摘要覆盖的最大字节数（格式常量：只用于识别替换/重写，不是调优预算）。
_GENERATION_HEAD_BYTES = 4096
# 每次从热源读取的块字节数（单行超过一块时读取窗口按倍数扩大；预算与让步按行检查）。
_SLICE_READ_CHUNK_BYTES = 64 * 1024
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_INVALID = object()


# 类用途: 同名封存段已存在且字节不同（热源同代内被原地改写）；绝不覆盖已封段。
class _SegmentConflict(Exception):
    pass


# 函数用途: 推进审计热源 logs/audit/audit.jsonl 的无损封存一片。
def advance_audit_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                deadline: float, should_yield: Callable[[], bool]) -> dict:
    return _advance_slice(Path(owner_root), _AUDIT_SOURCE, _AUDIT_ARCHIVE, 'audit', 'timestamp',
                          state, max_rows, max_bytes, deadline, should_yield)


# 函数用途: 推进工具遥测热源 data/telemetry/tool_calls.jsonl 的无损封存一片。
def advance_tools_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                deadline: float, should_yield: Callable[[], bool]) -> dict:
    return _advance_slice(Path(owner_root), _TOOLS_SOURCE, _TOOLS_ARCHIVE, 'tool_calls', 'started_at',
                          state, max_rows, max_bytes, deadline, should_yield)


# 函数用途: 构造一个空进度回执。
def _receipt(generation: str, snapshot_end: int, highwater: int) -> dict:
    return {'source_generation': generation, 'snapshot_end': snapshot_end, 'source_highwater': highwater,
            'new_segments': [], 'rows': 0, 'bytes': 0, 'yielded': False,
            'complete': highwater == snapshot_end, 'error': None}


# LLM: 头部长度沿用上片记录（追加不改变已固定的头部字节），首片取 min(size, 头部上限)；dev/ino 或头部字节变化即换代。
# 函数用途: 计算热源当前物理代次字符串及是否与上片同代。
def _generation(descriptor: int, info, previous: str) -> tuple[str, bool]:
    base = previous.split(':r')[0]
    head_length = min(info.st_size, _GENERATION_HEAD_BYTES)
    parts = base.split(':') if base else []
    if (len(parts) == 4 and parts[:2] == [str(info.st_dev), str(info.st_ino)] and parts[2].isdigit()
            and int(parts[2]) <= info.st_size):
        head_length = int(parts[2])
    digest = hashlib.sha256(os.pread(descriptor, head_length, 0)).hexdigest()
    current = f'{info.st_dev}:{info.st_ino}:{head_length}:{digest}'
    return current, bool(base) and base == current


# LLM: 只认最后一个 LF 之前的完整行；单行超过一块时继续向前找，保持行边界语义与写者一致。
# 函数用途: 返回热源中最后一个完整行的结束偏移。
def _complete_end(descriptor: int, size: int) -> int:
    stop = size
    while stop > 0:
        start = max(0, stop - _SLICE_READ_CHUNK_BYTES)
        block = os.pread(descriptor, stop - start, start)
        newline = block.rfind(b'\n')
        if newline >= 0:
            return start + newline + 1
        stop = start
    return 0


# LLM: 时间字段为有限数值时按 UTC 取年月；缺失或非法时沿用前一行的周期（同片首行无效则用源 mtime），保证每段落在一个日期目录。
# 函数用途: 计算一行记录所属的 YYYY-MM 周期及封存行文本。
def _archive_line(raw: bytes, offset: int, time_field: str, fallback: str) -> tuple[str, bytes]:
    try:
        record = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        record = _INVALID
    if record is not _INVALID:
        stamp = record.get(time_field) if isinstance(record, dict) else None
        period = fallback
        if type(stamp) in (int, float):
            try:
                period = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m')
            except (OverflowError, OSError, ValueError):
                period = fallback
        text = json.dumps({'payload': record, 'source_offset': offset}, ensure_ascii=False, separators=(',', ':'))
        return period, text.encode('utf-8') + b'\n'
    text = json.dumps({'payload': None, 'raw_b64': base64.b64encode(raw).decode('ascii'), 'source_offset': offset},
                      separators=(',', ':'))
    return fallback, text.encode('utf-8') + b'\n'


# LLM: 先读一块；块内没有 LF（单行超过一块）时按倍数扩大窗口直到找到 LF，窗口不越过快照终点。
# 函数用途: 从偏移处读取至少包含一个完整行的块，返回块及其最后完整行的结束位置。
def _next_block(descriptor: int, offset: int, limit: int) -> tuple[bytes, int]:
    window = _SLICE_READ_CHUNK_BYTES
    while True:
        block = os.pread(descriptor, min(window, limit - offset), offset)
        end = block.rfind(b'\n') + 1
        if end or offset + len(block) >= limit:
            return block, end
        window *= 2


# LLM: 段名 = 源代次摘要 + 原偏移区间：不同代的同区间不会同名（协调器按 relative_path 去重，同名覆盖即丢旧代数据）。
#   同名段已存在时只做比对：字节相同即为重放复用，不同则报冲突、保留已封段；新段写入同目录临时叶 -> 完整写入 -> fsync
#   -> rename -> fsync 目录。
# 函数用途: 发布一个按月目录的封存段并返回协调器回执条目。
def _write_segment(owner_root: Path, archive: tuple[str, ...], prefix: str, tag: str, period: str,
                   lines: list[bytes], first: int, end: int) -> dict:
    relative = Path(*archive, period, f'{prefix}-{tag}-{first:015d}-{end:015d}.jsonl')
    directory = owner_root / relative.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = b''.join(lines)
    entry = {'relative_path': relative.as_posix(), 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data),
             'rows': len(lines), 'period': period, 'first_offset': first, 'end_offset': end}
    try:
        with open(owner_root / relative, 'rb', opener=lambda path, flags: os.open(path, flags | _NOFOLLOW)) as handle:
            same = handle.read() == data
    except FileNotFoundError:
        same = None
    except OSError as exc:
        raise _SegmentConflict(relative.as_posix()) from exc
    if same is False:
        raise _SegmentConflict(relative.as_posix())
    if same:
        return entry
    temporary = directory / f'.{relative.name}.tmp'
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError('short write without progress')
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, owner_root / relative)
    parent = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    return entry


# LLM: 预算（行、字节、单调截止）与让步在每行之前检查，单片至少前进一行；只读热源，任何写只发生在封存目录。
# 函数用途: 通用 JSONL 热源无损封存一片。
def _advance_slice(owner_root, source_parts, archive, prefix, time_field, state, max_rows, max_bytes,
                   deadline, should_yield) -> dict:
    previous = str((state or {}).get('source_generation') or '')
    highwater = int((state or {}).get('source_highwater') or 0)
    try:
        descriptor = os.open(owner_root.joinpath(*source_parts), os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return _receipt('absent', 0, 0)
    except OSError as exc:
        receipt = _receipt(previous or 'unavailable', highwater, highwater)
        receipt.update(complete=False, error={'code': 'source_unreadable', 'message': type(exc).__name__})
        return receipt
    try:
        info = os.fstat(descriptor)
        generation, same = _generation(descriptor, info, previous)
        if same and info.st_size >= highwater:
            generation = previous
        elif same:
            # 同物理文件被原地截短：换一个可区分的代次字符串，从 0 重来。
            generation = f'{generation}:r{highwater}' + ('x' if f'{generation}:r{highwater}' == previous else '')
            highwater = 0
        else:
            highwater = 0
        snapshot_end = max(highwater, _complete_end(descriptor, info.st_size))
        receipt = _receipt(generation, snapshot_end, highwater)
        fallback = datetime.fromtimestamp(info.st_mtime, timezone.utc).strftime('%Y-%m')
        offset, period, lines, first, stop = highwater, None, [], highwater, False
        tag = hashlib.sha256(generation.encode('utf-8')).hexdigest()
        try:
            while offset < snapshot_end and not stop:
                block, end = _next_block(descriptor, offset, snapshot_end)
                if not end:
                    break
                for raw in block[:end - 1].split(b'\n'):
                    # 每行之前检查预算与让步；单片至少封存一行，保证前进。
                    if receipt['rows'] and (receipt['rows'] >= max_rows or receipt['bytes'] >= max_bytes
                                            or time.monotonic() >= deadline):
                        stop = True
                        break
                    if receipt['rows'] and should_yield():
                        receipt['yielded'] = stop = True
                        break
                    line_period, text = _archive_line(raw, offset, time_field, period or fallback)
                    if period is not None and line_period != period:
                        receipt['new_segments'].append(
                            _write_segment(owner_root, archive, prefix, tag, period, lines, first, offset))
                        lines, first = [], offset
                    period = line_period
                    lines.append(text)
                    offset += len(raw) + 1
                    receipt['rows'] += 1
                    receipt['bytes'] += len(raw) + 1
            if lines:
                receipt['new_segments'].append(_write_segment(owner_root, archive, prefix, tag, period, lines, first, offset))
        except _SegmentConflict as exc:
            # 冲突区间不计入本片：高水位停在其起点，已发布的前序段照常回执，已封段原样保留。
            receipt['rows'] -= len(lines)
            receipt['bytes'] -= offset - first
            offset = first
            receipt['error'] = {'code': 'segment_conflict', 'message': str(exc)}
        receipt['source_highwater'] = offset
        receipt['complete'] = offset == snapshot_end
        return receipt
    finally:
        os.close(descriptor)


__all__ = ['advance_audit_archive_slice', 'advance_tools_archive_slice']
