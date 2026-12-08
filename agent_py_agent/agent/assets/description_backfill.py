"""资产描述重写请求队列：记下"这个资产的描述应由模型（重新）写一遍"，由 R3 回填维护遍历按批处理。

叶子模块：只依赖标准库、common 层 nofollow 文件原语与 W1 的用途常量，任何切片都可以惰性导入而不形成导入环。
存储：<owner_home>/data/asset_description_requests/<sha256(kind, id) 前 40 位>.json，一个资产一个文件，
  {"schema_version": "asset_description_request.v1", "kind", "id", "purpose", "reason", "requested_at", "attempts"}。
  同一资产重复请求只覆盖同一个文件（幂等），用途和原因都没变时不重写；每个 owner 最多排 DESCRIPTION_REQUEST_MAX_FILES 个，
  满了丢弃新请求。写入用同目录临时文件原子替换，不建锁、不建锁文件；旧版本不认识这个目录，回退后原样保留。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

from ..common.nofollow_fs import (
    list_names_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_text_atomic_beneath,
)
from .description_generator import DESCRIPTION_PURPOSES

_LOGGER = logging.getLogger(__name__)
_REQUEST_DIR = ('data', 'asset_description_requests')
_REQUEST_SCHEMA = 'asset_description_request.v1'
DESCRIPTION_REQUEST_KINDS = ('monitor', 'workflow', 'script', 'skill')
# 每个 owner 最多排队的描述重写请求数；满了以后新的请求直接丢弃。
DESCRIPTION_REQUEST_MAX_FILES = 64
# 一个请求最多尝试几次（模型失败、资产正在被改都算一次），之后丢弃。
DESCRIPTION_REQUEST_ATTEMPTS_COUNT = 3
# 请求原因最多保留的字符数。
DESCRIPTION_REQUEST_REASON_MAX_SIZE = 200
# 单个请求文件读取的字节上限。
_REQUEST_MAX_BYTES = 4096


# LLM: 接受 owner 根路径、字符串、带 owner_home_dir 的 HomePaths 或带 home_dir 的 OwnerHomeResult；不创建目录。
# 函数用途: 把调用方给的 owner_home 统一成绝对路径。
def owner_root(owner_home) -> Path:
    home = getattr(owner_home, 'owner_home_dir', None) or getattr(owner_home, 'home_dir', None) or owner_home
    if not isinstance(home, (str, Path)) or not str(home):
        raise TypeError('owner_home 必须是 owner 根路径或 HomePaths')
    return Path(home).absolute()


# LLM: 文件名只由 (kind, id) 的哈希决定，资产 ID（含中文 skill 名）不进路径；ID 只核长度与控制字符。
# 函数用途: 校验请求参数并返回请求文件的相对路径片段。
def _request_parts(kind, asset_id) -> tuple[str, ...]:
    if kind not in DESCRIPTION_REQUEST_KINDS:
        raise ValueError('ASSET_KIND_INVALID: kind 只能是 monitor、workflow、script 或 skill')
    if (not isinstance(asset_id, str) or not 1 <= len(asset_id) <= 128 or '/' in asset_id or '\\' in asset_id
            or any(ord(char) < 32 for char in asset_id)):
        raise ValueError('INVALID_SCHEMA: asset_id 必须是 1～128 字的资产 ID')
    digest = hashlib.sha256(f'{kind}\0{asset_id}'.encode()).hexdigest()[:40]
    return (*_REQUEST_DIR, digest + '.json')


# LLM: 有界 nofollow 读；缺失、损坏、超限、形状不符都按"没有请求"返回 None，读路径不抛错。
# 函数用途: 读取一个请求文件。
def _read_request(home: Path, parts) -> dict | None:
    try:
        raw = read_bytes_beneath(home, parts, max_bytes=_REQUEST_MAX_BYTES)
        payload = json.loads(raw) if raw is not None else None
    except (OSError, ValueError, UnicodeError):
        return None
    if (not isinstance(payload, dict) or payload.get('schema_version') != _REQUEST_SCHEMA
            or payload.get('kind') not in DESCRIPTION_REQUEST_KINDS or not isinstance(payload.get('id'), str)
            or payload.get('purpose') not in DESCRIPTION_PURPOSES):
        return None
    attempts = payload.get('attempts')
    requested_at = payload.get('requested_at')
    if type(attempts) is not int or attempts < 0 or type(requested_at) not in (int, float):
        return None
    return payload


# LLM: 同目录临时文件刷盘后原子替换；不建锁。
# 函数用途: 写入一个请求文件。
def _write_request(home: Path, parts, payload: dict) -> None:
    write_text_atomic_beneath(home, parts, json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n')


# LLM: S5 等调用方的合同入口：幂等（同一资产同一用途和原因不重写）、每个 owner 有界；参数不合法抛 ValueError
#   （错误码开头），磁盘写失败只记调试日志并返回，不能挡住调用方的主流程。只登记，不调用模型、不改描述。
# 函数用途: 登记一个资产的描述需要由模型（重新）写一遍。
def request_description(owner_home, kind, asset_id, *, purpose='promotion', reason='') -> None:
    parts = _request_parts(kind, asset_id)
    if purpose not in DESCRIPTION_PURPOSES:
        raise ValueError('INVALID_SCHEMA: purpose 只能是 ' + '、'.join(DESCRIPTION_PURPOSES))
    reason = ' '.join(reason.split())[:DESCRIPTION_REQUEST_REASON_MAX_SIZE] if isinstance(reason, str) else ''
    home = owner_root(owner_home)
    current = _read_request(home, parts)
    if current is not None and current.get('purpose') == purpose and current.get('reason', '') == reason:
        return
    try:
        if current is None and len(list_names_beneath(home, _REQUEST_DIR)) >= DESCRIPTION_REQUEST_MAX_FILES:
            _LOGGER.debug('ASSET_DESCRIPTION_REQUEST_QUEUE_FULL')
            return
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        _LOGGER.debug('ASSET_DESCRIPTION_REQUEST_QUEUE_UNREADABLE', exc_info=True)
        return
    try:
        _write_request(home, parts, {'schema_version': _REQUEST_SCHEMA, 'kind': kind, 'id': asset_id,
                                     'purpose': purpose, 'reason': reason, 'requested_at': round(time.time(), 3),
                                     'attempts': 0})
    except (OSError, ValueError):
        _LOGGER.debug('ASSET_DESCRIPTION_REQUEST_WRITE_FAILED', exc_info=True)


# LLM: 只读；目录最多 DESCRIPTION_REQUEST_MAX_FILES 个文件（超出的也只读这么多），按登记时间、kind、id 排序。
# 函数用途: 列出本 owner 待处理的描述重写请求。
def pending_requests(owner_home, *, limit=None) -> list[dict]:
    home = owner_root(owner_home)
    try:
        names = list_names_beneath(home, _REQUEST_DIR, limit=DESCRIPTION_REQUEST_MAX_FILES * 2)
    except (OSError, ValueError):
        return []
    rows = []
    for name in names:
        if not name.endswith('.json') or len(name) != 45:
            continue
        payload = _read_request(home, (*_REQUEST_DIR, name))
        if payload is not None and _request_parts(payload['kind'], payload['id'])[-1] == name:
            rows.append(payload)
    rows.sort(key=lambda row: (row['requested_at'], row['kind'], row['id']))
    return rows[:limit] if limit is not None else rows


# LLM: 处理期间有新的请求（登记时间变了）就保留文件，下一遍按新请求再写；完成时删除，失败时尝试次数加一，
#   到上限删除。读-比-写之间没有锁，极小窗口内的并发重登记可能被这次删除吞掉，后果只是少重写一次描述。
# 函数用途: 结束一个请求：done=True 删除；done=False 记一次失败。
def finish_request(owner_home, request: dict, *, done: bool) -> None:
    home = owner_root(owner_home)
    parts = _request_parts(request['kind'], request['id'])
    current = _read_request(home, parts)
    if current is None or current.get('requested_at') != request.get('requested_at'):
        return
    try:
        attempts = current['attempts'] + 1
        if done or attempts >= DESCRIPTION_REQUEST_ATTEMPTS_COUNT:
            unlink_file_beneath(home, parts)
        else:
            _write_request(home, parts, {**current, 'attempts': attempts})
    except (OSError, ValueError):
        _LOGGER.debug('ASSET_DESCRIPTION_REQUEST_FINISH_FAILED', exc_info=True)
