# LLM: owner 主工具索引原先只追加不收缩（正文通道“索引不变”），每次隐式查找都整读全部历史。本模块在 tool_outputs
#   通道内分片把冷行（created_at 早于 tool_output_days、attempt 已终态且结束早于同一截止点、无存活正文包装）移入
#   SHA-256 校验的封存段，主索引只留热行与一切未知行；进度只记在原子替换的清单里，可随时中断续跑；换名在写者锁内完成。
#   主索引换名前先在写者锁外按通道预算可续验证全部待发布封存段的身份、大小、行数与摘要；锁内只补尾并复核身份对。
#   封存段退休同样遵守 Typed MemoryRetentionPolicy（audit_days / legal_hold / legal_hold_task_ids）与规范引用 pin，
#   并在提交删除前复核策略、pin 与段身份代次。读者经 common.tool_output_paths 的清单透明看到封存段；旧版本仍可读主索引。
# 模块用途: 有界压缩 owner 工具输出主索引、验证并发布封存段，以及按策略与引用保护安全退休已封存段。
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

from ..common import nofollow_fs
from ..common.tool_output_paths import (
    TOOL_OUTPUT_SEALED_MANIFEST_NAME,
    TOOL_OUTPUT_SEALED_SEGMENT_RE,
    read_tool_output_index_manifest,
    tool_output_root,
)
from .artifact.offset_index import ARTIFACT_OFFSET_MIN_BYTES, ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
from .artifact.offset_pages import _write_all, discard_retired_offset_pages
from .tool_output_retention import (
    _ENDED_ATTEMPT_STATUSES,
    _attempt_states,
    _instant,
    _pin_error_rows,
)

# 封存段可续验证与扫描单次分块读取的最大字节数，保持单片在通道预算内可跨重启续跑。
_SEGMENT_VERIFY_CHUNK_BYTES = 256 * 1024
# 进程内未完成封存段全文件摘要校验器缓存的最大条目数，防止多 owner 并发时内存无界增长。
_MAX_SEGMENT_VERIFY_CACHE_ENTRIES = 32
# 退休扫描查询运行库任务归属时每批 IN 子句的最大条目数。
_RETIRE_SCAN_DB_BATCH_ENTRIES = 500

_PARTS = ('blobs', 'tool_outputs')
_PRIMARY = 'index.jsonl'
_COMPACT_TMP = '.index.compact.tmp'
_SEALED_TMP = '.index.sealed.tmp'
_MANIFEST_TMP = '.index.sealed.manifest.tmp'
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_LOGGER = logging.getLogger(__name__)
_HEX64_CHARS = frozenset('0123456789abcdef')
_VERIFY_HASHERS_LOCK = threading.Lock()
_VERIFY_HASHERS: OrderedDict[tuple[int, int, str, tuple[int, ...]], tuple[object, int, int]] = OrderedDict()


# 函数用途: 返回目录 FD 下一个叶的 nofollow 身份对，缺失时返回 None。
def _identity(directory: int, name: str) -> list[int] | None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('unsafe tool output index leaf')
    return [info.st_dev, info.st_ino]


# 函数用途: 提取普通单链接文件的五元身份元组 [dev, ino, size, mtime_ns, ctime_ns]。
def _stat_identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


# 函数用途: 向通道报告追加一条有界相对路径错误。
def _append_report_error(report: dict, code: str, name: str | None = None) -> None:
    errors = report['errors']
    if len(errors) >= 16:
        return
    entry = {'code': code}
    if name:
        entry['path'] = '/'.join((*_PARTS, name))
    if entry not in errors:
        errors.append(entry)


# LLM: 清单是压缩进度与段登记的唯一耐久事实；同目录临时叶完整写入并 fsync 后原子替换，再 fsync 目录。
# 函数用途: 原子发布封存段清单。
def _write_manifest(directory: int, manifest: dict) -> None:
    data = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    descriptor = os.open(_MANIFEST_TMP, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o600, dir_fd=directory)
    try:
        _write_all(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(_MANIFEST_TMP, TOOL_OUTPUT_SEALED_MANIFEST_NAME, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)


# LLM: 只允许截短（丢弃崩溃后未登记的尾巴），绝不把短于清单记录的临时叶用零补齐。
# 函数用途: 以 nofollow 方式打开目录 FD 下的临时叶用于写，并截断到清单记录的长度。
def _open_tmp(directory: int, name: str, size: int, *, create: bool) -> int:
    flags = os.O_RDWR | _NOFOLLOW | (os.O_CREAT | os.O_TRUNC if create else 0)
    descriptor = os.open(name, flags, 0o600, dir_fd=directory)
    if os.fstat(descriptor).st_size < size:
        os.close(descriptor)
        raise ValueError('compaction temp file shorter than recorded')
    os.ftruncate(descriptor, size)
    os.lseek(descriptor, size, os.SEEK_SET)
    return descriptor


# LLM: 续跑前核对临时叶仍是普通单链接文件且不短于清单记录（短了说明被外部截断，不能用零填补）。
# 函数用途: 判断临时叶能否从清单记录的长度续写。
def _tmp_ready(directory: int, name: str, size: int) -> bool:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size >= size


# 函数用途: 删除目录 FD 下的普通临时叶，缺失时忽略。
def _discard(directory: int, name: str) -> None:
    try:
        if _identity(directory, name) is not None:
            os.unlink(name, dir_fd=directory)
    except (FileNotFoundError, ValueError):
        pass


# 函数用途: 去掉发布后不再需要的 pending 校验分块摘要字段，保持已发布清单紧凑兼容。
def _clean_segment_entry(item: dict) -> dict:
    return {key: value for key, value in item.items() if key != 'chunks'}


# LLM: 段内容已 fsync；摘要与分块校验摘要从同一 FD 回读计算，段大小受 ARTIFACT_OFFSET_MIN_BYTES 加一行约束，换名后才登记。
# 函数用途: 把当前冷行临时叶封成命名段并返回清单条目。
def _seal(directory: int, descriptor: int, pending: dict, seq: int) -> dict:
    os.fsync(descriptor)
    digest = hashlib.sha256()
    chunks = []
    offset = 0
    while chunk := os.pread(descriptor, _SEGMENT_VERIFY_CHUNK_BYTES, offset):
        digest.update(chunk)
        chunks.append(hashlib.sha256(chunk).hexdigest())
        offset += len(chunk)
    first, last = pending['cold_first'].replace('-', ''), pending['cold_last'].replace('-', '')
    name = f'index.sealed-{first}-{last}-{seq:06d}.jsonl'
    os.replace(_SEALED_TMP, name, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)
    return {
        'name': name,
        'sha256': digest.hexdigest(),
        'size_bytes': offset,
        'rows': pending['cold_rows'],
        'first_day': pending['cold_first'],
        'last_day': pending['cold_last'],
        'chunks': chunks,
    }


# LLM: 冷行要同时满足：可解析时间早于截止点、attempt 有身份、正文包装（若有）已不存在；其余（坏行、无身份、存活正文、
#   未知 attempt）一律留在主索引。attempt 终态由调用方批量核对，这里只返回待核 attempt。因“未到期”或“正文仍在”
#   留下的行返回 ('', 到期/复查时刻) 供清单按日记账；坏行、无身份等永不会变的原因不记账，不会触发重扫。
# 函数用途: 初判一行索引：返回 (attempt_id, 创建日) 待核冷行、('', 到期/复查时刻) 暂留行，或 None（永久留热）。
def _cold_attempt(raw: bytes, directory: int, cutoff: float, days: int, revisit: float) -> tuple[str, object] | None:
    try:
        row = json.loads(raw)
        created = _instant(str(row.get('created_at') or ''))
    except (ValueError, TypeError, AttributeError, OverflowError, UnicodeError):
        return None
    attempt = row.get('attempt_id')
    if not isinstance(attempt, str) or not attempt:
        return None
    if created.timestamp() > cutoff:
        return '', created.timestamp() + days * 86400
    path = row.get('path')
    if path:
        if not isinstance(path, str):
            return None
        name = os.path.basename(path)
        if name in ('', '.', '..'):
            return None
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
            # 正文仍在（未到退休或被引用保护）：保护可能解除，记一个保留期后的复查时刻。
            return '', revisit
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return None
    return attempt, created.date().isoformat()


# LLM: 只处理完整 LF 行；单拍至少一块保证前进，之后按通道字节与时间预算停；attempt 终态每片只做一次只读批查。
# 函数用途: 从清单记录的偏移续读主索引，把热行写入新主索引临时叶、冷行写入段临时叶，满段或追平时封段。
def _copy_slice(directory, source, manifest, budget, days, now, home, report) -> int:
    pending = manifest['pending']
    cutoff = now - days * 86400
    size = os.fstat(source).st_size
    offset, lines = pending['offset'], []
    while offset < size:
        if report['bytes'] and (budget.remaining_ms() <= 0 or budget.exhausted(report['items'], report['bytes'])):
            break
        window = ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
        while True:
            data = os.pread(source, window, offset)
            end = data.rfind(b'\n') + 1
            if end or len(data) < window:
                break
            window *= 2
        if not end:
            break
        chunk = [part + b'\n' for part in data[:end - 1].split(b'\n')]
        lines.extend((line, _cold_attempt(line, directory, cutoff, days, now + days * 86400)) for line in chunk)
        report['bytes'] += end
        report['items'] += 1
        offset += end
    ids = {verdict[0] for _, verdict in lines if verdict is not None and verdict[0]}
    states = _attempt_states(home, ids) if ids else {}
    hot_chunks, cold_chunks, cold_days, due = [], [], [], []
    for line, verdict in lines:
        if verdict is not None and not verdict[0]:
            hot_chunks.append(line)
            due.append((verdict[1], len(line)))
            continue
        state = None if verdict is None or states is None else states.get(verdict[0])
        if state is None or state[0] not in _ENDED_ATTEMPT_STATUSES or not 0 < state[1] <= cutoff:
            hot_chunks.append(line)
            if state is not None and state[0] in _ENDED_ATTEMPT_STATUSES and state[1] > cutoff:
                due.append((state[1] + days * 86400, len(line)))
            elif verdict is not None and (states is None or state is not None):
                # 活跃/unknown attempt、结束时间缺失或权威库暂不可读：保留，但一个保留期后复查（结束最早也要再等这么久）。
                due.append((now + days * 86400, len(line)))
            continue
        cold_chunks.append(line)
        cold_days.append(verdict[1])
    hot_data, cold_data = b''.join(hot_chunks), b''.join(cold_chunks)
    hot = _open_tmp(directory, _COMPACT_TMP, pending['hot_bytes'], create=False)
    try:
        _write_all(hot, hot_data)
        os.fsync(hot)
    finally:
        os.close(hot)
    cold = _open_tmp(directory, _SEALED_TMP, pending['cold_bytes'], create=pending['cold_bytes'] == 0)
    try:
        _write_all(cold, cold_data)
        os.fsync(cold)
        # 两个临时叶的字节都已完整写入并刷盘，此后才推进内存检查点；清单由调用方随后原子发布。
        pending['hot_bytes'] += len(hot_data)
        pending['cold_bytes'] += len(cold_data)
        pending['cold_rows'] += len(cold_days)
        pending['total_cold_rows'] = int(pending.get('total_cold_rows') or 0) + len(cold_days)
        pending['total_cold_bytes'] = int(pending.get('total_cold_bytes') or 0) + len(cold_data)
        if cold_days:
            pending['cold_first'] = min(pending['cold_first'] or min(cold_days), min(cold_days))
            pending['cold_last'] = max(pending['cold_last'], max(cold_days))
        ledger = pending.setdefault('due_bytes', {})
        for moment, length in due:
            bucket = str(math.ceil(moment / 86400) * 86400)
            ledger[bucket] = ledger.get(bucket, 0) + length
        pending['offset'] = offset
        if pending['cold_bytes'] and (pending['cold_bytes'] >= ARTIFACT_OFFSET_MIN_BYTES or offset >= size):
            pending['segments'].append(_seal(directory, cold, pending, manifest['next_seq']))
            manifest['next_seq'] += 1
            pending.update(cold_bytes=0, cold_rows=0, cold_first='', cold_last='')
    finally:
        os.close(cold)
    return size


# 函数用途: 校验 64 位十六进制 SHA-256 字符串格式。
def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX64_CHARS for ch in value)


# 函数用途: 检验待封存段条目基础元数据形状与大小/行数合法性。
def _valid_pending_segment_meta(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    name = item.get('name')
    if not isinstance(name, str) or TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(name) is None:
        return False
    if not _is_hex64(item.get('sha256')):
        return False
    size_bytes, rows = item.get('size_bytes'), item.get('rows')
    return type(size_bytes) is int and size_bytes >= 0 and type(rows) is int and rows >= 0


# 函数用途: 检验段条目携带的可续分块摘要数组是否匹配分块布局。
def _valid_segment_chunks(item: dict) -> bool:
    chunks = item.get('chunks')
    if not isinstance(chunks, list):
        return False
    size_bytes = item['size_bytes']
    expected = (size_bytes + _SEGMENT_VERIFY_CHUNK_BYTES - 1) // _SEGMENT_VERIFY_CHUNK_BYTES if size_bytes > 0 else 0
    return len(chunks) == expected and all(_is_hex64(entry) for entry in chunks)


# 函数用途: 检查待封存覆盖是否完整且证明对象绑定当前 pending 代次与确切段集合。
def _proof_matches_pending(pending: dict, proof: object) -> bool:
    if not isinstance(proof, dict) or proof.get('complete') is not True:
        return False
    if proof.get('gen') != pending.get('gen', 0) or proof.get('offset') != pending.get('offset'):
        return False
    if pending.get('cold_bytes', 0) != 0 or pending.get('cold_rows', 0) != 0:
        return False
    segments = pending.get('segments') or []
    entries = proof.get('segments')
    if not isinstance(entries, list) or len(entries) != len(segments):
        return False
    if 'total_cold_rows' in pending and sum(s.get('rows', -1) for s in segments) != pending['total_cold_rows']:
        return False
    if 'total_cold_bytes' in pending and sum(s.get('size_bytes', -1) for s in segments) != pending['total_cold_bytes']:
        return False
    for seg_item, entry in zip(segments, entries):
        if not _valid_pending_segment_meta(seg_item) or not isinstance(entry, dict) or entry.get('complete') is not True:
            return False
        if (entry.get('name') != seg_item['name'] or entry.get('sha256') != seg_item['sha256']
                or entry.get('size_bytes') != seg_item['size_bytes'] or entry.get('rows') != seg_item['rows']):
            return False
        identity = entry.get('identity')
        if not (isinstance(identity, list) and len(identity) == 5 and all(type(v) is int and v >= 0 for v in identity)):
            return False
    return True


# 函数用途: 记录 pending 校验故障并输出合法受控错误码。
def _record_pending_fault(pending: dict, report: dict, code: str, name: str, identity: list[int] | None) -> str:
    pending['fault'] = {'code': code, 'segment': name, 'identity': identity}
    _append_report_error(report, code, name)
    return 'fault'


# 函数用途: 从进程内验证缓存取出同身份正在计算的全文件 SHA-256 校验器，或在 0 偏移时新建。
def _acquire_verify_hasher(dir_info: os.stat_result, name: str, cur_id: list[int], offset: int):
    key = (dir_info.st_dev, dir_info.st_ino, name, tuple(cur_id))
    with _VERIFY_HASHERS_LOCK:
        cached = _VERIFY_HASHERS.pop(key, None)
    if cached is not None and cached[1] == offset:
        return key, cached[0], cached[2]
    if offset == 0:
        return key, hashlib.sha256(), 0
    return key, None, 0


# 函数用途: 保存未完成段的全文件 SHA-256 校验器到有界进程缓存。
def _store_verify_hasher(key: tuple, hasher, offset: int, rows: int) -> None:
    if hasher is None:
        return
    with _VERIFY_HASHERS_LOCK:
        _VERIFY_HASHERS[key] = (hasher, offset, rows)
        _VERIFY_HASHERS.move_to_end(key)
        while len(_VERIFY_HASHERS) > _MAX_SEGMENT_VERIFY_CACHE_ENTRIES:
            _VERIFY_HASHERS.popitem(last=False)


# 函数用途: 清理一个段对应的进程内校验器缓存。
def _drop_verify_hasher(key: tuple) -> None:
    with _VERIFY_HASHERS_LOCK:
        _VERIFY_HASHERS.pop(key, None)


# 函数用途: 写者锁外快速探测待封存段是否缺失或被外部截断/修改（仅 stat）。
def _quick_stat_pending_segments(directory: int, pending: dict, report: dict) -> bool:
    proof = pending.get('proof')
    identities = {}
    if isinstance(proof, dict) and proof.get('gen') == pending.get('gen', 0):
        for entry in proof.get('segments') or []:
            if isinstance(entry, dict) and isinstance(entry.get('name'), str) and entry.get('identity') is not None:
                identities[entry['name']] = entry['identity']
    for item in pending.get('segments') or []:
        name = item.get('name')
        if not _valid_pending_segment_meta(item):
            _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', str(name or ''), None)
            return False
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name, None)
            return False
        except OSError:
            _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, None)
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, None)
            return False
        cur_id = _stat_identity(info)
        if info.st_size != item['size_bytes'] or (name in identities and identities[name] != cur_id):
            _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
            return False
    return True


# 函数用途: 判断上次记录故障的待封存段是否已被外部恢复（允许回到校验流程）。
def _pending_fault_cleared_by_restore(directory: int, pending: dict) -> bool:
    fault = pending.get('fault')
    if not isinstance(fault, dict):
        return True
    seg_name = fault.get('segment')
    seg_item = next((s for s in pending.get('segments') or [] if s.get('name') == seg_name), None)
    if seg_item is None or not _valid_pending_segment_meta(seg_item):
        return False
    try:
        info = os.stat(seg_name, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != seg_item['size_bytes']:
        return False
    cur_id = _stat_identity(info)
    if fault.get('identity') == cur_id:
        # 自记录故障以来磁盘文件身份从未变化，说明外部尚未恢复。
        return False
    # 文件已恢复或替换为新代次：重置该段在 proof 中的旧状态以便重新校验。
    pending.pop('fault', None)
    proof = pending.get('proof')
    if isinstance(proof, dict):
        proof['complete'] = False
        for entry in proof.get('segments') or []:
            if isinstance(entry, dict) and entry.get('name') == seg_name:
                entry.update(chunk_index=0, verified_bytes=0, verified_rows=0, identity=None, complete=False)
    return True


# LLM: 写者锁外可续验证精确 pending 段集合的大小、行边界、分块/全文 SHA-256 及文件五元身份，进度落盘到 manifest['pending']['proof']。
# 函数用途: 在写者锁外按预算推进 pending 冷封存段完整性证明，返回 'complete' / 'pending' / 'fault'。
def _validate_pending_segments(directory: int, manifest: dict, budget, report: dict) -> str:
    pending = manifest['pending']
    segments = pending.get('segments') or []
    if pending.get('cold_bytes', 0) != 0 or pending.get('cold_rows', 0) != 0:
        name = segments[0]['name'] if segments and isinstance(segments[0], dict) else _PRIMARY
        return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', str(name), None)
    if 'total_cold_rows' in pending and sum(s.get('rows', -1) for s in segments) != pending['total_cold_rows']:
        name = segments[0]['name'] if segments and isinstance(segments[0], dict) else _PRIMARY
        return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', str(name), None)
    if 'total_cold_bytes' in pending and sum(s.get('size_bytes', -1) for s in segments) != pending['total_cold_bytes']:
        name = segments[0]['name'] if segments and isinstance(segments[0], dict) else _PRIMARY
        return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', str(name), None)
    for item in segments:
        if not _valid_pending_segment_meta(item):
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH',
                                         str(item.get('name') or ''), None)

    gen = pending.get('gen', 0)
    specs = [[s['name'], s['sha256'], s['size_bytes'], s['rows']] for s in segments]
    proof = pending.get('proof')
    existing_specs = (
        [[e.get('name'), e.get('sha256'), e.get('size_bytes'), e.get('rows')] for e in proof.get('segments', [])]
        if isinstance(proof, dict) and isinstance(proof.get('segments'), list) else None
    )
    if (not isinstance(proof, dict) or proof.get('gen') != gen
            or proof.get('offset') != pending.get('offset') or existing_specs != specs):
        proof = pending['proof'] = {
            'gen': gen,
            'offset': pending.get('offset', 0),
            'complete': False,
            'segments': [
                {
                    'name': s['name'],
                    'sha256': s['sha256'],
                    'size_bytes': s['size_bytes'],
                    'rows': s['rows'],
                    'chunk_index': 0,
                    'verified_bytes': 0,
                    'verified_rows': 0,
                    'identity': None,
                    'complete': False,
                }
                for s in segments
            ],
        }

    dir_info = os.fstat(directory)
    for seg_item, entry in zip(segments, proof['segments']):
        name = seg_item['name']
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name, None)
        except OSError:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, None)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, None)
        cur_id = _stat_identity(info)
        if info.st_size != seg_item['size_bytes']:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
        if entry.get('complete') is True:
            if entry.get('identity') != cur_id:
                return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
            continue
        if entry.get('identity') is not None and entry.get('identity') != cur_id:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
        entry['identity'] = cur_id

        has_chunks = _valid_segment_chunks(seg_item)
        verified_bytes = int(entry.get('verified_bytes') or 0)
        if not has_chunks and verified_bytes > 0:
            verified_bytes = 0
            entry.update(chunk_index=0, verified_bytes=0, verified_rows=0)

        cache_key, hasher, _ = _acquire_verify_hasher(dir_info, name, cur_id, verified_bytes)
        if not has_chunks and hasher is None:
            verified_bytes = 0
            entry.update(chunk_index=0, verified_bytes=0, verified_rows=0)
            cache_key, hasher, _ = _acquire_verify_hasher(dir_info, name, cur_id, 0)

        try:
            fd = os.open(name, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            _drop_verify_hasher(cache_key)
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name, None)
        except OSError:
            _drop_verify_hasher(cache_key)
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)

        try:
            if _stat_identity(os.fstat(fd)) != cur_id:
                _drop_verify_hasher(cache_key)
                return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
            size_bytes = seg_item['size_bytes']
            while verified_bytes < size_bytes:
                if report['bytes'] and (
                    budget.remaining_ms() <= 0 or budget.exhausted(report['items'], report['bytes'])
                ):
                    _store_verify_hasher(cache_key, hasher, verified_bytes, entry['verified_rows'])
                    return 'pending'
                want = min(_SEGMENT_VERIFY_CHUNK_BYTES, size_bytes - verified_bytes)
                chunk = os.pread(fd, want, verified_bytes)
                if len(chunk) != want:
                    _drop_verify_hasher(cache_key)
                    return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
                if has_chunks:
                    idx = entry['chunk_index']
                    if idx >= len(seg_item['chunks']) or hashlib.sha256(chunk).hexdigest() != seg_item['chunks'][idx]:
                        _drop_verify_hasher(cache_key)
                        return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
                    entry['chunk_index'] = idx + 1
                if hasher is not None:
                    hasher.update(chunk)
                verified_bytes += len(chunk)
                entry['verified_bytes'] = verified_bytes
                entry['verified_rows'] = int(entry['verified_rows']) + chunk.count(b'\n')
                report['bytes'] += len(chunk)
                report['items'] += 1

            # 已读到期望末尾：复核 FD 与目录身份、总行数、尾部换行及全文摘要。
            if _stat_identity(os.fstat(fd)) != cur_id:
                _drop_verify_hasher(cache_key)
                return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
            if entry['verified_rows'] != seg_item['rows']:
                _drop_verify_hasher(cache_key)
                return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
            if size_bytes > 0 and os.pread(fd, 1, size_bytes - 1) != b'\n':
                _drop_verify_hasher(cache_key)
                return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
            if hasher is not None and hasher.hexdigest() != seg_item['sha256']:
                _drop_verify_hasher(cache_key)
                return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
        finally:
            os.close(fd)

        _drop_verify_hasher(cache_key)
        try:
            post = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name, None)
        except OSError:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
        if not stat.S_ISREG(post.st_mode) or post.st_nlink != 1 or _stat_identity(post) != cur_id:
            return _record_pending_fault(pending, report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name, cur_id)
        entry['complete'] = True

    proof['complete'] = True
    return 'complete'


# LLM: 与写者同一 index.jsonl 锁（非阻塞，忙则下片再试）；锁内只补抄尾部原字节、复核源/目标及已验证冷段身份后换名，
#   不在写者临界区做全文件摘要，段在换名瞬间按清单规则可见。
# 函数用途: 主索引追平且冷覆盖证明有效后，在写者锁内补尾、原子换入新主索引并登记段。
def _swap(directory, primary_path: Path, manifest) -> bool:
    from ..common.json_io import locked_json_path

    pending = manifest['pending']
    proof = pending.get('proof')
    if not _proof_matches_pending(pending, proof):
        return False
    expected_identities = {entry['name']: entry['identity'] for entry in proof['segments']}
    with locked_json_path(primary_path, blocking=False):
        try:
            source = os.open(_PRIMARY, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            return False
        try:
            info = os.fstat(source)
            if [info.st_dev, info.st_ino] != pending['src'] or info.st_size < pending['offset']:
                return False
            for seg_item in pending['segments']:
                name = seg_item['name']
                try:
                    seg_info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    pending['fault'] = {'code': 'STORAGE_MIGRATION_SEGMENT_MISSING', 'segment': name, 'identity': None}
                    return False
                except OSError:
                    pending['fault'] = {'code': 'STORAGE_MIGRATION_SEGMENT_MISMATCH', 'segment': name, 'identity': None}
                    return False
                if not stat.S_ISREG(seg_info.st_mode) or seg_info.st_nlink != 1:
                    pending['fault'] = {'code': 'STORAGE_MIGRATION_SEGMENT_MISMATCH', 'segment': name, 'identity': None}
                    return False
                cur_id = _stat_identity(seg_info)
                if cur_id != expected_identities.get(name) or seg_info.st_size != seg_item['size_bytes']:
                    pending['fault'] = {'code': 'STORAGE_MIGRATION_SEGMENT_MISMATCH', 'segment': name, 'identity': cur_id}
                    return False
            hot = _open_tmp(directory, _COMPACT_TMP, pending['hot_bytes'], create=False)
            try:
                offset = pending['offset']
                while chunk := os.pread(source, ARTIFACT_OFFSET_SCAN_CHUNK_BYTES, offset):
                    _write_all(hot, chunk)
                    offset += len(chunk)
                os.fsync(hot)
                size = os.fstat(hot).st_size
                if size != pending['hot_bytes'] + offset - pending['offset']:
                    raise OSError('compaction tail copy incomplete')
            finally:
                os.close(hot)
        finally:
            os.close(source)
        if _identity(directory, _COMPACT_TMP) != pending['dst']:
            return False
        os.replace(_COMPACT_TMP, _PRIMARY, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
        _finish(directory, manifest, size)
    return True


# LLM: 记录新主索引大小（增长摊还基线）与按 UTC 日分桶的到期/复查字节账（安静主索引按保留策略到期后再整理的耐久游标，
#   桶数受保留天数约束）。
# 函数用途: 把进行中压缩的段并入已封存段并发布下次压缩的两个触发基线。
def _finish(directory: int, manifest: dict, size: int) -> None:
    pending = manifest.pop('pending')
    manifest['segments'].extend(_clean_segment_entry(item) for item in pending['segments'])
    manifest['compacted_bytes'] = size
    manifest['due_bytes'] = dict(pending.get('due_bytes') or {})
    _write_manifest(directory, manifest)
    _discard(directory, _SEALED_TMP)
    _discard(directory, _COMPACT_TMP)


# LLM: 源主索引仍在时进行中段的行都还在主索引里，先撤清单再删段；主索引已被未知写者替换时保留段（宁可重复不丢行）。
# 函数用途: 放弃一次无法续跑的压缩并清理临时叶。
def _abandon(directory: int, manifest: dict, primary: list[int] | None) -> None:
    pending = manifest.pop('pending')
    if primary is not None and primary == pending['src']:
        _write_manifest(directory, manifest)
        for item in pending['segments']:
            _discard(directory, item['name'])
    else:
        manifest['segments'].extend(_clean_segment_entry(item) for item in pending['segments'])
        _write_manifest(directory, manifest)
    _discard(directory, _COMPACT_TMP)
    _discard(directory, _SEALED_TMP)


# 函数用途: 返回 owner 留存策略文件规范路径，兼容只含 owner_home_dir 的测试对象。
def _retention_policy_path(request, home: Path) -> Path:
    raw = getattr(request.home, 'owner_retention_json', None)
    return Path(raw) if raw else (home / 'retention.json')


# 函数用途: 安全解析 owner 的规范会话根目录。
def _owner_conversation_roots_safe(home) -> tuple[Path, ...]:
    from ..user_space.storage_lanes import owner_conversation_roots

    if hasattr(home, 'owner_workspace_dir'):
        return owner_conversation_roots(home)
    conv = Path(home.owner_home_dir) / 'conversations'
    return (conv,) if conv.is_dir() else ()


# 函数用途: 计算规范引用视图内容的稳定指纹，用于检测规划与删除或片间的 pin 变更。
def _pins_digest(pins) -> str:
    paths_obj = getattr(pins, 'paths', ())
    exact = sorted(str(item) for item in getattr(paths_obj, 'exact', ()))
    values = sorted(str(item) for item in getattr(paths_obj, 'values', paths_obj))
    ids = sorted(str(item) for item in getattr(pins, 'ids', ()))
    payload = json.dumps({'exact': exact, 'values': values, 'ids': ids}, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


# 函数用途: 打开 owner runtime.db 只读连接用于批量解析 attempt/run 到 task 归属；缺失返回 (None, False)，不可读返回 (None, True)。
def _open_retire_runtime_db(owner_home: Path) -> tuple[sqlite3.Connection | None, bool]:
    from ..io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
    from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_readonly_probe_uri
    from ..runtime_db.schema import runtime_db_path

    try:
        db = None
        for candidate in dict.fromkeys((runtime_db_path(owner_home), owner_home / 'data' / 'runtime.db')):
            try:
                require_plain_sqlite_files(candidate, beneath=owner_home)
            except FileNotFoundError:
                continue
            db = candidate
            break
        if db is None:
            return None, False
        wal, shm = Path(str(db) + '-wal'), Path(str(db) + '-shm')
        if wal.is_symlink() or shm.is_symlink() or (wal.exists() and not shm.is_file()):
            return None, True
        uri = sqlite_readonly_probe_uri(db)
        with close_sqlite_on_error(open_budgeted_sqlite(db, uri, uri=True, timeout=0.05)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            return conn, False
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None, True


# 函数用途: 解析 task_id / conversation_task_id / session_task_ref 是否命中受 hold 任务集合（缺链或坏 JSON 均按受保护处理）。
def _chain_held(task_id: object, conv_task_id: object, metadata_raw: object, held_tasks: frozenset[str]) -> bool:
    if not task_id:
        return True
    try:
        metadata = json.loads(metadata_raw or '{}')
    except (ValueError, TypeError):
        return True
    if not isinstance(metadata, dict):
        return True
    names = {str(task_id or ''), str(conv_task_id or ''), str(metadata.get('session_task_ref') or '')} - {''}
    return bool(names & held_tasks)


# 函数用途: 批量检查一批索引行是否受 legal_hold_task_ids 保护，返回 'clear' / 'held' / 'unreadable'。
def _rows_held_by_task(rows: list[dict], held_tasks: frozenset[str], owner_home: Path, db_cache: dict) -> str:
    if not held_tasks:
        return 'clear'
    need_attempts: set[str] = set()
    need_runs: set[str] = set()
    need_tasks: set[str] = set()
    row_keys: list[tuple[str, str, str]] = []
    for row in rows:
        task_id = row.get('task_id')
        conv_task_id = row.get('conversation_task_id')
        run_id = row.get('run_id')
        attempt_id = row.get('attempt_id')
        if isinstance(task_id, str) and task_id in held_tasks:
            return 'held'
        if isinstance(conv_task_id, str) and conv_task_id in held_tasks:
            return 'held'
        if isinstance(run_id, str) and run_id in held_tasks:
            return 'held'
        a_key = attempt_id if isinstance(attempt_id, str) and attempt_id else ''
        r_key = run_id if isinstance(run_id, str) and run_id else ''
        t_key = task_id if isinstance(task_id, str) and task_id else ''
        ct_key = conv_task_id if isinstance(conv_task_id, str) and conv_task_id else ''
        if not (a_key or r_key or t_key or ct_key):
            # 存在按任务 hold 时，没有任何任务/运行/attempt 身份的行无法证明非受保护，按 fail-closed 保留。
            return 'held'
        if a_key and a_key not in db_cache['attempts']:
            need_attempts.add(a_key)
        if not a_key and r_key and r_key not in db_cache['runs']:
            need_runs.add(r_key)
        if t_key and t_key not in db_cache['tasks']:
            need_tasks.add(t_key)
        row_keys.append((a_key, r_key, t_key))

    if need_attempts or need_runs or need_tasks:
        if db_cache['unreadable']:
            return 'unreadable'
        if db_cache['conn'] is None and not db_cache['missing']:
            conn, unreadable = _open_retire_runtime_db(owner_home)
            if unreadable:
                db_cache['unreadable'] = True
                return 'unreadable'
            if conn is None:
                db_cache['missing'] = True
            else:
                db_cache['conn'] = conn
        conn = db_cache['conn']
        if conn is None:
            if need_attempts or need_runs:
                return 'held'
        else:
            try:
                if need_attempts:
                    ids = sorted(need_attempts)
                    found: dict[str, tuple[object, object, object, object]] = {}
                    for offset in range(0, len(ids), _RETIRE_SCAN_DB_BATCH_ENTRIES):
                        chunk = ids[offset:offset + _RETIRE_SCAN_DB_BATCH_ENTRIES]
                        slots = ','.join('?' for _ in chunk)
                        sql = (
                            'SELECT aa.attempt_id, ar.task_run_id, t.task_id, t.conversation_task_id, tr.metadata_json '
                            'FROM agent_attempts aa '
                            'LEFT JOIN agent_runs ar ON ar.agent_run_id = aa.agent_run_id '
                            'LEFT JOIN task_runs tr ON tr.task_run_id = ar.task_run_id '
                            'LEFT JOIN tasks t ON t.task_id = tr.task_id '
                            f'WHERE aa.attempt_id IN ({slots})'
                        )
                        for a_id, tr_id, t_id, ct_id, meta_raw in conn.execute(sql, chunk):
                            found[str(a_id)] = (tr_id, t_id, ct_id, meta_raw)
                    for a_id in ids:
                        record = found.get(a_id)
                        if record is None or not record[0]:
                            db_cache['attempts'][a_id] = True
                        else:
                            db_cache['attempts'][a_id] = _chain_held(record[1], record[2], record[3], held_tasks)
                if need_runs:
                    ids = sorted(need_runs)
                    grouped: dict[str, list[tuple[object, object, object, object]]] = {}
                    for offset in range(0, len(ids), _RETIRE_SCAN_DB_BATCH_ENTRIES):
                        chunk = ids[offset:offset + _RETIRE_SCAN_DB_BATCH_ENTRIES]
                        slots = ','.join('?' for _ in chunk)
                        sql = (
                            'SELECT ar.run_id, ar.task_run_id, t.task_id, t.conversation_task_id, tr.metadata_json '
                            'FROM agent_runs ar '
                            'LEFT JOIN task_runs tr ON tr.task_run_id = ar.task_run_id '
                            'LEFT JOIN tasks t ON t.task_id = tr.task_id '
                            f'WHERE ar.run_id IN ({slots})'
                        )
                        for r_id, tr_id, t_id, ct_id, meta_raw in conn.execute(sql, chunk):
                            grouped.setdefault(str(r_id), []).append((tr_id, t_id, ct_id, meta_raw))
                    for r_id in ids:
                        entries = grouped.get(r_id)
                        if not entries:
                            db_cache['runs'][r_id] = True
                        else:
                            db_cache['runs'][r_id] = any(
                                not entry[0] or _chain_held(entry[1], entry[2], entry[3], held_tasks)
                                for entry in entries
                            )
                if need_tasks:
                    ids = sorted(need_tasks)
                    grouped_tasks: dict[str, list[tuple[object, object, object]]] = {}
                    for offset in range(0, len(ids), _RETIRE_SCAN_DB_BATCH_ENTRIES):
                        chunk = ids[offset:offset + _RETIRE_SCAN_DB_BATCH_ENTRIES]
                        slots = ','.join('?' for _ in chunk)
                        sql = (
                            'SELECT t.task_id, t.conversation_task_id, tr.metadata_json '
                            'FROM tasks t LEFT JOIN task_runs tr ON tr.task_id = t.task_id '
                            f'WHERE t.task_id IN ({slots})'
                        )
                        for t_id, ct_id, meta_raw in conn.execute(sql, chunk):
                            grouped_tasks.setdefault(str(t_id), []).append((t_id, ct_id, meta_raw))
                    for t_id in ids:
                        entries = grouped_tasks.get(t_id)
                        if not entries:
                            db_cache['tasks'][t_id] = False
                        else:
                            db_cache['tasks'][t_id] = any(
                                _chain_held(entry[0], entry[1], entry[2], held_tasks) for entry in entries
                            )
            except sqlite3.Error:
                db_cache['unreadable'] = True
                return 'unreadable'

    for a_key, r_key, t_key in row_keys:
        if a_key and db_cache['attempts'].get(a_key, True):
            return 'held'
        if not a_key and r_key and db_cache['runs'].get(r_key, True):
            return 'held'
        if t_key and db_cache['tasks'].get(t_key, False):
            return 'held'
    return 'clear'


# 函数用途: 按通道预算可续扫描一个封存段正文，判定是否受 pin 或任务 hold 保护。
def _scan_segment_for_protection(
    directory: int,
    name: str,
    cur_id: list[int],
    start_offset: int,
    pins,
    held_tasks: frozenset[str],
    owner_home: Path,
    db_cache: dict,
    budget,
    report: dict,
) -> tuple[str, int]:
    from ..memory_store.retention_scan import _row_has_pinned_id

    pin_ids = getattr(pins, 'ids', set())
    try:
        fd = os.open(name, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return 'missing', start_offset
    except OSError:
        return 'unreadable', start_offset

    offset = start_offset
    size_bytes = cur_id[2]
    try:
        if _stat_identity(os.fstat(fd)) != cur_id:
            return 'changed', offset
        while offset < size_bytes:
            if report['bytes'] and (
                budget.remaining_ms() <= 0 or budget.exhausted(report['items'], report['bytes'])
            ):
                return 'budget_exhausted', offset
            window = _SEGMENT_VERIFY_CHUNK_BYTES
            while True:
                data = os.pread(fd, window, offset)
                end = data.rfind(b'\n') + 1
                if end or len(data) < window:
                    break
                window *= 2
            if not end:
                # 存在未以换行结尾的残尾，不能把不完整行视作无保护。
                return 'unreadable', offset
            rows = []
            for raw in data[:end - 1].split(b'\n'):
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, TypeError, UnicodeError):
                    return 'unreadable', offset
                if not isinstance(row, dict):
                    return 'unreadable', offset
                if pin_ids and _row_has_pinned_id(row, pin_ids):
                    return 'held', offset
                rows.append(row)
            if held_tasks and rows:
                verdict = _rows_held_by_task(rows, held_tasks, owner_home, db_cache)
                if verdict != 'clear':
                    return verdict, offset
            offset += end
            report['bytes'] += end
            report['items'] += 1
        if _stat_identity(os.fstat(fd)) != cur_id:
            return 'changed', offset
    finally:
        os.close(fd)
    return 'eligible', offset


# 函数用途: 物理删除已在清单移除的到期封存段并清理派生偏移页，返回 (删除条数, 释放字节)。
def _unlink_retired_segment_names(directory: int, root: Path, names: list[str],
                                  expected_identities: dict[str, list[int]] | None = None) -> tuple[int, int]:
    freed = 0
    unlinked: list[str] = []
    for name in sorted(names):
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                continue
            if expected_identities is not None and _stat_identity(info) != expected_identities.get(name):
                continue
            os.unlink(name, dir_fd=directory)
            freed += info.st_size
            unlinked.append(name)
        except FileNotFoundError:
            unlinked.append(name)
    os.fsync(directory)
    if unlinked:
        try:
            discard_retired_offset_pages(root, directory, sorted(unlinked))
        except OSError as exc:
            # 派生页可重建、可删除；清理失败不影响退休结果，下次退休或重建时再处理。
            _LOGGER.debug('retired segment offset pages not removed: %s', type(exc).__name__)
    return len(names), freed


# LLM: 段内都是无存活正文的冷行，且必须满足：① 最末行日期早于有效 audit_days；② owner 策略非 legal_hold 且非 audit_days<=0；
#   ③ 规范引用视图完整且未保护该段路径或段内任何行；④ 段内任何行均不受 legal_hold_task_ids（含 runtime.db 链路）保护。
#   受保护段保留整段并记住当前策略/pin 代次决策，不阻塞其余无关合格段继续退休；证据不全/不可读时延后并可断点续扫；
#   清单移除与 unlink 前再次复核策略、pin 与段身份代次，防查用竞态；支持 pending_unlink 崩溃幂等收尾。
# 函数用途: 在写门内安全退休过期且确认无保护的封存段，返回删除条数与释放字节（段正文字节）。
def _retire_segments(directory: int, manifest: dict, request, audit_days: int, root: Path,
                     budget, report: dict) -> tuple[int, int]:
    from ..memory_store import retention_scan
    from ..memory_store.reference_pins import ReferencePinScanPending, ReferencePinSnapshot

    deleted_total, freed_total = 0, 0
    pending_unlink = manifest.get('pending_unlink')
    if isinstance(pending_unlink, list) and pending_unlink:
        clean_names = [name for name in pending_unlink if isinstance(name, str)
                       and TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(name) is not None]
        if clean_names:
            deleted, freed = _unlink_retired_segment_names(directory, root, clean_names)
            deleted_total += deleted
            freed_total += freed
        manifest.pop('pending_unlink', None)
        _write_manifest(directory, manifest)

    if getattr(request, 'legal_hold', False):
        report.setdefault('deferred_reason', 'legal_hold')
        return deleted_total, freed_total

    live_names = {item.get('name') for item in manifest.get('segments') or [] if isinstance(item, dict)}
    decisions = manifest.get('retire_decisions')
    decisions_dirty = False
    if isinstance(decisions, dict):
        stale = [key for key in decisions if key not in live_names]
        for key in stale:
            decisions.pop(key, None)
            decisions_dirty = True
    scan_state = manifest.get('retire_scan')
    if isinstance(scan_state, dict) and scan_state.get('name') not in live_names:
        manifest.pop('retire_scan', None)
        decisions_dirty = True

    expired = _expired_segments(manifest, request.now, audit_days)
    if not expired:
        if decisions_dirty:
            _write_manifest(directory, manifest)
        return deleted_total, freed_total

    home = Path(request.home.owner_home_dir)
    policy_path = _retention_policy_path(request, home)
    policy, policy_error = retention_scan._load_policy(policy_path)
    if policy_error is not None or policy is None:
        _append_report_error(report, policy_error.error_code if policy_error else 'MEMORY_RETENTION_POLICY_UNREADABLE')
        return deleted_total, freed_total
    if policy.legal_hold:
        report.setdefault('deferred_reason', 'legal_hold')
        return deleted_total, freed_total
    if policy.audit_days <= 0:
        return deleted_total, freed_total
    effective_audit_days = max(audit_days, policy.audit_days)
    expired = _expired_segments(manifest, request.now, effective_audit_days)
    if not expired:
        if decisions_dirty:
            _write_manifest(directory, manifest)
        return deleted_total, freed_total
    policy_fp = retention_scan.file_fingerprint(policy_path)
    if policy_fp in ('missing', 'unreadable'):
        _append_report_error(report, 'MEMORY_RETENTION_POLICY_UNREADABLE')
        return deleted_total, freed_total

    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    try:
        roots = _owner_conversation_roots_safe(request.home)
    except (sqlite3.Error, RuntimeDatabaseDeferred):
        _append_report_error(report, 'runtime_db_unreadable')
        return deleted_total, freed_total
    now_dt = datetime.fromtimestamp(request.now, timezone.utc)
    pin_snapshot = ReferencePinSnapshot(
        request.home,
        roots,
        now_dt,
        retention_scan.current_retention_pins,
        config=getattr(request, 'config', None),
        resumable=True,
    )
    pin_errors: list = []
    try:
        pins, pins_complete = pin_snapshot.current(pin_errors)
    except ReferencePinScanPending:
        if pin_errors:
            _pin_error_rows(pin_errors, report['errors'])
        else:
            report['pending'] = True
            report.setdefault('deferred_reason', ReferencePinScanPending.code)
        return deleted_total, freed_total
    if pin_errors:
        _pin_error_rows(pin_errors, report['errors'])
        if policy.legal_hold_task_ids:
            conn, unreadable = _open_retire_runtime_db(home)
            if conn is not None:
                conn.close()
            if unreadable:
                _append_report_error(report, 'runtime_db_unreadable')
        return deleted_total, freed_total
    if not pins_complete or not getattr(pins, 'complete', True):
        report['pending'] = True
        report.setdefault('deferred_reason', ReferencePinScanPending.code)
        return deleted_total, freed_total

    pin_digest = _pins_digest(pins)
    held_tasks = frozenset(policy.legal_hold_task_ids)
    if not isinstance(decisions, dict):
        decisions = manifest['retire_decisions'] = {}
    pin_ids = getattr(pins, 'ids', set())
    need_row_scan = bool(held_tasks or pin_ids)

    db_cache = {'conn': None, 'attempts': {}, 'runs': {}, 'tasks': {}, 'unreadable': False, 'missing': False}
    eligible: list[tuple[dict, list[int]]] = []
    try:
        for item in expired:
            name = item['name']
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name)
                continue
            except OSError:
                _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name)
                continue
            cur_id = _stat_identity(info)
            if 'size_bytes' in item and info.st_size != item['size_bytes']:
                _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name)
                continue

            cached = decisions.get(name)
            if (isinstance(cached, dict) and cached.get('verdict') == 'held'
                    and cached.get('identity') == cur_id
                    and cached.get('policy_fp') == policy_fp
                    and cached.get('pin_digest') == pin_digest):
                continue

            seg_path = root / name
            if pins.paths.overlaps(seg_path.resolve(strict=False)) or name in pin_ids or seg_path.stem in pin_ids:
                decisions[name] = {
                    'verdict': 'held', 'identity': cur_id, 'policy_fp': policy_fp, 'pin_digest': pin_digest,
                }
                if isinstance(manifest.get('retire_scan'), dict) and manifest['retire_scan'].get('name') == name:
                    manifest.pop('retire_scan', None)
                decisions_dirty = True
                continue

            if not need_row_scan:
                eligible.append((item, cur_id))
                report['items'] += 1
                if budget.exhausted(report['items'], report['bytes']):
                    if len(eligible) < len(expired):
                        report['pending'] = True
                        report.setdefault('deferred_reason', 'segment_retirement_pending')
                    break
                continue

            scan_state = manifest.get('retire_scan')
            if (isinstance(scan_state, dict) and scan_state.get('name') == name
                    and scan_state.get('identity') == cur_id
                    and scan_state.get('policy_fp') == policy_fp
                    and scan_state.get('pin_digest') == pin_digest
                    and type(scan_state.get('offset')) is int
                    and 0 <= scan_state['offset'] <= cur_id[2]):
                start_offset = scan_state['offset']
            else:
                start_offset = 0

            verdict, next_offset = _scan_segment_for_protection(
                directory, name, cur_id, start_offset, pins, held_tasks, home, db_cache, budget, report,
            )
            if verdict == 'budget_exhausted':
                manifest['retire_scan'] = {
                    'name': name, 'identity': cur_id, 'offset': next_offset,
                    'policy_fp': policy_fp, 'pin_digest': pin_digest,
                }
                decisions_dirty = True
                report['pending'] = True
                report.setdefault('deferred_reason', 'segment_retirement_pending')
                break
            if isinstance(manifest.get('retire_scan'), dict) and manifest['retire_scan'].get('name') == name:
                manifest.pop('retire_scan', None)
                decisions_dirty = True
            if verdict == 'missing':
                _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name)
                continue
            if verdict == 'changed':
                _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name)
                continue
            if verdict == 'unreadable':
                code = 'runtime_db_unreadable' if db_cache['unreadable'] else 'MEMORY_RETENTION_PIN_SOURCE_UNREADABLE'
                _append_report_error(report, code, None if db_cache['unreadable'] else name)
                continue
            if verdict == 'held':
                decisions[name] = {
                    'verdict': 'held', 'identity': cur_id, 'policy_fp': policy_fp, 'pin_digest': pin_digest,
                }
                decisions_dirty = True
                continue
            if verdict == 'eligible':
                eligible.append((item, cur_id))
    finally:
        if db_cache['conn'] is not None:
            db_cache['conn'].close()

    if not eligible:
        if decisions_dirty:
            _write_manifest(directory, manifest)
        return deleted_total, freed_total

    # 提交删除前复核策略、pin 来源代次与段磁盘身份，防止规划到提交间隙发生 hold/pin/内容变化。
    latest_policy, latest_error = retention_scan._load_policy(policy_path)
    latest_fp = retention_scan.file_fingerprint(policy_path)
    if (latest_error is not None or latest_policy is None or latest_policy.legal_hold
            or latest_policy.audit_days <= 0 or latest_fp != policy_fp or latest_policy != policy):
        manifest.pop('retire_scan', None)
        decisions.clear()
        _write_manifest(directory, manifest)
        if latest_error is not None:
            _append_report_error(report, latest_error.error_code)
        elif latest_policy is not None and latest_policy.legal_hold:
            report.setdefault('deferred_reason', 'legal_hold')
        else:
            report['pending'] = True
            report.setdefault('deferred_reason', 'segment_retirement_pending')
        return deleted_total, freed_total

    recheck_errors: list = []
    try:
        recheck_pins, recheck_complete = pin_snapshot.current(recheck_errors)
    except ReferencePinScanPending:
        manifest.pop('retire_scan', None)
        decisions.clear()
        _write_manifest(directory, manifest)
        if recheck_errors:
            _pin_error_rows(recheck_errors, report['errors'])
        else:
            report['pending'] = True
            report.setdefault('deferred_reason', ReferencePinScanPending.code)
        return deleted_total, freed_total
    if recheck_errors or not recheck_complete or not getattr(recheck_pins, 'complete', True) or _pins_digest(recheck_pins) != pin_digest:
        manifest.pop('retire_scan', None)
        decisions.clear()
        _write_manifest(directory, manifest)
        if recheck_errors:
            _pin_error_rows(recheck_errors, report['errors'])
        else:
            report['pending'] = True
            report.setdefault('deferred_reason', ReferencePinScanPending.code)
        return deleted_total, freed_total

    confirmed_identities: dict[str, list[int]] = {}
    for item, expected_id in eligible:
        name = item['name']
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISSING', name)
            continue
        except OSError:
            _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _stat_identity(info) != expected_id:
            _append_report_error(report, 'STORAGE_MIGRATION_SEGMENT_MISMATCH', name)
            continue
        confirmed_identities[name] = expected_id

    if not confirmed_identities:
        if decisions_dirty:
            _write_manifest(directory, manifest)
        return deleted_total, freed_total

    names = sorted(confirmed_identities)
    name_set = set(names)
    manifest['segments'] = [item for item in manifest['segments'] if item['name'] not in name_set]
    for name in names:
        decisions.pop(name, None)
    manifest['pending_unlink'] = names
    _write_manifest(directory, manifest)
    deleted, freed = _unlink_retired_segment_names(directory, root, names, expected_identities=confirmed_identities)
    manifest.pop('pending_unlink', None)
    _write_manifest(directory, manifest)
    return deleted_total + deleted, freed_total + freed


# LLM: audit_days<=0 是 owner 策略的“关闭该类别”，此时不退休任何封存段；只比 UTC 日期字符串。
# 函数用途: 返回已超过 audit_days 的封存段条目。
def _expired_segments(manifest: dict, now: float, audit_days: int) -> list[dict]:
    if audit_days <= 0:
        return []
    cutoff = datetime.fromtimestamp(now - audit_days * 86400, timezone.utc).date().isoformat()
    return [item for item in manifest.get('segments') or [] if str(item.get('last_day') or '9999') < cutoff]


# LLM: 增长触发：主索引至少是上次压缩后大小的两倍；到期触发：上轮记账中已到期/到复查时刻的字节至少占主索引一半。
#   两者都要求主索引不小于 ARTIFACT_OFFSET_MIN_BYTES，每轮至多重写一次主索引而换来一半字节的处理，摊还 O(1)；
#   永不会变的保留原因不记账，仍受保护的行每个保留期最多复查一次，不会每片触发整轮重扫。
# 函数用途: 判断是否应开始新一轮主索引压缩。
def _compaction_due(manifest: dict, size: int, now: float) -> bool:
    if size < ARTIFACT_OFFSET_MIN_BYTES:
        return False
    if size >= 2 * int(manifest.get('compacted_bytes') or 0):
        return True
    ledger = manifest.get('due_bytes')
    ready = sum(value for key, value in ledger.items()
                if str(key).isdigit() and type(value) is int and int(key) <= now) if isinstance(ledger, dict) else 0
    return 2 * ready >= size


# LLM: 主索引超过 ARTIFACT_OFFSET_MIN_BYTES 且增长或到期才开新一轮（每字节摊还 O(1) 次重写）；
#   单拍只做一段有界工作，全部写入经 request.run_write 写门；任何身份不符都放弃本轮而不是猜测。
# 函数用途: 在 tool_outputs 通道里推进一次主索引压缩/段退休，返回计量与错误。
def maintain_tool_output_index(request, *, days: int, audit_days: int, budget) -> dict:
    report = {'items': 0, 'bytes': 0, 'deleted_items': 0, 'freed_bytes': 0, 'errors': [], 'pending': False}
    # 能力按模块属性在调用时读取：无 dir_fd 宿主（含测试模拟）安静跳过，不报错误。
    if not nofollow_fs._supports_dir_fd():
        return report
    home = Path(request.home.owner_home_dir)
    try:
        directory = nofollow_fs.open_directory_beneath(home, _PARTS, require_dir_fd=True)
    except FileNotFoundError:
        return report
    except (OSError, ValueError):
        report['errors'].append({'code': 'tool_output_index_unreadable'})
        return report
    try:
        if _due(directory, request, home, request.now, audit_days, report):
            request.run_write(lambda: _advance(directory, request, home, request.now, days, audit_days, budget, report))
    except BlockingIOError:
        report['pending'] = True
    except (OSError, ValueError, KeyError, TypeError):
        report['errors'].append({'code': 'tool_output_index_compaction_failed'})
    finally:
        os.close(directory)
    return report


# LLM: 只读预检，不进写门：有进行中压缩、待清理/待扫段、到期段、清单损坏或主索引越过摊还门槛才需要写；休息期只花几次 stat。
# 函数用途: 判断本片是否有主索引压缩或封存段退休工作。
def _due(directory, request, home, now, audit_days, report: dict | None = None) -> bool:
    manifest = read_tool_output_index_manifest(tool_output_root(home))
    if manifest is None:
        if _identity(directory, TOOL_OUTPUT_SEALED_MANIFEST_NAME) is not None:
            return True
        manifest = {}
    if manifest.get('pending') or manifest.get('pending_unlink') or manifest.get('retire_scan'):
        return True
    if _expired_segments(manifest, now, audit_days):
        if getattr(request, 'legal_hold', False):
            if report is not None:
                report.setdefault('deferred_reason', 'legal_hold')
        else:
            from ..common.json_io import read_json_object_report

            policy_report = read_json_object_report(_retention_policy_path(request, home), context='tool_outputs.due')
            if policy_report.load_error is not None:
                return True
            payload = policy_report.payload
            if payload.get('legal_hold') is True:
                if report is not None:
                    report.setdefault('deferred_reason', 'legal_hold')
            else:
                raw_audit = payload.get('audit_days')
                if not (type(raw_audit) is int and raw_audit <= 0):
                    return True
    try:
        size = os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size
    except FileNotFoundError:
        return False
    return _compaction_due(manifest, size, now)


# 函数用途: 处理已有的 pending 压缩状态（含换名后恢复、段恢复、分片拷贝、锁外校验与锁内换名）。
def _advance_pending(directory, home, now, days, budget, report, manifest, primary) -> None:
    pending = manifest['pending']
    if primary is not None and primary == pending.get('dst'):
        # 换名已发生但尚未完成收尾：绝不盲目丢弃 pending；必须确认全段完整后才转入 segments。
        if pending.get('fault'):
            if not _pending_fault_cleared_by_restore(directory, pending):
                fault = pending['fault']
                _append_report_error(report, fault['code'], fault.get('segment'))
                report['pending'] = True
                return
            _write_manifest(directory, manifest)
        status = _validate_pending_segments(directory, manifest, budget, report)
        if status == 'complete':
            _finish(directory, manifest, os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size)
            report['pending'] = False
            return
        _write_manifest(directory, manifest)
        report['pending'] = True
        return

    if (primary != pending['src'] or _identity(directory, _COMPACT_TMP) != pending['dst']
            or not _tmp_ready(directory, _COMPACT_TMP, pending['hot_bytes'])
            or (pending['cold_bytes'] and not _tmp_ready(directory, _SEALED_TMP, pending['cold_bytes']))):
        _abandon(directory, manifest, primary)
        return

    if pending.get('fault'):
        if not _pending_fault_cleared_by_restore(directory, pending):
            fault = pending['fault']
            _append_report_error(report, fault['code'], fault.get('segment'))
            _abandon(directory, manifest, primary)
            size = os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size
            report['pending'] = _compaction_due(manifest, size, now)
            return
        _write_manifest(directory, manifest)

    if not _quick_stat_pending_segments(directory, pending, report):
        _write_manifest(directory, manifest)
        report['pending'] = True
        return

    report['pending'] = True
    if not pending.get('copy_done'):
        source = os.open(_PRIMARY, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
        try:
            info = os.fstat(source)
            if [info.st_dev, info.st_ino] != pending['src'] or info.st_size < pending['offset']:
                _abandon(directory, manifest, [info.st_dev, info.st_ino])
                report['pending'] = False
                return
            size = _copy_slice(directory, source, manifest, budget, days, now, home, report)
        finally:
            os.close(source)
        if pending['offset'] >= size and pending['cold_bytes'] == 0:
            if not pending['segments']:
                _finish(directory, manifest, size)
                report['pending'] = False
                return
            pending['copy_done'] = True
        _write_manifest(directory, manifest)

    if pending.get('copy_done') and pending['segments']:
        if report['bytes'] and (
            budget.remaining_ms() <= 0 or budget.exhausted(report['items'], report['bytes'])
        ):
            return
        status = _validate_pending_segments(directory, manifest, budget, report)
        _write_manifest(directory, manifest)
        if status != 'complete':
            return
        if _swap(directory, tool_output_root(home) / _PRIMARY, manifest):
            report['pending'] = False
        elif pending.get('fault'):
            _write_manifest(directory, manifest)
            fault = pending['fault']
            _append_report_error(report, fault['code'], fault.get('segment'))


# 函数用途: 写门内执行一次段退休与压缩推进。
def _advance(directory, request, home, now, days, audit_days, budget, report) -> None:
    present = _identity(directory, TOOL_OUTPUT_SEALED_MANIFEST_NAME) is not None
    manifest = read_tool_output_index_manifest(tool_output_root(home))
    if manifest is None:
        if present:
            report['errors'].append({'code': 'tool_output_index_manifest_invalid'})
            return
        manifest = {'version': 1, 'segments': [], 'next_seq': 1, 'compacted_bytes': 0}
    deleted, freed = _retire_segments(directory, manifest, request, audit_days, tool_output_root(home), budget, report)
    report['deleted_items'] += deleted
    report['freed_bytes'] += freed
    if report['pending']:
        return
    primary = _identity(directory, _PRIMARY)
    if manifest.get('pending') is not None:
        _advance_pending(directory, home, now, days, budget, report, manifest, primary)
        return
    if primary is None:
        return
    size = os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size
    if not _compaction_due(manifest, size, now):
        return
    _discard(directory, _SEALED_TMP)
    tmp = _open_tmp(directory, _COMPACT_TMP, 0, create=True)
    os.close(tmp)
    next_gen = int(manifest.get('pending_gen') or 0) + 1
    manifest['pending_gen'] = next_gen
    manifest['pending'] = {
        'gen': next_gen,
        'src': primary,
        'dst': _identity(directory, _COMPACT_TMP),
        'offset': 0,
        'hot_bytes': 0,
        'cold_bytes': 0,
        'cold_rows': 0,
        'total_cold_rows': 0,
        'total_cold_bytes': 0,
        'cold_first': '',
        'cold_last': '',
        'segments': [],
    }
    _write_manifest(directory, manifest)
    _advance_pending(directory, home, now, days, budget, report, manifest, primary)


__all__ = ['maintain_tool_output_index']
