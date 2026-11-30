"""从原 provider 身份账本按代次读取可共享的不可变投影。"""

from __future__ import annotations

import json
import math
import os
import stat
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from types import MappingProxyType
from weakref import WeakValueDictionary

from ..common.nofollow_fs import (
    NoFollowPathError,
    file_descriptor_change_ns,
    inspect_file_snapshot_beneath,
    open_readonly_file_beneath,
)
from ..common.path_segments import safe_path_segment
from ..plugin_host.schemas import freeze, thaw

PROVIDER_IDENTITY_MAX_RECORD_BYTES = 2 * 1024 * 1024
_READ_BYTES = 64 * 1024
_ANCHOR_BYTES = 256
_SHARD_COUNT = 64
_MEMBERSHIP_SHARDS = 16
_SCOPE_LIMIT = 16
_ERROR_LIMIT = 64
_WINDOWS = os.name == "nt"
_EMPTY = MappingProxyType({})
_Row = Mapping[str, object]
_Scope = tuple[Path, str]
_Members = tuple[str, str, int]


@dataclass(frozen=True, slots=True)
class _Shards:
    chunks: tuple[Mapping, ...] = (_EMPTY,) * _SHARD_COUNT

    def get(self, key, default=None):
        return self.chunks[hash(key) % _SHARD_COUNT].get(key, default)

    def values(self):
        for chunk in self.chunks:
            yield from chunk.values()

    def keys(self):
        for chunk in self.chunks:
            yield from chunk

    def __len__(self):
        return sum(map(len, self.chunks))


class _ShardChanges:
    def __init__(self, baseline: _Shards):
        self.baseline = baseline
        self.changes: dict[int, dict] = {}

    def set(self, key, value):
        shard = hash(key) % _SHARD_COUNT
        if shard not in self.changes:
            self.changes[shard] = dict(self.baseline.chunks[shard])
        if value:
            self.changes[shard][key] = value
        else:
            self.changes[shard].pop(key, None)

    def get(self, key, default=None):
        shard = hash(key) % _SHARD_COUNT
        return self.changes.get(shard, self.baseline.chunks[shard]).get(key, default)

    def finish(self) -> _Shards:
        if not self.changes:
            return self.baseline
        chunks = list(self.baseline.chunks)
        for shard, entries in self.changes.items():
            chunks[shard] = MappingProxyType(entries)
        return _Shards(tuple(chunks))


@dataclass(frozen=True, slots=True)
class _Tenant:
    row: _Row
    first_offset: int


@dataclass(frozen=True, slots=True, eq=False)
class _TenantRows(Mapping[str, _Row]):
    entries: _Shards

    def __getitem__(self, key):
        entry = self.entries.get(key)
        if entry is None:
            raise KeyError(key)
        return entry.row

    def __iter__(self):
        return self.entries.keys()

    def __len__(self):
        return len(self.entries)


@dataclass(frozen=True, slots=True)
class _Subject:
    latest: _Row
    tenants: _TenantRows


@dataclass(frozen=True, slots=True)
class ProviderIdentityProjection:
    """同一文件代次的最新主体、租户行及二级索引。"""

    _subjects: _Shards = _Shards()
    _membership: _Shards = _Shards()
    errors: tuple[_Row, ...] = ()
    unterminated_blank_tail: bool = False
    present: bool = True

    def latest(self, subject: str) -> _Row | None:
        entry = self._subjects.get(subject)
        return entry.latest if entry is not None else None

    def tenant_rows(self, subject: str) -> Mapping[str, _Row]:
        entry = self._subjects.get(subject)
        return entry.tenants if entry is not None else _EMPTY

    def _matching(self, field: str, value: str) -> tuple[str, ...]:
        return tuple(sorted(
            subject for shard in range(_MEMBERSHIP_SHARDS)
            for subject in self._membership.get((field, value, shard), ())
        ))

    def subjects_for_display_name(self, name: str) -> tuple[str, ...]:
        return self._matching("display_name", name)

    def subjects_for_normalized_id(self, uid: str) -> tuple[str, ...]:
        return self._matching("normalized_id", uid.lower())

    def subjects_for_owner_id(self, owner_id: str) -> tuple[str, ...]:
        return self._matching("owner_id", owner_id)

    def latest_rows(self) -> Iterable[_Row]:
        return (entry.latest for entry in self._subjects.values())

    def tenant_rows_in_ledger_order(self) -> Iterable[_Row]:
        """按每对主体与租户的首次出现顺序返回该对的最新行。"""
        entries = (
            tenant for subject in self._subjects.values() for tenant in subject.tenants.entries.values()
        )
        return (entry.row for entry in sorted(entries, key=lambda item: item.first_offset))


_EMPTY_PROJECTION = ProviderIdentityProjection(present=False)


def _membership_keys(row: _Row) -> tuple[_Members, ...]:
    subject = row["provider_subject_id"]
    shard = hash(subject) % _MEMBERSHIP_SHARDS
    keys = [
        ("normalized_id", subject.lower(), shard),
        ("owner_id", row["owner_id"], shard),
    ]
    if row.get("display_name"):
        keys.append(("display_name", row["display_name"], shard))
    return tuple(keys)


class _Changes:
    def __init__(self, baseline: ProviderIdentityProjection, provider: str):
        self.provider = provider
        self.subjects = _ShardChanges(baseline._subjects)
        self.membership = _ShardChanges(baseline._membership)
        self.member_changes: dict[_Members, set[str]] = {}
        self.subject_changes: dict[str, tuple[_Row, _ShardChanges]] = {}
        self.error_samples = list(baseline.errors[:_ERROR_LIMIT])
        self.error_count = len(self.error_samples)
        if len(baseline.errors) > _ERROR_LIMIT:
            self.error_count += baseline.errors[-1]["omitted"]

    def add_row(self, row: _Row, offset: int):
        subject = row["provider_subject_id"]
        if subject in self.subject_changes:
            old_row, tenants = self.subject_changes[subject]
        else:
            old = self.subjects.get(subject)
            old_row = old.latest if old else None
            tenants = _ShardChanges(old.tenants.entries if old else _Shards())
        previous = set(_membership_keys(old_row)) if old_row else set()
        current = set(_membership_keys(row))
        for key in previous ^ current:
            if key not in self.member_changes:
                self.member_changes[key] = set(self.membership.get(key, ()))
            if key in current:
                self.member_changes[key].add(subject)
            else:
                self.member_changes[key].discard(subject)
        tenant_key = row.get("tenant_or_app_key", "")
        old_tenant = tenants.get(tenant_key)
        tenants.set(tenant_key, _Tenant(row, old_tenant.first_offset if old_tenant else offset))
        self.subject_changes[subject] = row, tenants

    def add_error(self, line_number, byte_offset, code, error_type):
        self.error_count += 1
        if len(self.error_samples) < _ERROR_LIMIT:
            self.error_samples.append(MappingProxyType({
                "line_number": line_number, "byte_offset": byte_offset,
                "code": code, "error_type": error_type,
            }))

    def finish(self) -> ProviderIdentityProjection:
        for subject, (row, tenants) in self.subject_changes.items():
            self.subjects.set(subject, _Subject(row, _TenantRows(tenants.finish())))
        for key, subjects in self.member_changes.items():
            self.membership.set(key, frozenset(subjects))
        if self.error_count > _ERROR_LIMIT:
            self.error_samples.append(MappingProxyType({
                "code": "more_invalid_records", "error_type": "ValueError",
                "omitted": self.error_count - _ERROR_LIMIT,
            }))
        return ProviderIdentityProjection(
            self.subjects.finish(), self.membership.finish(), tuple(self.error_samples),
        )


def _safe_id(value: object) -> bool:
    return type(value) is str and bool(value) and safe_path_segment(value) == value


def validate_provider_identity_row(row: Mapping, provider: str) -> None:
    """核验关联字段的类型和精确主体，保留原记录中的扩展字段。"""
    binding_provider = row.get("provider")
    if not _safe_id(binding_provider) or binding_provider not in {provider, "local"}:
        raise ValueError("invalid provider identity binding provider")
    owner_id = row.get("owner_id")
    qualified_local = (
        type(owner_id) is str and owner_id.startswith("local/") and _safe_id(owner_id.removeprefix("local/"))
    )
    if not _safe_id(row.get("provider_subject_id")) or not (_safe_id(owner_id) or qualified_local):
        raise ValueError("invalid provider identity subject or owner")
    kind = row.get("owner_kind", "user")
    if type(kind) is not str or kind not in {"user", "group", "main"}:
        raise ValueError("invalid provider identity owner kind")
    for field in ("schema_version", "display_name", "owner_home", "updated_at",
                  "canonical_user_id", "tenant_or_app_key"):
        if field in row and type(row[field]) is not str:
            raise ValueError(f"invalid provider identity {field} type")
    canonical = row.get("canonical_user_id", "")
    if canonical and not _safe_id(canonical):
        raise ValueError("invalid provider identity canonical user")


def provider_identity_row_to_dict(row: _Row) -> dict:
    """还原可序列化的原 JSON 对象，不改变任何字段或扩展值。"""
    return thaw(row)


class _InvalidJSON(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _InvalidJSON("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(value):
    raise _InvalidJSON("non_finite_json_number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _reject_constant(value)
    return number


def _add_line(changes: _Changes, raw: bytearray, oversized: bool, line: int, offset: int) -> bool:
    """处理一行，返回真仅表示合法空白行。"""
    try:
        if oversized:
            changes.add_error(line, offset, "record_too_large", "ValueError")
            return False
        text = raw.decode("utf-8")
        if not text.strip():
            return True
        row = json.loads(text, object_pairs_hook=_unique_object,
                         parse_constant=_reject_constant, parse_float=_finite_float)
    except _InvalidJSON as exc:
        changes.add_error(line, offset, str(exc), "ValueError")
    except (ValueError, RecursionError) as exc:
        changes.add_error(line, offset, "invalid_json", type(exc).__name__)
    else:
        try:
            if type(row) is not dict:
                raise ValueError("provider identity record must be an object")
            validate_provider_identity_row(row, changes.provider)
            frozen_row = freeze(row)
        except (ValueError, RecursionError) as exc:
            changes.add_error(line, offset, "invalid_identity_record", type(exc).__name__)
        else:
            changes.add_row(frozen_row, offset)
    return False


@dataclass(frozen=True, slots=True)
class _Generation:
    parents: tuple[tuple[int, int], ...]
    device: int
    inode: int
    mode: int
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True, slots=True)
class _Snapshot:
    generation: _Generation
    complete: ProviderIdentityProjection
    view: ProviderIdentityProjection
    line: int
    offset: int
    tail: bytes
    oversized_tail: bool
    head_anchor: bytes
    tail_anchor: bytes


def _generation(
    info: os.stat_result, parents: tuple[tuple[int, int], ...], changed_ns: int | None,
) -> _Generation | None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or changed_ns is None:
        return None
    return _Generation(parents, info.st_dev, info.st_ino, info.st_mode, info.st_size,
                       info.st_mtime_ns, changed_ns)


def _read_generation(descriptor: int, parents: tuple[tuple[int, int], ...]) -> _Generation | None:
    info = os.fstat(descriptor)
    return _generation(info, parents, file_descriptor_change_ns(descriptor, info))


def _windows_path_identities(root: Path, parts: tuple[str, ...]) -> tuple[tuple[int, int], ...]:
    identities = []
    for depth in range(len(parts) + 1):
        info = root.joinpath(*parts[:depth]).lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise NoFollowPathError("provider identity ledger contains a reparse point")
        identities.append((info.st_dev, info.st_ino))
    return tuple(identities)


def _open_generation(root: Path, parts: tuple[str, ...]) -> tuple[int, _Generation]:
    if _WINDOWS:
        # Windows 无 dir_fd；补查原可移植父链未区分的目录重解析点，
        # 用现有快照口核父链与普通文件，再比对实际读取句柄的代次。
        identities = _windows_path_identities(root, parts)
        observed = inspect_file_snapshot_beneath(root, parts)
        if observed is None:
            raise _ChangedDuringRead("provider identity ledger disappeared during verification")
        parents = observed.parents
        expected = _generation(observed.stat, parents, observed.changed_ns)
        if identities != (*parents, (observed.stat.st_dev, observed.stat.st_ino)):
            raise _ChangedDuringRead("provider identity parent or ledger changed during verification")
        try:
            descriptor = os.open(
                root.joinpath(*parts),
                os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
            )
        except FileNotFoundError as exc:
            raise _ChangedDuringRead("provider identity ledger disappeared during open") from exc
    else:
        observed_parents: list[tuple[int, int]] = []
        descriptor = open_readonly_file_beneath(root, parts, directory_observations=observed_parents)
        parents = tuple(observed_parents)
        expected = None
    try:
        generation = _read_generation(descriptor, parents)
        if generation is None or (_WINDOWS and generation != expected):
            raise _ChangedDuringRead("provider identity ledger changed during open")
        if _WINDOWS and identities != _windows_path_identities(root, parts):
            raise _ChangedDuringRead("provider identity parent or ledger changed during open")
        return descriptor, generation
    except FileNotFoundError as exc:
        os.close(descriptor)
        raise _ChangedDuringRead("provider identity ledger disappeared during open") from exc
    except BaseException:
        os.close(descriptor)
        raise


def _anchor_matches(descriptor: int, offset: int, anchor: bytes) -> bool:
    if not anchor:
        return True
    os.lseek(descriptor, offset, os.SEEK_SET)
    return os.read(descriptor, len(anchor)) == anchor


def _anchors_match(descriptor: int, snapshot: _Snapshot) -> bool:
    tail_offset = snapshot.generation.size - len(snapshot.tail_anchor)
    return _anchor_matches(descriptor, 0, snapshot.head_anchor) and (
        tail_offset == 0 or _anchor_matches(descriptor, tail_offset, snapshot.tail_anchor)
    )


def _can_resume(descriptor: int, old: _Snapshot, new: _Generation) -> bool:
    previous = old.generation
    if new.size <= previous.size or (
        previous.parents, previous.device, previous.inode, previous.mode
    ) != (new.parents, new.device, new.inode, new.mode):
        return False
    # 宿主写者持原账本锁，只向当前 inode 追加。边界见证可发现封尾截断、
    # 前缀重建和旧文件脱链，任意外部原地改写中段后增大文件不属于此协议。
    return _anchors_match(descriptor, old)


def _scan(descriptor: int, generation: _Generation, old: _Snapshot | None, provider: str) -> _Snapshot:
    position = old.generation.size if old else 0
    line, offset = (old.line, old.offset) if old else (1, 0)
    raw = bytearray(old.tail if old else b"")
    oversized = old.oversized_tail if old else False
    head = old.head_anchor if old else b""
    anchor = old.tail_anchor if old else b""
    changes = _Changes(old.complete if old else _EMPTY_PROJECTION, provider)
    os.lseek(descriptor, position, os.SEEK_SET)
    while position < generation.size:
        block = os.read(descriptor, min(_READ_BYTES, generation.size - position))
        if not block:
            raise _ChangedDuringRead("provider identity ledger ended before the captured size")
        if len(head) < _ANCHOR_BYTES:
            head = (head + block)[:_ANCHOR_BYTES]
        anchor = (anchor + block)[-_ANCHOR_BYTES:]
        start = 0
        while start < len(block):
            delimiter = block.find(b"\n", start)
            end = len(block) if delimiter < 0 else delimiter
            if not oversized:
                oversized = len(raw) + end - start > PROVIDER_IDENTITY_MAX_RECORD_BYTES
                if oversized:
                    raw.clear()
                else:
                    raw.extend(block[start:end])
            if delimiter < 0:
                break
            _add_line(changes, raw, oversized, line, offset)
            raw.clear()
            oversized = False
            line += 1
            offset = position + delimiter + 1
            start = delimiter + 1
        position += len(block)
    complete = changes.finish()
    view = complete
    if raw or oversized:
        tail_changes = _Changes(complete, provider)
        blank = _add_line(tail_changes, raw, oversized, line, offset)
        view = replace(tail_changes.finish(), unterminated_blank_tail=blank)
    return _Snapshot(generation, complete, view, line, offset, bytes(raw), oversized, head, anchor)


_SCOPE_GUARD = Lock()
_SCOPE_LOCKS: WeakValueDictionary = WeakValueDictionary()
_CACHE: OrderedDict[_Scope, _Snapshot] = OrderedDict()


class _ChangedDuringRead(OSError):
    pass


def _load(root, parts, provider, cached: _Snapshot | None) -> _Snapshot | None:
    try:
        descriptor, before = _open_generation(root, parts)
    except FileNotFoundError:
        return None
    try:
        # 部分文件系统的同一时间刻度可包含多次同长度写入。
        if cached is not None and cached.generation == before and _anchors_match(descriptor, cached):
            candidate = cached
        else:
            resume = cached if cached is not None and _can_resume(descriptor, cached, before) else None
            candidate = _scan(descriptor, before, resume, provider)
        try:
            verification, after = _open_generation(root, parts)
        except FileNotFoundError as exc:
            raise _ChangedDuringRead("provider identity ledger disappeared while reading") from exc
        try:
            if before != after or before != _read_generation(descriptor, before.parents):
                raise _ChangedDuringRead("provider identity ledger changed while reading")
        finally:
            os.close(verification)
        return candidate
    finally:
        os.close(descriptor)


def read_provider_identity_projection(root: Path, provider: str) -> ProviderIdentityProjection:
    """安全读取同一账本。复用时核验固定边界，追加时仅续读新字节。"""
    if not _safe_id(provider):
        raise ValueError("invalid provider identity ledger name")
    root = Path(root).expanduser().absolute()
    key = root, provider
    parts = ("identity", "provider_identity", f"{provider}.jsonl")
    with _SCOPE_GUARD:
        lock = _SCOPE_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _SCOPE_LOCKS[key] = lock
    with lock:
        with _SCOPE_GUARD:
            cached = _CACHE.get(key)
        for attempt in range(3):
            try:
                snapshot = _load(root, parts, provider, cached)
                break
            except (NoFollowPathError, _ChangedDuringRead) as exc:
                if attempt == 2 or (
                    isinstance(exc, NoFollowPathError) and not exc.transient_open_race
                ):
                    raise
        with _SCOPE_GUARD:
            if snapshot is None:
                _CACHE.pop(key, None)
                return _EMPTY_PROJECTION
            _CACHE[key] = snapshot
            _CACHE.move_to_end(key)
            while len(_CACHE) > _SCOPE_LIMIT:
                _CACHE.popitem(last=False)
        return snapshot.view
