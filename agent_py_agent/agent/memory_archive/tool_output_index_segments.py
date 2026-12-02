# LLM: owner 主工具索引原先只追加不收缩（正文通道“索引不变”），每次隐式查找都整读全部历史。本模块在 tool_outputs
#   通道内分片把冷行（created_at 早于 tool_output_days、attempt 已终态且结束早于同一截止点、无存活正文包装）移入
#   SHA-256 校验的封存段，主索引只留热行与一切未知行；进度只记在原子替换的清单里，可随时中断续跑；换名在写者锁内完成。
#   读者经 common.tool_output_paths 的清单透明看到封存段；旧版本仍可读主索引（热行与存活正文的行都留在主索引）。
# 模块用途: 有界压缩 owner 工具输出主索引、发布封存段，并按 audit_days 退休已封存段。
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from ..common import nofollow_fs
from ..common.tool_output_paths import (
    TOOL_OUTPUT_SEALED_MANIFEST_NAME,
    read_tool_output_index_manifest,
    tool_output_root,
)
from .artifact.offset_index import ARTIFACT_OFFSET_MIN_BYTES, ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
from .tool_output_retention import _ENDED_ATTEMPT_STATUSES, _attempt_states, _instant

_PARTS = ('blobs', 'tool_outputs')
_PRIMARY = 'index.jsonl'
_COMPACT_TMP = '.index.compact.tmp'
_SEALED_TMP = '.index.sealed.tmp'
_MANIFEST_TMP = '.index.sealed.manifest.tmp'
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)


# 函数用途: 返回目录 FD 下一个叶的 nofollow 身份对，缺失时返回 None。
def _identity(directory: int, name: str) -> list[int] | None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('unsafe tool output index leaf')
    return [info.st_dev, info.st_ino]


# LLM: 清单是压缩进度与段登记的唯一耐久事实；同目录临时叶 fsync 后原子替换，再 fsync 目录。
# 函数用途: 原子发布封存段清单。
def _write_manifest(directory: int, manifest: dict) -> None:
    data = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    descriptor = os.open(_MANIFEST_TMP, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o600, dir_fd=directory)
    try:
        os.write(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(_MANIFEST_TMP, TOOL_OUTPUT_SEALED_MANIFEST_NAME, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)


# 函数用途: 以 nofollow 方式打开目录 FD 下的临时叶用于写，并截断到清单记录的长度（丢弃崩溃后未登记的尾巴）。
def _open_tmp(directory: int, name: str, size: int, *, create: bool) -> int:
    flags = os.O_RDWR | _NOFOLLOW | (os.O_CREAT | os.O_TRUNC if create else 0)
    descriptor = os.open(name, flags, 0o600, dir_fd=directory)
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


# LLM: 段内容已 fsync；摘要从同一 FD 回读计算，段大小受 ARTIFACT_OFFSET_MIN_BYTES 加一行约束，换名后才登记。
# 函数用途: 把当前冷行临时叶封成命名段并返回清单条目。
def _seal(directory: int, descriptor: int, pending: dict, seq: int) -> dict:
    os.fsync(descriptor)
    digest = hashlib.sha256()
    offset = 0
    while chunk := os.pread(descriptor, ARTIFACT_OFFSET_SCAN_CHUNK_BYTES, offset):
        digest.update(chunk)
        offset += len(chunk)
    first, last = pending['cold_first'].replace('-', ''), pending['cold_last'].replace('-', '')
    name = f'index.sealed-{first}-{last}-{seq:06d}.jsonl'
    os.replace(_SEALED_TMP, name, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)
    return {'name': name, 'sha256': digest.hexdigest(), 'size_bytes': offset, 'rows': pending['cold_rows'],
            'first_day': pending['cold_first'], 'last_day': pending['cold_last']}


# LLM: 冷行要同时满足：可解析时间早于截止点、attempt 有身份、正文包装（若有）已不存在；其余（坏行、无身份、存活正文、
#   未知 attempt）一律留在主索引。attempt 终态由调用方批量核对，这里只返回待核 attempt。
# 函数用途: 初判一行索引是否可能为冷行，返回待核 attempt_id 或 None（保留为热行）。
def _cold_attempt(raw: bytes, directory: int, cutoff: float) -> tuple[str, str] | None:
    try:
        row = json.loads(raw)
        created = _instant(str(row.get('created_at') or ''))
    except (ValueError, TypeError, AttributeError, OverflowError, UnicodeError):
        return None
    attempt = row.get('attempt_id')
    if not isinstance(attempt, str) or not attempt or created.timestamp() > cutoff:
        return None
    path = row.get('path')
    if path:
        if not isinstance(path, str):
            return None
        name = os.path.basename(path)
        if name in ('', '.', '..'):
            return None
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
            return None
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return None
    return attempt, created.date().isoformat()


# LLM: 只处理完整 LF 行；单拍至少一块保证前进，之后按通道字节与时间预算停；attempt 终态每片只做一次只读批查。
# 函数用途: 从清单记录的偏移续读主索引，把热行写入新主索引临时叶、冷行写入段临时叶，满段或追平时封段。
def _copy_slice(directory, source, manifest, budget, cutoff, home, report) -> int:
    pending = manifest['pending']
    size = os.fstat(source).st_size
    offset, lines = pending['offset'], []
    while offset < size:
        if report['bytes'] and (budget.remaining_ms() <= 0 or report['bytes'] >= budget.max_bytes):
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
        chunk = data[:end].splitlines(keepends=True)
        lines.extend((line, _cold_attempt(line, directory, cutoff)) for line in chunk)
        report['bytes'] += end
        report['items'] += 1
        offset += end
    ids = {verdict[0] for _, verdict in lines if verdict is not None}
    states = _attempt_states(home, ids) if ids else {}
    hot_chunks, cold_chunks = [], []
    for line, verdict in lines:
        state = None if verdict is None or states is None else states.get(verdict[0])
        if state is None or state[0] not in _ENDED_ATTEMPT_STATUSES or not 0 < state[1] <= cutoff:
            hot_chunks.append(line)
            continue
        cold_chunks.append(line)
        pending['cold_rows'] += 1
        pending['cold_first'] = min(pending['cold_first'] or verdict[1], verdict[1])
        pending['cold_last'] = max(pending['cold_last'], verdict[1])
    hot = _open_tmp(directory, _COMPACT_TMP, pending['hot_bytes'], create=False)
    try:
        os.write(hot, b''.join(hot_chunks))
        os.fsync(hot)
    finally:
        os.close(hot)
    cold = _open_tmp(directory, _SEALED_TMP, pending['cold_bytes'], create=pending['cold_bytes'] == 0)
    try:
        os.write(cold, b''.join(cold_chunks))
        pending['hot_bytes'] += sum(map(len, hot_chunks))
        pending['cold_bytes'] += sum(map(len, cold_chunks))
        pending['offset'] = offset
        if pending['cold_bytes'] and (pending['cold_bytes'] >= ARTIFACT_OFFSET_MIN_BYTES or offset >= size):
            pending['segments'].append(_seal(directory, cold, pending, manifest['next_seq']))
            manifest['next_seq'] += 1
            pending.update(cold_bytes=0, cold_rows=0, cold_first='', cold_last='')
    finally:
        os.close(cold)
    return size


# LLM: 与写者同一 index.jsonl 锁（非阻塞，忙则下片再试）；锁内只补抄尾部原字节并换名，段在换名瞬间按清单规则可见。
# 函数用途: 主索引追平后在写者锁内补尾、原子换入新主索引并登记段。
def _swap(directory, primary_path: Path, manifest) -> bool:
    from ..common.json_io import locked_json_path

    pending = manifest['pending']
    with locked_json_path(primary_path, blocking=False):
        source = os.open(_PRIMARY, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
        try:
            info = os.fstat(source)
            if [info.st_dev, info.st_ino] != pending['src'] or info.st_size < pending['offset']:
                return False
            hot = _open_tmp(directory, _COMPACT_TMP, pending['hot_bytes'], create=False)
            try:
                offset = pending['offset']
                while chunk := os.pread(source, ARTIFACT_OFFSET_SCAN_CHUNK_BYTES, offset):
                    os.write(hot, chunk)
                    offset += len(chunk)
                os.fsync(hot)
                size = os.fstat(hot).st_size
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


# 函数用途: 把进行中压缩的段并入已封存段，记录新主索引大小作为下次压缩的摊还基线。
def _finish(directory: int, manifest: dict, size: int) -> None:
    pending = manifest.pop('pending')
    manifest['segments'].extend(pending['segments'])
    manifest['compacted_bytes'] = size
    _write_manifest(directory, manifest)
    _discard(directory, _SEALED_TMP)


# LLM: 源主索引仍在时进行中段的行都还在主索引里，先撤清单再删段；主索引已被未知写者替换时保留段（宁可重复不丢行）。
# 函数用途: 放弃一次无法续跑的压缩并清理临时叶。
def _abandon(directory: int, manifest: dict, primary: list[int] | None) -> None:
    pending = manifest.pop('pending')
    if primary is not None and primary == pending['src']:
        _write_manifest(directory, manifest)
        for item in pending['segments']:
            _discard(directory, item['name'])
    else:
        manifest['segments'].extend(pending['segments'])
        _write_manifest(directory, manifest)
    _discard(directory, _COMPACT_TMP)
    _discard(directory, _SEALED_TMP)


# LLM: 段内都是无存活正文的冷行，最末行日期早于 audit_days 才退休；先改清单再删叶，读者对缺失段按空索引处理。
# 函数用途: 按 audit_days 退休过期封存段，返回删除条数与释放字节。
def _retire_segments(directory: int, manifest: dict, now: float, audit_days: int) -> tuple[int, int]:
    cutoff = datetime.fromtimestamp(now - audit_days * 86400, timezone.utc).date().isoformat()
    expired = [item for item in manifest['segments'] if str(item.get('last_day') or '9999') < cutoff]
    if not expired:
        return 0, 0
    names = {item['name'] for item in expired}
    manifest['segments'] = [item for item in manifest['segments'] if item['name'] not in names]
    _write_manifest(directory, manifest)
    freed = 0
    for name in sorted(names):
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                os.unlink(name, dir_fd=directory)
                freed += info.st_size
        except FileNotFoundError:
            continue
    os.fsync(directory)
    return len(names), freed


# LLM: 主索引超过 ARTIFACT_OFFSET_MIN_BYTES 且至少是上次压缩后大小的两倍才开新一轮（每字节摊还 O(1) 次重写）；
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
        if _due(directory, home, request.now, audit_days):
            request.run_write(lambda: _advance(directory, home, request.now, days, audit_days, budget, report))
    except BlockingIOError:
        report['pending'] = True
    except (OSError, ValueError, KeyError, TypeError):
        report['errors'].append({'code': 'tool_output_index_compaction_failed'})
    finally:
        os.close(directory)
    return report


# LLM: 只读预检，不进写门：有进行中压缩、到期段、清单损坏或主索引越过摊还门槛才需要写；休息期只花几次 stat。
# 函数用途: 判断本片是否有主索引压缩或封存段退休工作。
def _due(directory, home, now, audit_days) -> bool:
    manifest = read_tool_output_index_manifest(tool_output_root(home))
    if manifest is None:
        if _identity(directory, TOOL_OUTPUT_SEALED_MANIFEST_NAME) is not None:
            return True
        manifest = {}
    cutoff = datetime.fromtimestamp(now - audit_days * 86400, timezone.utc).date().isoformat()
    if manifest.get('pending') or any(str(item.get('last_day') or '9999') < cutoff for item in manifest.get('segments') or []):
        return True
    try:
        size = os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size
    except FileNotFoundError:
        return False
    return size >= max(ARTIFACT_OFFSET_MIN_BYTES, 2 * int(manifest.get('compacted_bytes') or 0))


# 函数用途: 写门内执行一次段退休与压缩推进。
def _advance(directory, home, now, days, audit_days, budget, report) -> None:
    present = _identity(directory, TOOL_OUTPUT_SEALED_MANIFEST_NAME) is not None
    manifest = read_tool_output_index_manifest(tool_output_root(home))
    if manifest is None:
        if present:
            report['errors'].append({'code': 'tool_output_index_manifest_invalid'})
            return
        manifest = {'version': 1, 'segments': [], 'next_seq': 1, 'compacted_bytes': 0}
    deleted, freed = _retire_segments(directory, manifest, now, audit_days)
    report['deleted_items'] += deleted
    report['freed_bytes'] += freed
    primary = _identity(directory, _PRIMARY)
    pending = manifest.get('pending')
    if pending is not None:
        if primary is not None and primary == pending['dst']:
            _finish(directory, manifest, os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size)
            return
        if (primary != pending['src'] or _identity(directory, _COMPACT_TMP) != pending['dst']
                or not _tmp_ready(directory, _COMPACT_TMP, pending['hot_bytes'])
                or (pending['cold_bytes'] and not _tmp_ready(directory, _SEALED_TMP, pending['cold_bytes']))):
            _abandon(directory, manifest, primary)
            return
    elif primary is None:
        return
    else:
        size = os.stat(_PRIMARY, dir_fd=directory, follow_symlinks=False).st_size
        if size < max(ARTIFACT_OFFSET_MIN_BYTES, 2 * int(manifest.get('compacted_bytes') or 0)):
            return
        _discard(directory, _SEALED_TMP)
        tmp = _open_tmp(directory, _COMPACT_TMP, 0, create=True)
        os.close(tmp)
        pending = manifest['pending'] = {
            'src': primary, 'dst': _identity(directory, _COMPACT_TMP), 'offset': 0, 'hot_bytes': 0,
            'cold_bytes': 0, 'cold_rows': 0, 'cold_first': '', 'cold_last': '', 'segments': [],
        }
        _write_manifest(directory, manifest)
    report['pending'] = True
    source = os.open(_PRIMARY, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(source)
        if [info.st_dev, info.st_ino] != pending['src'] or info.st_size < pending['offset']:
            _abandon(directory, manifest, [info.st_dev, info.st_ino])
            report['pending'] = False
            return
        size = _copy_slice(directory, source, manifest, budget, now - days * 86400, home, report)
    finally:
        os.close(source)
    _write_manifest(directory, manifest)
    if pending['offset'] >= size and _swap(directory, tool_output_root(home) / _PRIMARY, manifest):
        report['pending'] = False


__all__ = ['maintain_tool_output_index']
