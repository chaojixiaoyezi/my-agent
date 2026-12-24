"""单一物理命名空间内的只读举证合同。没有写门、后台任务、全户发现或自动回落。

调用者是持有真实路由/来源的内部领域读者，不是 HTTP 或模型参数适配器。只传已确认的物理
owner 和原工作区；业务键按注册字段顺序使用原本的规范字符串，绝不能用键反查或猜 owner。
特别是共享 gateway：应从已冻结的 owner/attempt/lease 得到见证，不能给一个裸请求文件贴上
查询方的身份。此模块不替领域重新解释旧记录，也不开放读取权限。
"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .fr_domain_registry import DOMAINS


class Presence(StrEnum):
    PRESENT = 'present'
    ABSENT = 'absent'
    UNKNOWN = 'unknown'


class Authority(StrEnum):
    LEGACY = 'legacy'          # 正面证明旧源仍权威；不是「在新表没找到」
    PRESENT = 'present'        # 已验证当前提交的可读项，不是仅有地址的孤立 head
    TOMBSTONE = 'tombstone'    # 已提交且仍有效的删除；旧影子没有否决权


@dataclass(frozen=True)
class WorkspaceIncarnation:
    location: tuple[str, ...]
    directory: tuple[int, int]
    # 原 K0 工作区值：目录设备/inode 和影子重建保留的逻辑 local.db 身份，不以 DB inode 当代。
    registration: bytes


@dataclass(frozen=True)
class Namespace:
    physical_owner: str
    workspace: WorkspaceIncarnation
    domain: str
    source_kind: str


@dataclass(frozen=True)
class SourceIdentity:
    namespace: Namespace
    key: tuple[str, ...]


@dataclass(frozen=True)
class Head:
    identity: SourceIdentity
    authority: Authority
    # LEGACY 只在同一发布水位内可使用刚读的旧观察；未启用的原布局为初始水位。
    revision: int = 0
    epoch: str = 'initial'


@dataclass(frozen=True)
class Observation:
    identity: SourceIdentity | None
    state: Presence
    reason: str = ''


@dataclass(frozen=True)
class KeyPage:
    """领域索引的一页。续点须已核对同一冻结范围/代；缺失或未核实不能返回空 EOF。"""
    namespace: Namespace
    keys: tuple[tuple[str, ...], ...]
    next_cursor: str | None
    complete: bool
    revision: int = 0
    epoch: str = 'initial'


@dataclass(frozen=True)
class Cursor:
    """读者的续点固定在已经证明的物理命名空间和同一索引水位。"""
    namespace: Namespace
    epoch: str
    revision: int
    position: str


@dataclass(frozen=True)
class SourcePage:
    rows: tuple[Observation, ...]
    next_cursor: Cursor | None
    complete: bool
    reason: str = ''


HeadReader = Callable[[SourceIdentity], Head | None]
LegacyReader = Callable[[SourceIdentity], Observation | None]
PageReader = Callable[[Namespace, str | None, int], KeyPage | None]


def _unknown(identity, reason):
    return Observation(identity, Presence.UNKNOWN, reason)


def identity_for_source(ns: Namespace, fields: Mapping[str, str] | tuple[str, ...]) -> SourceIdentity:
    """从原领域已确认的来源字段取键；字段内容不提供命名空间，顺序以登记为准。"""
    # 保留复合键各分量，不连接/切分分隔符，不把不完整或外部标识「修正」成另一个业务键。
    form = DOMAINS[ns.domain].key_form(ns.source_kind)
    names = form.fields
    if isinstance(fields, Mapping):
        try:
            fields = tuple(fields[n] for n in names)
        except KeyError as exc:
            raise ValueError('FR_CANONICAL_SOURCE_FIELD_MISSING') from exc
    if (type(fields) is not tuple or len(fields) != len(names)
            or not all(type(part) is str and '\x00' not in part and (part or name in form.allow_empty)
                       for name, part in zip(names, fields))):
        raise ValueError('FR_CANONICAL_KEY_REQUIRED')
    return SourceIdentity(ns, fields)


def _workspace_paths(root: Path, workspace: Path, scope: str):
    from ..local_storage.short_body_export import workspace_key

    parts = workspace.relative_to(root).parts
    if scope == 'owner':
        if parts:
            raise ValueError('FR_PHYSICAL_OWNER_ANCHOR_REQUIRED')
        return parts, None
    if len(parts) == 4 and parts[:3] == ('workspace', 'runtime', 'workspaces'):
        database = workspace / 'local_store' / 'local.db'
    elif scope == 'store' and parts in {('data',), ('data', 'local_store'), ('local_store',)}:
        database = workspace / 'local.db'
    else:
        raise ValueError('FR_REGISTERED_WORKSPACE_REQUIRED')
    workspace_key(root, database)
    return parts, database


def _registration(db):
    if db is None:
        return b''
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from ..local_storage.short_body_export import workspace_value
    from .kept_files import may_keep_shm_readonly

    # 只读一行原有工作区身份。无读回能力、缺库或缺身份一律未知，不造新库。
    with readonly_sqlite_connection(db, blocking=False, stable_wal_snapshot=True,
                                    readonly_shm=may_keep_shm_readonly()) as conn:
        return workspace_value(db, conn)


@contextmanager
def _namespace(root, workspace, domain, kind):
    from ..common.nofollow_fs import open_directory_beneath
    from .owner_state import _owner

    root, workspace = Path(root), Path(workspace)
    parts, db = _workspace_paths(root, workspace, domain.key_form(kind).scope)
    with _owner(root) as owner:
        owner.check()
        chain = []
        fd = open_directory_beneath(root, parts, require_dir_fd=True, observations=chain)
        try:
            here = os.fstat(fd)
            anchor = (here.st_dev, here.st_ino)
            if owner.parent_fd is None:
                raise ValueError('FR_OWNER_FD_UNAVAILABLE')
            bound_root = os.fstat(owner.parent_fd)
            if chain[0] != (bound_root.st_dev, bound_root.st_ino):
                raise ValueError('FR_PHYSICAL_OWNER_CHANGED')
            proof = _registration(db)
            from . import kept_files

            with kept_files.readonly_probe_scope(root, scope="user"):
                yield Namespace(owner.key, WorkspaceIncarnation(parts, anchor, proof), domain.name, kind)
            # 不持有 DB 事务调用业务读者。关键窗口后同域复核；一旦换代，整次结果不能作阴性证明。
            if _registration(db) != proof:
                raise ValueError('FR_WORKSPACE_CHANGED')
            os.close(open_directory_beneath(root, parts, require_dir_fd=True, expected_identities=tuple(chain)))
            owner.check()
        finally:
            os.close(fd)


# 业务读者以精确的当前记录/已证缺项返回自己的观察；错误或未完成盘点绝不能伪装成缺项。
_UNAVAILABLE = (OSError, sqlite3.Error, ValueError, RuntimeError)


def _read_head(identity, read):
    try:
        head = read(identity)
    # keep: FR_AUTHORITY_UNVERIFIED（_current 把 None 变成带此原因的 unknown）；来源核不了就不当作缺席，原件不动
    except _UNAVAILABLE:
        return None
    if (type(head) is Head and head.identity == identity and type(head.authority) is Authority
            and type(head.revision) is int and head.revision >= 0 and type(head.epoch) is str and head.epoch):
        return head
    return None


def _current(identity, head):
    if head is None:
        return _unknown(identity, 'FR_AUTHORITY_UNVERIFIED')
    if head.authority is Authority.TOMBSTONE:
        return Observation(identity, Presence.ABSENT)
    if head.authority is Authority.PRESENT:
        return Observation(identity, Presence.PRESENT)
    return None


def _resolve(identity, read_head, read_legacy):
    head = _read_head(identity, read_head)
    current = _current(identity, head)
    if current is not None:
        return current
    try:
        old = read_legacy(identity)
    # keep: FR_LEGACY_SOURCE_UNVERIFIED（下面把 None 变成带此原因的 unknown）；旧来源核不了就不当作缺席，原件不动
    except _UNAVAILABLE:
        old = None
    latest = _read_head(identity, read_head)
    if latest != head:
        current = _current(identity, latest)
        return current if current is not None else _unknown(identity, 'FR_AUTHORITY_CHANGED')
    if type(old) is not Observation or old.identity != identity or type(old.state) is not Presence:
        return _unknown(identity, 'FR_LEGACY_SOURCE_UNVERIFIED')
    if old.state is Presence.UNKNOWN:
        return _unknown(identity, 'FR_LEGACY_SOURCE_UNVERIFIED')
    return old


def resolve_source(owner_root: Path, workspace_root: Path, domain: str, key: Mapping[str, str] | tuple[str, ...], *,
                   read_head: HeadReader, read_legacy: LegacyReader, kind: str = 'object') -> Observation:
    """点查。ABSENT 仅来自匹配身份的墓碑或被确认仍是权威的旧源的精确缺项证明。"""
    spec = DOMAINS.get(domain)
    if spec is None:
        return _unknown(None, 'FR_UNREGISTERED_DOMAIN')
    try:
        with _namespace(owner_root, workspace_root, spec, kind) as ns:
            identity = identity_for_source(ns, key)
            result = _resolve(identity, read_head, read_legacy)
    except _UNAVAILABLE:
        return _unknown(None, 'FR_SCOPE_OR_KEY_UNVERIFIED')
    return result


def _valid_page(page, ns, cursor, limit):
    return (type(page) is KeyPage and page.namespace == ns and type(page.keys) is tuple
            and len(page.keys) <= limit and type(page.complete) is bool and type(page.revision) is int
            and page.revision >= 0 and type(page.epoch) is str and bool(page.epoch)
            and ((page.complete and page.next_cursor is None)
            or (not page.complete and type(page.next_cursor) is str and bool(page.next_cursor)
                and page.next_cursor != cursor)))


def enumerate_sources(owner_root: Path, workspace_root: Path, domain: str, *, cursor: Cursor | None, limit: int,
                      read_page: PageReader, read_head: HeadReader, read_legacy: LegacyReader,
                      kind: str = 'object') -> SourcePage:
    """仅按该域原有只读索引的一页枚举。未知或正在变化时保留原续点；不把页外的键标成 absent。"""
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES

    spec = DOMAINS.get(domain)
    if spec is None:
        return SourcePage((), cursor, False, 'FR_UNREGISTERED_DOMAIN')
    if type(limit) is not int or not 0 < limit <= STORAGE_LANE_SLICE_ENTRIES:
        raise ValueError('FR_POSITIVE_BOUNDED_PAGE_REQUIRED')
    if cursor is not None and (type(cursor) is not Cursor or type(cursor.position) is not str or not cursor.position
                               or type(cursor.epoch) is not str or not cursor.epoch
                               or type(cursor.revision) is not int or cursor.revision < 0):
        raise ValueError('FR_BOUND_CURSOR_REQUIRED')
    try:
        with _namespace(owner_root, workspace_root, spec, kind) as ns:
            if cursor is not None and cursor.namespace != ns:
                return SourcePage((), None, False, 'FR_CURSOR_SCOPE_CHANGED_RESTART')
            position = None if cursor is None else cursor.position
            page = read_page(ns, position, limit)
            if not _valid_page(page, ns, position, limit):
                return SourcePage((), cursor, False, 'FR_PAGE_UNVERIFIED')
            if cursor is not None and (page.epoch, page.revision) != (cursor.epoch, cursor.revision):
                return SourcePage((), None, False, 'FR_INDEX_CHANGED_RESTART')
            identities = tuple(identity_for_source(ns, fields) for fields in page.keys)
            if len(set(identities)) != len(identities):
                return SourcePage((), cursor, False, 'FR_PAGE_DUPLICATE_KEY')
            rows = tuple(_resolve(identity, read_head, read_legacy) for identity in identities)
            confirmed = read_page(ns, position, limit)
            if not _valid_page(confirmed, ns, position, limit) or confirmed != page:
                return SourcePage((), cursor, False, 'FR_PAGE_CHANGED')
            if any(r.state is Presence.UNKNOWN for r in rows):
                return SourcePage(rows, cursor, False, 'FR_PAGE_SOURCE_UNVERIFIED')
            resume = None if page.complete else Cursor(ns, page.epoch, page.revision, page.next_cursor)
            result = SourcePage(rows, resume, page.complete)
    except _UNAVAILABLE:
        return SourcePage((), cursor, False, 'FR_PAGE_OR_SCOPE_UNVERIFIED')
    return result
