"""监控修复草稿、已知问题侧账本与提炼草稿维护。"""
from __future__ import annotations

import hashlib
import json
import re
import stat
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from ..common.bounded_read import read_at_most
from . import (
    MAX_ASSET_BYTES,
    _verify_directory_beneath,
    locked_json_path,
    read_bytes_beneath,
    safe_asset_id,
    unlink_file_beneath,
    write_text_atomic_beneath,
)

_HISTORY_KINDS = ('script', 'workflow', 'skill', 'monitor')
_HISTORY_PARTS = ('data', 'asset_evolution')


# LLM: kind和ID是唯一外部路径段，不清洗成另一个身份。
# 函数用途: 校验历史资产身份。
def _identity(kind, asset_id):
    if kind not in _HISTORY_KINDS:
        raise ValueError('invalid asset history kind')
    safe_asset_id(asset_id)


# LLM: 版本和容量不接受bool，不从文字推导版本。
# 函数用途: 校验有下界的整数参数。
def _integer(value, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('invalid history integer')
    return value


# 侧账本沿用原资产锁，回退时仍与旧程序互斥。
@contextmanager
def _asset_lock(owner_home, kind, asset_id, *, blocking: bool = True):
    _identity(kind, asset_id)
    home = Path(owner_home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    parts = (*_HISTORY_PARTS, 'versions', kind)
    parent = _verify_directory_beneath(home, parts, create=True)
    with locked_json_path(parent / f'{asset_id}.json', blocking=blocking):
        yield


# 函数用途: 生成规范JSON。
def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


# LLM: 原子读取整份快照；缺失返回None，权限和范围错误不吞掉。
# 函数用途: 读取历史JSON对象。
def _read_json(owner_home, parts):
    raw = read_bytes_beneath(Path(owner_home), parts, max_bytes=MAX_ASSET_BYTES * 16)
    return None if raw is None else json.loads(raw)


# LLM: 调用方持领域锁，沿datasource原有portable原子写，先刷文件再替换。
# 函数用途: 原子保存一份历史JSON。
def _write_json(owner_home, parts, value):
    write_text_atomic_beneath(Path(owner_home), parts, _canonical(value) + '\n')


# LLM: 时间只用于审计和TTL，不决定资产权限；统一持久化UTC。
# 函数用途: 生成或规范化ISO时间。
def _iso_time(value=None):
    instant = datetime.now(timezone.utc) if value is None else datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError('history timestamp requires a timezone')
    return instant.astimezone(timezone.utc).isoformat()


# LLM: 控制和换行字符移除，Unicode行分隔符也不保留；不解释文本含义。
# 函数用途: 清洗有界单行展示文字。
def _single_line(text, *, limit):
    if not isinstance(text, str):
        raise ValueError('history text must be a string')
    return ' '.join(''.join(char for char in text
                           if not unicodedata.category(char).startswith('C')
                           and char not in '\u2028\u2029').split())[:limit].strip()


# 调用方沿用脚本管理写锁。每个脚本只有一个待确认槽，不读取或覆盖旧版本库的草稿。
def _repair_parts(script_id):
    digest = hashlib.sha256(safe_asset_id(script_id).encode()).hexdigest()
    return ('data', 'asset_evolution', 'script_repairs', digest[:2], digest + '.json')


def _repair_refs(raw, code):
    return {'payload_blob': hashlib.sha256(raw).hexdigest(), 'code_sha256': hashlib.sha256(code.encode()).hexdigest()}


def save_script_repair(home, script_id, payload, code):
    text = json.dumps({'script_id': script_id, 'payload': payload, 'code': code},
                      ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    raw = text.encode()
    if len(raw) > MAX_ASSET_BYTES:
        raise ValueError('修复草稿超过脚本大小上限，未暂存。请精简脚本后再提交。')
    write_text_atomic_beneath(home, _repair_parts(script_id), text)
    return _repair_refs(raw, code)


def read_script_repair(home, script_id):
    raw = read_bytes_beneath(home, _repair_parts(script_id), max_bytes=MAX_ASSET_BYTES)
    if raw is None:
        return None, {}
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get('script_id') != script_id
            or not isinstance(value.get('code'), str) or not isinstance(value.get('payload'), dict)):
        raise ValueError('修复草稿与脚本不符或内容损坏，未修改。请核对当前脚本和监控。')
    code = value['code']
    return {**_repair_refs(raw, code), 'code': code}, value['payload']


def delete_draft(owner_home, kind, asset_id, *, expected) -> bool:
    """脚本管理写锁内只清理本次决定对应的修复草稿，保留旧版本库和后来的提案。"""
    if kind != 'script':
        raise ValueError('仅可清理固定脚本的监控修复草稿')
    current, _ = read_script_repair(owner_home, asset_id)
    if not current or any(current[key] != expected.get(key) for key in ('payload_blob', 'code_sha256')):
        return False
    unlink_file_beneath(owner_home, _repair_parts(asset_id))
    return True


# 资产辅助状态完整扫描后再次扫描的最小间隔秒数。
_ASSET_AUXILIARY_PASS_INTERVAL_SECONDS = 3600.0

# 本片共享实际读取计量；不缓存删除权限或跨片文件事实。
_AUXILIARY_READ_METER = ContextVar('asset_auxiliary_read_meter', default=None)


# LLM: 辅助记录的路径及时间均是数据；缺失/未知schema/未知时间不产生删除授权。
# 函数用途: 为一份辅助记录返回保留理由，None表示有明确到期事实。
def _auxiliary_keep_reason(stem, value, now):
    if not isinstance(value, dict):
        return 'unknown_schema'
    if (value.get('status') != 'DRAFT' or value.get('proposal_id') != stem
            or type(value.get('revision')) is not int or value['revision'] < 1
            or not isinstance(value.get('family_fingerprint'), str)
            or re.fullmatch(r'[0-9a-f]{64}', value['family_fingerprint']) is None
            or not isinstance(value.get('expires_at'), str)):
        return 'not_automatic_draft'
    try:
        expires = datetime.fromisoformat(value['expires_at'].replace('Z', '+00:00'))
        return None if expires.tzinfo is not None and expires <= now else 'not_due'
    except (ValueError, TypeError, OverflowError):
        return 'unknown_schema'


# LLM: 仅追加有界相对路径错误；不暴露资产代码或异常正文。
# 函数用途: 为资产维护回执追加一个错误。
def _auxiliary_error(errors, code, parts=()):
    if len(errors) < 16:
        errors.append({'code': code, **({'path': '/'.join(parts)} if parts else {})})


# LLM: 辅助回执只累计本片事实，不缓存跨片状态。
# 函数用途: 累加保留或竞争原因。
def _auxiliary_skip(receipt, reason):
    receipt['skipped'][reason] = receipt['skipped'].get(reason, 0) + 1


# LLM: 扫描和删除都校验真实普通单链接叶；仅批次首项可跨时间门，字节额度及身份门不放宽。
# 函数用途: 读取一份辅助JSON及用于复核和释放计量的身份。
def _auxiliary_snapshot(home, parts, *, max_bytes=None):
    import os

    from ..common.nofollow_fs import open_readonly_file_beneath

    limit = MAX_ASSET_BYTES * 16 if max_bytes is None else max(0, max_bytes)
    meter = _AUXILIARY_READ_METER.get()
    if meter is not None:
        if meter['budget'].remaining_ms() <= 0 and not meter.get('allow_expired', False):
            raise _AuxiliaryReadError('auxiliary time budget exhausted', 0, budget_exhausted=True)
        limit = min(limit, meter['remaining'])
    descriptor = open_readonly_file_beneath(home, parts)
    with os.fdopen(descriptor, 'rb') as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise _AuxiliaryReadError('unsafe auxiliary record', 0)
        if before.st_size > limit:
            exhausted = meter is not None and meter['remaining'] < meter['budget'].max_bytes
            raise _AuxiliaryReadError('auxiliary record exceeds remaining byte budget', 0, budget_exhausted=exhausted)
        raw = read_at_most(handle, limit)
        if meter is not None:
            meter['bytes'] += len(raw)
            meter['remaining'] -= len(raw)
        after = os.fstat(handle.fileno())
    # LLM: 只比较FD外的单叶身份，不用时间授予删除权限。
    # 函数用途: 提取并发替换检查所需的稳定字段。
    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    if identity(before) != identity(after) or after.st_nlink != 1:
        raise _AuxiliaryReadError('auxiliary identity changed during read', len(raw))
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise _AuxiliaryReadError('invalid auxiliary JSON', len(raw)) from exc
    return value, identity(after)


# LLM: 解析失败仍保存本片实际读到的字节量；不保存原始载荷，超预算预筛可为零读取。
# 类用途: 将坏JSON的已执行读取量传回只读扫描回执。
class _AuxiliaryReadError(ValueError):
    # LLM: byte_count仅来自本地有限FD读取，不接受持久化JSON声明。
    # 函数用途: 记录一个读取失败及其实际字节量。
    def __init__(self, message, byte_count, *, budget_exhausted=False):
        super().__init__(message)
        self.byte_count = byte_count
        self.budget_exhausted = budget_exhausted


# LLM: 原锁内固定目录FD并核对单链接叶身份；unlink成功立即记量，fsync错误不能抹去物理删除事实。
# 函数用途: 删除一个辅助JSON，并将已发生的释放计入原批次。
def _unlink_auxiliary_file(home, parts, identity, result, name):
    import os

    from ..common.nofollow_fs import open_directory_beneath

    parent = open_directory_beneath(home, parts[:-1], require_dir_fd=True)
    try:
        info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        actual = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or actual != identity:
            raise ValueError('auxiliary identity changed before unlink')
        os.unlink(parts[-1], dir_fd=parent)
        result['freed_bytes'] += info.st_size
        result['deleted_items'] += 1
        result['decided'].add(name)
        os.fsync(parent)
    finally:
        os.close(parent)


# LLM: 单次调用只持一把领域锁，复核/删除在run_write内；min_items仅放行首项时间门，锁及字节门不变。
# 函数用途: 执行本片辅助JSON删除批次，不触及blob、版本或锁文件。
def _retire_auxiliary_batch(home, due, now, budget, *, min_items: int = 0):
    from .turn_extractor import retire_expired_extraction_draft

    result = {'decided': set(), 'deleted_items': 0, 'freed_bytes': 0, 'skipped': {}, 'errors': []}
    for index, item in enumerate(due):
        if index >= min_items and budget.remaining_ms() <= 0:
            break
        meter = _AUXILIARY_READ_METER.get()
        if meter is not None and meter['remaining'] < item['identity'][2]:
            result['budget_exhausted'] = True
            break
        if meter is not None:
            meter['allow_expired'] = index < min_items
        parts, stem = item['parts'], item['name'][:-5]
        try:
            freed = retire_expired_extraction_draft(home, stem, now=now, expected_revision=item['value']['revision'])
            if freed:
                result['freed_bytes'] += freed
                result['deleted_items'] += 1
            result['decided'].add(item['name'])
        except BlockingIOError:
            result['skipped']['lock_busy'] = result['skipped'].get('lock_busy', 0) + 1
        except FileNotFoundError:
            result['decided'].add(item['name'])
        except _AuxiliaryReadError as exc:
            if exc.budget_exhausted:
                result['budget_exhausted'] = True
            else:
                _auxiliary_error(result['errors'], 'asset_auxiliary_unreadable', parts)
        except (OSError, ValueError, UnicodeError) as exc:
            extraction_bytes = getattr(exc, 'retired_extraction_bytes', 0)
            if extraction_bytes:
                result['freed_bytes'] += extraction_bytes
                result['deleted_items'] += 1
                result['decided'].add(item['name'])
            _auxiliary_error(result['errors'], 'asset_auxiliary_unlink_failed', parts)
    return result


# LLM: 入口接受冻结DTO；每片至多一次写提交，固定阶段游标不跳锁忙叶，pin每片只取一次并推进首项。
# 只维护提炼草稿。旧阶段的目录游标不得用于其他目录。
def _maintain_asset_auxiliary_slice(request) -> dict:
    from ..memory_store.retention_scan import current_retention_pins
    from ..user_space.directory_paging import _native_directory_supported
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
        _real_directory,
        lane_cycle_generation,
        lane_directory_entry,
        owner_conversation_roots,
        validate_lane_receipt,
    )

    cursor = dict(request.cursor)
    generation = lane_cycle_generation(cursor)
    receipt = {'cursor': cursor, 'complete': True, 'items': 0, 'bytes': 0, 'cycle_generation': generation}
    if request.legal_hold:
        receipt['deferred_reason'] = 'legal_hold'
        return receipt
    if cursor.get('next_pass_at', 0) > request.now:
        return receipt
    if cursor.get('phase') != 'extractions':
        cursor.clear()
        cursor.update(phase='extractions', kind='script')
    if 'directory' not in cursor:
        cursor.pop('after', None)
    cursor.setdefault('after', '')
    cursor['cycle_generation'] = generation
    home = Path(request.home.owner_home_dir)
    receipt.update(errors=[], skipped={}, protected=0, deleted_items=0, freed_bytes=0, backlog=0)
    meter = _AUXILIARY_READ_METER.get()
    budget = (meter['budget'] if meter is not None else
              request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS))
    if budget.exhausted():
        return {**receipt, 'complete': False}
    try:
        parts = ('data', 'asset_extractions')
        if not _real_directory(home, parts):
            generation = lane_cycle_generation(cursor, wrapped=True)
            return {**receipt, 'cursor': {'next_pass_at': request.now + _ASSET_AUXILIARY_PASS_INTERVAL_SECONDS,
                                         'cycle_generation': generation},
                    'complete': True, 'cycle_generation': generation}
        exhausted = False
    except (OSError, ValueError):
        _auxiliary_error(receipt['errors'], 'asset_auxiliary_unreadable')
        receipt.update(complete=False, deferred_reason='asset_auxiliary_unreadable')
        return validate_lane_receipt(receipt)
    now = datetime.fromtimestamp(request.now, timezone.utc)
    due, decided, page = [], set(), []
    position = cursor.get('directory', {})
    # Older retry-only cursors restart from the first entry with a one-candidate budget.
    retry_candidate = isinstance(cursor.get('retry_name'), str) and bool(cursor['retry_name'])
    checked_candidate = False
    while not budget.exhausted(receipt['items'], receipt['bytes']):
        if due and budget.remaining_ms() <= STORAGE_LANE_SLICE_MS / 2:
            break
        if retry_candidate and checked_candidate:
            break
        try:
            name, position, visited, exhausted = lane_directory_entry(
                home, parts, position, require_dir_fd=_native_directory_supported(),
            )
        except (OSError, ValueError):
            _auxiliary_error(receipt['errors'], 'asset_auxiliary_unreadable', parts)
            receipt['deferred_reason'] = 'asset_auxiliary_unreadable'
            break
        receipt['items'] += visited
        identity = position.get('directory_identity')
        if identity and cursor.get('directory', {}).get('directory_identity') != identity:
            cursor.update(directory={'directory_identity': identity})
        if exhausted:
            break
        if name is None or not name.endswith('.json') or not name.startswith('exp_'):
            page.append((None, position))
            continue
        page.append((name, position))
        checked_candidate = True
        if budget.remaining_ms() <= 0:
            break
        leaf_parts = (*parts, name)
        try:
            stem = safe_asset_id(name[:-5])
            value, identity = _auxiliary_snapshot(home, leaf_parts,
                                                  max_bytes=min(budget.max_bytes // 2, budget.max_bytes - receipt['bytes']))
            receipt['bytes'] += identity[2]
            reason = _auxiliary_keep_reason(stem, value, now)
            if reason:
                _auxiliary_skip(receipt, reason)
                decided.add(name)
            else:
                due.append({'parts': leaf_parts, 'name': name, 'value': value, 'identity': identity})
        except FileNotFoundError:
            decided.add(name)
        except BlockingIOError:
            _auxiliary_skip(receipt, 'lock_busy')
        except _AuxiliaryReadError as exc:
            receipt['bytes'] += exc.byte_count
            if exc.budget_exhausted:
                receipt['deferred_reason'] = 'budget_exhausted'
            else:
                _auxiliary_skip(receipt, 'unknown_schema')
                decided.add(name)
        except (OSError, ValueError, UnicodeError):
            _auxiliary_skip(receipt, 'unknown_schema')
            decided.add(name)
    eligible, pin_errors = [], []
    if due:
        pins, _ = current_retention_pins(request.home, owner_conversation_roots(request.home), pin_errors, now=now)
        for item in due:
            path = home.joinpath(*item['parts'])
            reason = None
            if not pins.complete_for(path, pin_errors):
                reason = 'pins_incomplete'
            elif pins.protects(path, pin_errors):
                reason = 'pinned'
            if reason:
                _auxiliary_skip(receipt, reason)
                receipt['protected'] += 1
                decided.add(item['name'])
            else:
                eligible.append(item)
    for error in pin_errors:
        _auxiliary_error(receipt['errors'], str(getattr(error, 'code', None) or 'pins_unreadable'))
    read_room = not eligible or meter is None or meter['remaining'] >= eligible[0]['identity'][2]
    if eligible and not read_room:
        receipt['deferred_reason'] = 'budget_exhausted'
    if eligible and read_room:
        # 写门可换线程，实际复读仍须绑定原片的字节/首项时间额度，并在退出时归还上下文。
        def retire():
            if not pins.still_current():
                return {'decided': set(), 'deleted_items': 0, 'freed_bytes': 0, 'skipped': {'pins_incomplete': len(eligible)}, 'errors': []}
            token = _AUXILIARY_READ_METER.set(meter)
            try:
                return _retire_auxiliary_batch(home, eligible, now, budget, min_items=1)
            finally:
                if meter is not None:
                    meter.pop('allow_expired', None)
                _AUXILIARY_READ_METER.reset(token)

        result = request.run_write(retire)
        decided.update(result['decided'])
        for key in ('deleted_items', 'freed_bytes'):
            receipt[key] = result[key]
        for reason, count in result['skipped'].items():
            receipt['skipped'][reason] = receipt['skipped'].get(reason, 0) + count
        receipt['errors'].extend(result['errors'][:max(0, 16 - len(receipt['errors']))])
        if result.get('budget_exhausted'):
            receipt['deferred_reason'] = 'budget_exhausted'
    for name, resume in page:
        if name is not None and name not in decided:
            break
        cursor['directory'] = resume
        if name is not None:
            cursor['after'] = name
    exhausted = exhausted and all(name is None or name in decided for name, _ in page)
    receipt['complete'] = False
    cursor.pop('retry_name', None)
    if exhausted:
        generation = lane_cycle_generation(cursor, wrapped=True)
        receipt.update(cursor={'next_pass_at': request.now + _ASSET_AUXILIARY_PASS_INTERVAL_SECONDS,
                               'cycle_generation': generation}, complete=True, cycle_generation=generation)
    receipt['backlog'] = sum(item['name'] not in decided for item in due)
    pending = [item['name'] for item in due if item['name'] not in decided]
    if pending and (budget.remaining_ms() <= 0 or receipt.get('deferred_reason') == 'budget_exhausted'):
        receipt['cursor']['retry_name'] = min(pending)
        receipt['deferred_reason'] = 'budget_exhausted'
    return validate_lane_receipt(receipt)


# LLM: ContextVar只绑定本次片；扫描/提交/提炼复读共享实际余额，finally归还上下文，不跨片缓存权限。
# 函数用途: 执行辅助lane并把全部已发生JSON读取统一计入回执。
def maintain_asset_auxiliary_lane(request) -> dict:
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
    )

    budget = request.budget.capped(
        items=getattr(request.config, "retention_scan_slice_entries", STORAGE_LANE_SLICE_ENTRIES),
        size=getattr(request.config, "retention_scan_slice_bytes", STORAGE_LANE_SLICE_BYTES),
        ms=getattr(request.config, "retention_scan_slice_ms", STORAGE_LANE_SLICE_MS),
    )
    meter = {'remaining': budget.max_bytes, 'bytes': 0, 'budget': budget}
    token = _AUXILIARY_READ_METER.set(meter)
    try:
        result = _maintain_asset_auxiliary_slice(request)
        result['bytes'] = meter['bytes']
        return result
    finally:
        _AUXILIARY_READ_METER.reset(token)
