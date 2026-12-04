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
import stat
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

_AUDIT_SOURCE = ('logs', 'audit', 'audit.jsonl')
_AUDIT_ARCHIVE = ('logs', 'audit', 'archive')
# 审计写者在追加锁内、改名之前写入的轮转回执账（见 audit.paths.audit_rotation_journal）。
_AUDIT_ROTATIONS = ('logs', 'audit', '.audit-rotations.jsonl')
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
                          state, max_rows, max_bytes, deadline, should_yield, rotations=_AUDIT_ROTATIONS)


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


def _remounted_file(info, identity, directory_dev) -> bool:
    return (info is not None and info.st_dev == directory_dev and info.st_dev != identity[0]
            and info.st_ino == identity[1] and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


# 追加保留头部长度，已核验的卷重挂载保留原代次及其封存段名。
def _generation(descriptor: int, info, previous: str, directory_dev) -> tuple[str, bool]:
    base = previous.split(':r')[0]
    head_length = min(info.st_size, _GENERATION_HEAD_BYTES)
    parts = base.split(':') if base else []
    identity = _generation_identity(previous)
    if (identity is not None and ((info.st_dev, info.st_ino) == identity
                                  or _remounted_file(info, identity, directory_dev))
            and int(parts[2]) <= info.st_size):
        head_length = int(parts[2])
    digest = hashlib.sha256(os.pread(descriptor, head_length, 0)).hexdigest()
    if (identity is not None and _remounted_file(info, identity, directory_dev)
            and parts[2:] == [str(head_length), digest]):
        # 代次也决定已发布段的文件名，设备号变化后继续使用原逻辑代次。
        return base, True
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


# 函数用途: 读出轮转回执账中自给定偏移起的完整行，返回 [(行尾偏移, 回执或 None)]；账不存在返回 None。
def _rotation_entries(owner_root: Path, rotations: tuple[str, ...], offset: int) -> list | None:
    try:
        descriptor = os.open(owner_root.joinpath(*rotations), os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        size = os.fstat(descriptor).st_size
        data = os.pread(descriptor, max(0, size - offset), offset) if size > offset else b''
    finally:
        os.close(descriptor)
    entries, position = [], offset
    for raw in data.split(b'\n')[:-1]:
        position += len(raw) + 1
        try:
            entry = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            entry = None
        valid = (isinstance(entry, dict) and entry.get('schema') == 'audit_rotation.v1'
                 and isinstance(entry.get('volume'), str) and Path(entry['volume']).name == entry['volume']
                 and all(type(entry.get(key)) is int and entry[key] >= 0 for key in ('dev', 'ino', 'bytes')))
        entries.append((position, entry if valid else None))
    return entries


# 函数用途: 从物理代次字符串取出其首个文件的 (dev, ino)；空、absent 等非物理代次返回 None。
def _generation_identity(generation: str) -> tuple[int, int] | None:
    parts = generation.split(':r')[0].split(':')
    if len(parts) == 4 and all(part.isdigit() for part in parts[:3]):
        return int(parts[0]), int(parts[1])
    return None


# 函数用途: 按名 no-follow 取得审计目录内一个轮转卷的 stat；不存在返回 None。
def _volume_stat(owner_root: Path, source_parts: tuple[str, ...], name: str):
    try:
        return os.stat(owner_root.joinpath(*source_parts[:-1], name), follow_symlinks=False)
    except FileNotFoundError:
        return None


# 函数用途: 核对卷头部摘要与代次字符串一致（升级后首次按旧代锚点接续时防 inode 复用）。
def _anchor_head_matches(owner_root, source_parts, name, previous) -> bool:
    parts = previous.split(':r')[0].split(':')
    descriptor = os.open(owner_root.joinpath(*source_parts[:-1], name), os.O_RDONLY | _NOFOLLOW)
    try:
        return hashlib.sha256(os.pread(descriptor, int(parts[2]), 0)).hexdigest() == parts[3]
    finally:
        os.close(descriptor)


# LLM: 同一代次 = 一条逻辑流：按轮转回执顺序排列的前任卷（已封完的卷折进 base）+ 当前热文件，偏移首尾相接，所以改名后
#   代次与高水位都单调延续，snapshot_end 含所有未封完的卷，卷未封完时不会被判为已追平。tail 是本代末段文件的身份；刚轮转、
#   新热文件尚未出现时为 None，下一个出现的热文件即接续。只认 tail 的回执：卷存在且 dev/ino 相符即以卷实际字节接进逻辑流；
#   写者已记回执、尚未改名（或改名前中断）时热文件仍是原 inode，停在该回执，热文件照常作为末段；前任已不在（显式清理删卷）
#   时按回执字节记入逻辑流，开卷时作为已删除跳过。无保存状态时（升级后首片）以上代锚点为 tail 并核头部摘要；没有锚点
#   （本域首片、旧版 absent）时账里全部回执的卷都还没封过：从账首按序接进逻辑流，迁移开始前已轮转的卷也由本步骤按片补封；
#   热文件缺失时也返回状态，使之后的回执都可接续。
# 函数用途: 推进轮转回执，返回本代逻辑流状态 {'journal_offset','base','volumes','tail','skipped','stale_hot'}；不需要时返回 None。
def _rotation_chain(owner_root, source_parts, rotations, state, previous, hot_info, directory_dev):
    hot = None if hot_info is None else (hot_info.st_dev, hot_info.st_ino)
    saved = ((state or {}).get('domain_state') or {}).get('rotation')
    upgrade = False
    if isinstance(saved, dict):
        rotation = {'journal_offset': int(saved.get('journal_offset') or 0), 'base': int(saved.get('base') or 0),
                    'volumes': [list(item) for item in saved.get('volumes') or ()],
                    'tail': list(saved['tail']) if isinstance(saved.get('tail'), list) else None,
                    'skipped': int(saved.get('skipped') or 0)}
        entries = _rotation_entries(owner_root, rotations, rotation['journal_offset']) or []
    else:
        entries = _rotation_entries(owner_root, rotations, 0)
        if entries is None and hot is not None:
            return None
        entries = entries or []
        anchor = _generation_identity(previous)
        upgrade = anchor is not None
        rotation = {'journal_offset': 0, 'base': 0, 'volumes': [], 'tail': list(anchor) if upgrade else None,
                    'skipped': 0}
    known = {tuple(item[1:3]) for item in rotation['volumes']}
    for index, (position, entry) in enumerate(entries):
        if entry is not None:
            identity = (entry['dev'], entry['ino'])
            tail = rotation['tail']
            if (tail is None or tail[1] == identity[1]) and identity not in known:
                found = _volume_stat(owner_root, source_parts, entry['volume'])
                if (_remounted_file(found, identity, directory_dev) and found.st_size == entry['bytes']
                        or found is not None and (found.st_dev, found.st_ino) == identity):
                    if (tail is not None and tuple(tail) != identity
                            and not _remounted_file(found, tail, directory_dev)):
                        rotation['journal_offset'] = position
                        continue
                    current_identity = (found.st_dev, found.st_ino)
                    if current_identity not in known and not (
                            upgrade and not rotation['volumes'] and not rotation['base']
                            and not _anchor_head_matches(owner_root, source_parts, entry['volume'], previous)):
                        rotation['volumes'].append([entry['volume'], *current_identity, found.st_size])
                        known.add(current_identity)
                        rotation['tail'] = None
                elif (hot == identity or _remounted_file(hot_info, identity, directory_dev)) and (
                        tail is None or tuple(tail) == identity or tuple(tail) == hot
                        or _remounted_file(hot_info, tail, directory_dev)):
                    break
                elif (tail is None or tuple(tail) == identity) and not any(
                        later is not None and (later['dev'], later['ino']) == identity
                        for _later_position, later in entries[index + 1:]):
                    rotation['volumes'].append([entry['volume'], *identity, entry['bytes']])
                    known.add(identity)
                    rotation['tail'] = None
        rotation['journal_offset'] = position
    # 开热文件与读账之间写者改名：本片打开的是已接进逻辑流的前任，不再当热文件读，下片接续新热文件。
    rotation['stale_hot'] = hot is not None and tuple(hot) in known
    if rotation['tail'] is None and hot is not None and not rotation['stale_hot'] or rotation['tail'] is not None and _remounted_file(hot_info, rotation['tail'], directory_dev):
        rotation['tail'] = list(hot)
    return rotation


# LLM: 逻辑偏移跨各分段首尾相接；预算（行、字节、单调截止）与让步在每行之前检查，单片至少前进一行；段可跨卷与热文件边界。
# 函数用途: 从高水位起把各分段 (描述符, 逻辑起点, 物理完整终点) 的完整行封进按月段，返回新的逻辑偏移。
def _archive_parts(owner_root, archive, prefix, tag, time_field, parts, receipt, highwater, fallback,
                   max_rows, max_bytes, deadline, should_yield) -> int:
    offset, period, lines, first, stop = highwater, None, [], highwater, False
    try:
        for descriptor, base, end in parts:
            while base <= offset < base + end and not stop:
                block, block_end = _next_block(descriptor, offset - base, end)
                if not block_end:
                    break
                for raw in block[:block_end - 1].split(b'\n'):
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
            if stop or offset < base + end:
                break
        if lines:
            receipt['new_segments'].append(_write_segment(owner_root, archive, prefix, tag, period, lines, first, offset))
    except _SegmentConflict as exc:
        # 冲突区间不计入本片：高水位停在其起点，已发布的前序段照常回执，已封段原样保留。
        receipt['rows'] -= len(lines)
        receipt['bytes'] -= offset - first
        offset = first
        receipt['error'] = {'code': 'segment_conflict', 'message': str(exc)}
    return offset


# LLM: 预算（行、字节、单调截止）与让步在每行之前检查，单片至少前进一行；只读热源，任何写只发生在封存目录。
#   rotations 给出时（审计域）先按轮转回执把同代前任卷接进逻辑流：改名只换物理文件，不换代次、不丢高水位之上的行。
#   前任卷封完之前热文件被不明替换、原地截短或消失都只停在卷尾；卷封完后才按旧规则换代（替换/截短从 0，消失记 absent）。
# 函数用途: 通用 JSONL 热源无损封存一片。
def _advance_slice(owner_root, source_parts, archive, prefix, time_field, state, max_rows, max_bytes,
                   deadline, should_yield, *, rotations=None) -> dict:
    previous = str((state or {}).get('source_generation') or '')
    highwater = int((state or {}).get('source_highwater') or 0)
    descriptor = None
    try:
        descriptor = os.open(owner_root.joinpath(*source_parts), os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        if rotations is None:
            return _receipt('absent', 0, 0)
    except OSError as exc:
        receipt = _receipt(previous or 'unavailable', highwater, highwater)
        receipt.update(complete=False, error={'code': 'source_unreadable', 'message': type(exc).__name__})
        return receipt
    opened = [] if descriptor is None else [descriptor]
    try:
        info = None if descriptor is None else os.fstat(descriptor)
        try:
            directory_dev = owner_root.joinpath(*source_parts[:-1]).lstat().st_dev
        except FileNotFoundError:
            directory_dev = None
        rotation = (None if rotations is None else
                    _rotation_chain(owner_root, source_parts, rotations, state, previous, info, directory_dev))
        if rotation is not None and rotation.pop('stale_hot'):
            info = None
        parts, base = [], 0
        if rotation is not None:
            base = rotation['base']
            for name, dev, ino, size in rotation['volumes'][:]:
                if not parts and highwater >= base + size:
                    # 已封完的卷折进逻辑起点，状态不随轮转次数增长。
                    rotation['base'] = base = base + size
                    rotation['volumes'].pop(0)
                    continue
                try:
                    volume = os.open(owner_root.joinpath(*source_parts[:-1], name), os.O_RDONLY | _NOFOLLOW)
                except FileNotFoundError:
                    volume = None
                found = None if volume is None else os.fstat(volume)
                if volume is not None:
                    opened.append(volume)
                remounted = _remounted_file(found, (dev, ino), directory_dev)
                if found is None or ((found.st_dev, found.st_ino) != (dev, ino) and not remounted):
                    if parts:
                        break
                    # 卷已被删除（显式清理）：其字节不再可读，高水位越过该卷并计数，不卡住本域。
                    rotation['base'] = base = base + size
                    rotation['volumes'].pop(0)
                    rotation['skipped'] += 1
                    highwater = max(highwater, base)
                    continue
                if found.st_size < size:
                    receipt = _receipt(previous or 'unavailable', highwater, highwater)
                    receipt.update(complete=False, error={'code': 'rotation_volume_truncated', 'message': name})
                    return receipt
                if remounted:
                    rotation['volumes'][len(parts)][1] = found.st_dev
                parts.append((volume, base, size))
                base += size
        tail = None if rotation is None else rotation['tail']
        replaced = info is not None and tail is not None and tail != [info.st_dev, info.st_ino]
        end = None if info is None else _complete_end(descriptor, info.st_size)
        if rotation is not None and not parts and not rotation['volumes'] and (
                replaced or (info is None and (tail is not None or not base))
                or (info is not None and rotation['base'] and base + end < highwater)):
            # 没有待封前任卷：热文件被不明替换/截短即按单文件旧规则换代；消失或从未出现即记 absent，之后的回执仍可接续。
            rotation.update(base=0, tail=None if info is None else [info.st_dev, info.st_ino])
            base = 0
            if info is None:
                receipt = _receipt('absent', 0, 0)
                receipt['domain_state'] = {'rotation': rotation}
                return receipt
        if rotation is not None and (parts or rotation['volumes'] or base):
            if info is not None and not replaced and len(parts) == len(rotation['volumes']):
                parts.append((descriptor, base, end))
            generation = previous
            if _generation_identity(previous) is None:
                if not parts:
                    # 本代尚无可读文件（只跳过了已删除的卷）：仍记 absent，之后的回执照常接续。
                    rotation.update(base=0, volumes=[])
                    receipt = _receipt('absent', 0, 0)
                    receipt['domain_state'] = {'rotation': rotation}
                    return receipt
                # 本代首个文件（前任卷或热文件）定代次；高水位从其逻辑起点开始。
                first = parts[0][0]
                generation, highwater = _generation(first, os.fstat(first), '', directory_dev)[0], parts[0][1]
            snapshot_end = parts[-1][1] + parts[-1][2] if parts else base
        else:
            generation, same = _generation(descriptor, info, previous, directory_dev)
            if same and info.st_size >= highwater:
                generation = previous
            elif same:
                # 同物理文件被原地截短：换一个可区分的代次字符串，从 0 重来。
                generation = f'{generation}:r{highwater}' + ('x' if f'{generation}:r{highwater}' == previous else '')
                highwater = 0
            else:
                highwater = 0
            snapshot_end = max(highwater, end if end is not None else _complete_end(descriptor, info.st_size))
            parts = [(descriptor, 0, snapshot_end)]
        receipt = _receipt(generation, snapshot_end, highwater)
        if rotation is not None:
            receipt['domain_state'] = {'rotation': rotation}
        stamp = info.st_mtime if info is not None else time.time()
        fallback = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m')
        tag = hashlib.sha256(generation.encode('utf-8')).hexdigest()
        offset = _archive_parts(owner_root, archive, prefix, tag, time_field, parts, receipt, highwater, fallback,
                                max_rows, max_bytes, deadline, should_yield)
        receipt['source_highwater'] = offset
        receipt['complete'] = offset == snapshot_end
        return receipt
    finally:
        for handle in opened:
            os.close(handle)
