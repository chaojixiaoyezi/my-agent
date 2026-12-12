"""资产草稿、已知问题的共享存储与提炼草稿维护。"""
from __future__ import annotations

import hashlib
import json
import re
import stat
import unicodedata
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (
    MAX_ASSET_BYTES,
    _verify_directory_beneath,
    list_names_beneath,
    locked_json_path,
    read_bytes_beneath,
    safe_asset_id,
    write_text_atomic_beneath,
)
from .asset_metadata import strip_host_managed_metadata

VOLATILE_DESCRIPTOR_KEYS: tuple[str, ...] = (
    'revision', 'scope_layer', 'source_scope', 'workspace_root', 'runtime_summary',
    'last_run_at', 'last_status', 'last_duration_ms', 'run_count',
    'consecutive_failures', 'last_error', 'created_at', 'updated_at',
    'published_at', 'recorded_at',
)
_HISTORY_KINDS = ('script', 'workflow', 'skill', 'monitor')
_HISTORY_PARTS = ('data', 'asset_evolution')


class AssetHistoryError(ValueError):
    """历史存储的结构化失败；不回显载荷或代码。"""

    # LLM: 错误码属于W1合同，调用方按code分支而非解析说明文字。
    # 函数用途: 保存机器可读错误码。
    def __init__(self, code, message=''):
        self.code = code
        super().__init__(code + (': ' + message if message else ''))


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


# LLM: digest只认完整小写十六进制，不允许路径或前缀别名。
# 函数用途: 生成安全blob相对路径。
def _blob_parts(digest):
    if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
        raise ValueError('invalid blob digest')
    return (*_HISTORY_PARTS, 'blobs', digest[:2], digest)


# LLM: 与_AssetStore复用同一线程/进程锁原语；各侧账本共用该资产锁，配额另锁。
# 函数用途: 在受控目录内串行化一个资产的历史操作。
@contextmanager
def _asset_lock(owner_home, kind, asset_id, *, blocking: bool = True):
    _identity(kind, asset_id)
    home = Path(owner_home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    parts = (*_HISTORY_PARTS, 'versions', kind)
    parent = _verify_directory_beneath(home, parts, create=True)
    with locked_json_path(parent / f'{asset_id}.json', blocking=blocking):
        yield


# LLM: JSON序列化唯一且拒绝非有限数值，指纹和blob使用相同字节。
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


# LLM: 通过既有assets符号复用同一二进制writer；延迟导入避免wave2 store hook初始化环。
# 函数用途: 原子保存原始字节，不做编码转换。
def _write_bytes(owner_home, parts, data):
    from .workspace_assets import write_bytes_atomic_beneath

    write_bytes_atomic_beneath(Path(owner_home), parts, data)


# LLM: 只枚举指定集合，缺失视为空；链接及其他IO错误沿原nofollow边界失败。
# 函数用途: 读取一个受控目录的成员名。
def _names(owner_home, parts):
    try:
        return list_names_beneath(Path(owner_home), parts)
    except FileNotFoundError:
        return []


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


# LLM: 内部空行和缩进保持，只有行尾空白、换行表示和末尾空行不影响版本。
# 函数用途: 规范化代码文本。
def normalize_code_text(text: str) -> str:
    return '\n'.join(line.rstrip(' \t') for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n')).rstrip('\n')


# LLM: 内容指纹不是raw blob身份；surrogateescape保持任意原始字节无损区分。
# 函数用途: 为规范化代码计算指纹。
def code_fingerprint(code: bytes | str) -> str:
    text = code.decode('utf-8', errors='surrogateescape') if isinstance(code, bytes) else code
    return 'sha256:' + hashlib.sha256(normalize_code_text(text).encode('utf-8', errors='surrogateescape')).hexdigest()


# LLM: workflow嵌套/平铺传输统一为canonical平铺定义；剥离运行投影，正文和用户字段仍参与版本语义。
# 函数用途: 生成跨Store和显式发布入口一致的可冻结定义副本。
def _payload_copy(payload):
    if not isinstance(payload, Mapping):
        raise ValueError('history payload must be an object')
    descriptor = payload.get('descriptor')
    if isinstance(descriptor, Mapping) and descriptor.get('kind') == 'workflow':
        payload = {**descriptor, **{key: value for key, value in payload.items() if key != 'descriptor'}}
    clean = {key: value for key, value in payload.items() if key not in VOLATILE_DESCRIPTOR_KEYS}
    if clean.get('kind') == 'script':
        for key in ('code', 'entrypoint_path', 'execution_definition_ref'):
            clean.pop(key, None)
    if 'metadata' in clean:
        clean['metadata'] = strip_host_managed_metadata(clean['metadata'])[0]
        for key in ('_run_summary_generation', '_run_summary_spool'):
            clean['metadata'].pop(key, None)
    return json.loads(_canonical(clean))


# LLM: 规范载荷与payload_blob共用序列化，不含运行统计和宿主metadata。
# 函数用途: 为资产定义计算稳定指纹。
def payload_fingerprint(payload: Mapping) -> str:
    return 'sha256:' + hashlib.sha256(_canonical(_payload_copy(payload)).encode('utf-8')).hexdigest()


# LLM: 侧文件是安全单叶名，None表示不存在；大小写别名不允许覆盖同一个物理叶。
# 函数用途: 校验并复制侧文件快照。
def _side_files(side_files):
    if side_files is None:
        return {}
    if not isinstance(side_files, Mapping):
        raise ValueError('side files must be an object')
    clean = {}
    names = set()
    for name, text in side_files.items():
        safe_asset_id(name)
        if name.casefold() in names or text is not None and not isinstance(text, str):
            raise ValueError('invalid side file')
        names.add(name.casefold())
        if text is not None:
            clean[name] = text
    return clean


# LLM: 组合格式是跨分片合同；侧文件排序，删除标记不成为实体内容。
# 函数用途: 计算一份完整资产快照的去重指纹。
def asset_fingerprint(*, payload: Mapping, code: bytes | str | None = None,
                      side_files: Mapping[str, str | None] | None = None) -> str:
    sides = _side_files(side_files)
    code_fp = code_fingerprint(code) if code is not None else ''
    raw = f'code={code_fp}\npayload={payload_fingerprint(payload)}\nside='
    raw += ','.join(f'{name}:{code_fingerprint(sides[name])}' for name in sorted(sides))
    return 'sha256:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


# LLM: 只统计固定blob集合中的规范键，不枚举Owner其他状态；调用方持Owner配额锁。
# 函数用途: 计算Owner已有blob字节数。
def _blob_total_bytes(owner_home):
    total = 0
    for prefix in _names(owner_home, (*_HISTORY_PARTS, 'blobs')):
        if re.fullmatch(r'[0-9a-f]{2}', prefix) is None:
            continue
        parts = (*_HISTORY_PARTS, 'blobs', prefix)
        parent = _verify_directory_beneath(Path(owner_home), parts)
        for name in _names(owner_home, parts):
            if re.fullmatch(r'[0-9a-f]{64}', name) is None or not name.startswith(prefix):
                continue
            info = (parent / name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('invalid blob leaf')
            total += info.st_size
    return total


# LLM: 配额检查和写入共用Owner锁；已存在的相同字节不再次占配额。
# 函数用途: 按原始字节SHA保存blob。
def blob_put(owner_home, data: bytes, *, max_total_bytes: int = 268435456) -> str:
    if not isinstance(data, bytes):
        raise ValueError('blob data must be bytes')
    _integer(max_total_bytes)
    digest = hashlib.sha256(data).hexdigest()
    home = Path(owner_home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = _verify_directory_beneath(home, _HISTORY_PARTS, create=True)
    with locked_json_path(root / '.blob-quota'):
        previous = blob_get(home, digest)
        if previous is not None:
            return digest
        if _blob_total_bytes(home) + len(data) > max_total_bytes:
            raise AssetHistoryError('ASSET_HISTORY_QUOTA_EXCEEDED')
        _write_bytes(home, _blob_parts(digest), data)
    return digest


# LLM: blob损坏和缺失都不能作为另一份代码；缺失返回None，身份损坏明确报错。
# 函数用途: 按完整SHA读取原始blob。
def blob_get(owner_home, sha256: str) -> bytes | None:
    raw = read_bytes_beneath(Path(owner_home), _blob_parts(sha256), max_bytes=MAX_ASSET_BYTES * 16)
    if raw is not None and hashlib.sha256(raw).hexdigest() != sha256:
        raise AssetHistoryError('ASSET_HISTORY_BLOB_MISSING', 'blob digest mismatch')
    return raw

# LLM: 快照所有blob先落盘，缺省code不是空代码；侧文件的删除标记不存blob。
# 函数用途: 冻结定义、代码和侧文件为内容寻址对象。
def _snapshot_blobs(owner_home, payload, code, side_files):
    return {'payload_blob': blob_put(owner_home, _canonical(_payload_copy(payload)).encode('utf-8')),
            'code_sha256': blob_put(owner_home, code) if code is not None else None,
            'side_blobs': {name: blob_put(owner_home, text.encode('utf-8')) for name, text in sorted(side_files.items())}}


# LLM: 草稿可覆盖但不占正式版本；code和side仍只存内容寻址对象。
# 函数用途: 在资产锁内保存一份草稿。
def save_draft(owner_home, kind, asset_id, *, payload: Mapping, code: bytes | None = None,
               side_files: Mapping[str, str | None] | None = None, base_version: int | None = None) -> dict:
    _identity(kind, asset_id)
    if code is not None and not isinstance(code, bytes):
        raise ValueError('draft code must be bytes')
    if base_version is not None:
        _integer(base_version, minimum=1)
    sides = _side_files(side_files)
    fingerprint = asset_fingerprint(payload=payload, code=code, side_files=sides)
    with _asset_lock(owner_home, kind, asset_id):
        previous = get_draft(owner_home, kind, asset_id)
        now = _iso_time()
        draft = {'schema_version': 'asset_draft.v1', 'kind': kind, 'asset_id': asset_id,
                 'base_version': base_version, 'fingerprint': fingerprint,
                 **_snapshot_blobs(owner_home, payload, code, sides),
                 'created_at': previous['created_at'] if previous else now, 'updated_at': now}
        _write_json(owner_home, (*_HISTORY_PARTS, 'drafts', kind, f'{asset_id}.json'), draft)
        return draft


# LLM: 原子读取草稿，不隐式发布或加载任何当前代码。
# 函数用途: 读取一个资产的草稿。
def get_draft(owner_home, kind, asset_id) -> dict | None:
    _identity(kind, asset_id)
    draft = _read_json(owner_home, (*_HISTORY_PARTS, 'drafts', kind, f'{asset_id}.json'))
    if draft is not None and (not isinstance(draft, dict) or draft.get('schema_version') != 'asset_draft.v1'
                              or draft.get('kind') != kind or draft.get('asset_id') != asset_id):
        raise ValueError('invalid asset draft')
    return draft


# LLM: 无法确认时间或结构的对象保留，不把未知当过期。
# 函数用途: 判定一个辅助对象是否超过TTL。
def _expired(value, now, days):
    if not isinstance(value, Mapping):
        return False
    timestamp = value.get('updated_at') or value.get('created_at') or value.get('recorded_at')
    try:
        instant = datetime.fromisoformat(_iso_time(timestamp)) if isinstance(timestamp, str) else None
    except (ValueError, TypeError):
        return False
    return instant is not None and instant + timedelta(days=days) <= now



# 资产辅助状态完整扫描后再次扫描的最小间隔秒数。
_ASSET_AUXILIARY_PASS_INTERVAL_SECONDS = 3600.0

# 本片共享实际读取计量；不缓存删除权限或跨片文件事实。
_AUXILIARY_READ_METER = ContextVar('asset_auxiliary_read_meter', default=None)


# LLM: 辅助记录的路径及时间均是数据；缺失/未知schema/未知时间不产生删除授权。
# 函数用途: 为一份辅助记录返回保留理由，None表示有明确到期事实。
def _auxiliary_keep_reason(home, phase, kind, stem, value, now):
    if not isinstance(value, dict):
        return 'unknown_schema'
    if phase == 'requests':
        if value.get('schema_version') != 'asset_evolution_request.v1' or value.get('run_id') != stem:
            return 'unknown_schema'
        if not value.get('result'):
            return 'request_unprocessed'
        return None if _expired(value, now, 14) else 'not_due'
    if phase == 'drafts':
        if (value.get('schema_version') != 'asset_draft.v1' or value.get('kind') != kind
                or value.get('asset_id') != stem):
            return 'unknown_schema'
        if not _expired(value, now, 14):
            return 'not_due'
        return 'publication_pending' if _auxiliary_pending_exists(home, kind, stem) else None
    if phase == 'candidates':
        if value.get('schema_version') != 'asset_evolution_candidate.v1' or value.get('candidate_id') != stem:
            return 'unknown_schema'
        return None if _expired(value, now, 30) else 'not_due'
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


# LLM: 任意现存pending都只增加保护；无需解析JSON取得删除权，损坏/未知内容同样保留。
# 函数用途: 用rooted只读FD检查pending存在性，避免旧读取器越过本片字节预算。
def _auxiliary_pending_exists(home, kind, stem):
    import os

    from ..common.nofollow_fs import open_readonly_file_beneath

    try:
        descriptor = open_readonly_file_beneath(home, (*_HISTORY_PARTS, 'pending', kind, f'{stem}.json'))
    except FileNotFoundError:
        return False
    os.close(descriptor)
    return True


# LLM: 仅追加有界相对路径错误；不暴露资产代码或异常正文。
# 函数用途: 为资产维护回执追加一个错误。
def _auxiliary_error(errors, code, parts=()):
    if len(errors) < 16:
        errors.append({'code': code, **({'path': '/'.join(parts)} if parts else {})})


# LLM: 辅助回执只累计本片事实，不缓存跨片状态。
# 函数用途: 累加保留或竞争原因。
def _auxiliary_skip(receipt, reason):
    receipt['skipped'][reason] = receipt['skipped'].get(reason, 0) + 1


def _auxiliary_window(home, cursor, budget, receipt):
    from ..user_space.directory_paging import _native_directory_supported
    from ..user_space.storage_lanes import lane_directory_entry

    phase = cursor.get("phase", "requests")
    kind = cursor.get("kind", "script")
    if phase not in ("requests", "drafts", "candidates", "extractions") or kind not in _HISTORY_KINDS:
        raise ValueError("invalid asset auxiliary cursor")
    parts = (("data", "asset_extractions") if phase == "extractions" else
             (*_HISTORY_PARTS, phase) if phase == "requests" else (*_HISTORY_PARTS, phase, kind))
    if phase != "candidates":
        return parts, False

    asset_id = cursor.get("asset_id")
    if asset_id is None:
        if budget.exhausted(receipt["items"], receipt["bytes"]):
            return None, False
        # 有原生目录流时保持严格枚举；没有（如Windows）时走共享的有界便携重放，不让lane卡在首个阶段。
        asset_id, resume, visited, complete = lane_directory_entry(
            home, parts, cursor.get("parent_directory", {}), require_dir_fd=_native_directory_supported(),
        )
        receipt["items"] += visited
        if complete:
            return None, True
        cursor["parent_directory"] = resume
        if asset_id is None:
            return None, False
        try:
            safe_asset_id(asset_id)
            parent = _verify_directory_beneath(home, parts)
            if not stat.S_ISDIR((parent / asset_id).lstat().st_mode):
                raise ValueError("candidate member is not a directory")
        except (ValueError, FileNotFoundError):
            _auxiliary_skip(receipt, "unknown_schema")
            return None, False
        cursor.update(asset_id=asset_id, after=asset_id + "/")

    safe_asset_id(asset_id)
    return (*parts, asset_id), False


# LLM: 只在集合已穷尽时前进阶段/种类；不更动既有history发布及blob算法。
# 函数用途: 计算辅助通道的下一集合续点。
def _auxiliary_next_cursor(cursor, now):
    phase = cursor.get('phase', 'requests')
    kind = cursor.get('kind', 'script')
    if phase == 'requests':
        return {'phase': 'drafts', 'kind': 'script', 'after': ''}, False
    if phase in ('drafts', 'candidates'):
        index = _HISTORY_KINDS.index(kind)
        if index + 1 < len(_HISTORY_KINDS):
            return {'phase': phase, 'kind': _HISTORY_KINDS[index + 1], 'after': ''}, False
        return {'phase': 'candidates' if phase == 'drafts' else 'extractions', 'kind': 'script', 'after': ''}, False
    return {'next_pass_at': now + _ASSET_AUXILIARY_PASS_INTERVAL_SECONDS}, True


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
        raw = handle.read(limit)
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
def _retire_auxiliary_batch(home, phase, kind, due, now, budget, *, min_items: int = 0):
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
            if phase == 'extractions':
                from .turn_extractor import retire_expired_extraction_draft

                freed = retire_expired_extraction_draft(home, stem, now=now, expected_revision=item['value']['revision'])
            else:
                lock = (_asset_lock(home, kind, stem, blocking=False) if phase == 'drafts'
                        else locked_json_path(home.joinpath(*parts), blocking=False))
                with lock:
                    value, identity = _auxiliary_snapshot(home, parts, max_bytes=item['identity'][2])
                    if value != item['value'] or identity != item['identity']:
                        reason = 'identity_changed'
                    else:
                        reason = _auxiliary_keep_reason(home, phase, kind, stem, value, now)
                    freed = 0
                    if reason is None:
                        _unlink_auxiliary_file(home, parts, identity, result, item['name'])
                    else:
                        result['skipped'][reason] = result['skipped'].get(reason, 0) + 1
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
# 函数用途: 分片清理已处理演进请求、过期草稿/候选和到期自动提炼草稿。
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
    if not any(key in cursor for key in ('directory', 'parent_directory', 'asset_id')):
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
        if not any(_real_directory(home, ('data', name)) for name in ('asset_evolution', 'asset_extractions')):
            next_cursor, complete = _auxiliary_next_cursor({'phase': 'extractions'}, request.now)
            generation = lane_cycle_generation(cursor, wrapped=True)
            return {**receipt, 'cursor': {**next_cursor, 'cycle_generation': generation},
                    'complete': complete, 'cycle_generation': generation}
        parts, exhausted = _auxiliary_window(home, cursor, budget, receipt)
    except (OSError, ValueError):
        _auxiliary_error(receipt['errors'], 'asset_auxiliary_unreadable')
        receipt.update(complete=False, deferred_reason='asset_auxiliary_unreadable')
        return validate_lane_receipt(receipt)
    phase, kind = cursor.get('phase', 'requests'), cursor.get('kind', 'script')
    now = datetime.fromtimestamp(request.now, timezone.utc)
    due, decided, page = [], set(), []
    position = cursor.get('directory', {})
    # Older retry-only cursors restart from the first entry with a one-candidate budget.
    retry_candidate = isinstance(cursor.get('retry_name'), str) and bool(cursor['retry_name'])
    checked_candidate = False
    while parts is not None and not budget.exhausted(receipt['items'], receipt['bytes']):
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
            # Bind the start checkpoint to this phase's actual directory before any decision.
            cursor.update(phase=phase, kind=kind, directory={'directory_identity': identity})
        if exhausted:
            break
        if name is None or not name.endswith('.json') or (phase == 'extractions' and not name.startswith('exp_')):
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
            reason = _auxiliary_keep_reason(home, phase, kind, stem, value, now)
            if reason:
                _auxiliary_skip(receipt, reason)
                if reason == 'publication_pending':
                    receipt['protected'] += 1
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
            token = _AUXILIARY_READ_METER.set(meter)
            try:
                return _retire_auxiliary_batch(home, phase, kind, eligible, now, budget, min_items=1)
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
            cursor['after'] = (cursor['asset_id'] + '/' if phase == 'candidates' else '') + name
    exhausted = exhausted and all(name is None or name in decided for name, _ in page)
    receipt['complete'] = False
    cursor.pop('retry_name', None)
    if exhausted:
        if phase == 'candidates' and 'asset_id' in cursor:
            cursor['after'] = cursor.pop('asset_id')
            cursor.pop('directory', None)
        else:
            next_cursor, complete = _auxiliary_next_cursor(cursor, request.now)
            if complete:
                generation = lane_cycle_generation(cursor, wrapped=True)
            receipt.update(cursor={**next_cursor, 'cycle_generation': generation}, complete=complete,
                           cycle_generation=generation)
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
