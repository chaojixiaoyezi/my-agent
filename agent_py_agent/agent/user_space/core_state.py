"""维护、续扫、决策计数的旧 JSON 与共享状态行。只在实验室显式迁移。

旧格式不保存行版本；行修订恒为 0，域版本和业务前像共同保护写入。
每次只重算尚未提交的行补丁，不重跑清理、审计或扫描。
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import get_ident

from ..common.json_io import locked_json_path, serialize_private_json_no_newline
from ..common.nofollow_fs import open_private_lock_beneath
from . import owner_state as state
from . import storage_control
from .owner_state import Domain, OwnerStateError, Row, Source

# 只展开有明确边界的集合。空字典也有占位；用户字段名从不充当分隔符。
_MAINTENANCE_MAPS = (("storage_maintenance",), ("storage_maintenance", "cursors"))
BATCH_FIELD = "_decision_flush_batches_v1"
_DECISION_MAPS = (("hours",), (BATCH_FIELD,))
_MAP = b""


def _compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OwnerStateError("CORE_STATE_DUPLICATE_FIELD")
    return result


def _parse(data):
    payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(payload, dict):
        raise OwnerStateError("CORE_STATE_OBJECT_REQUIRED")
    return payload


def _split(payload, maps, parent=()):
    for name, value in payload.items():
        path = (*parent, name)
        key = json.dumps(path, separators=(",", ":"))
        if path in maps and isinstance(value, dict):
            yield Row(key, 0, _MAP)
            yield from _split(value, maps, path)
        else:
            yield Row(key, 0, _compact(value))


def _assemble(rows, maps):
    result = {}
    fields = [(json.loads(r.key), r) for r in rows]
    for path, row in sorted(fields, key=lambda pair: len(pair[0])):
        if (row.revision != 0 or not isinstance(path, list) or not path
                or not all(isinstance(k, str) for k in path)
                or any(tuple(path[:i]) not in maps for i in range(1, len(path)))):
            raise OwnerStateError("CORE_STATE_INVALID_ROW")
        owner = result
        for key in path[:-1]:
            owner = owner.get(key)
            if not isinstance(owner, dict):
                raise OwnerStateError("CORE_STATE_PARENT_MISSING")
        if path[-1] in owner or (row.value == _MAP and tuple(path) not in maps):
            raise OwnerStateError("CORE_STATE_INVALID_ROW")
        owner[path[-1]] = {} if row.value == _MAP else json.loads(row.value)
    return result


def _encoded(payload):
    return (serialize_private_json_no_newline(payload) + "\n").encode("utf-8")


def _conflict():
    raise CoreConflict("CORE_STATE_SOURCE_CONFLICT", "旧件与状态行同键异值，保留原件，核对源代后再迁移")


def _combine_hours(existing, additions):
    if not isinstance(existing, dict) or not isinstance(additions, dict):
        _conflict()
    for point, reasons in additions.items():
        target = existing.setdefault(point, {})
        if not isinstance(reasons, dict) or not isinstance(target, dict):
            _conflict()
        for reason, count in reasons.items():
            old = target.get(reason, 0)
            if type(count) is not int or count < 0 or type(old) is not int or old < 0:
                _conflict()
            target[reason] = old + count


def _delta(current, incoming, phase, maps):
    old = _assemble(current, maps)
    addition = _assemble(incoming, maps)
    # 退源后旧版从缺席的文件开始累计。对仍保留的文件，无法把绝对量当增量。
    if maps == _DECISION_MAPS and "hours" in addition and "hours" in old:
        if phase != "retired" or not isinstance(addition["hours"], dict) or not isinstance(old["hours"], dict):
            _conflict()
        for hour, bucket in addition.pop("hours").items():
            if hour in old["hours"]:
                _combine_hours(old["hours"][hour], bucket)
            else:
                old["hours"][hour] = bucket
    if maps == _MAINTENANCE_MAPS and "maintenance_epoch" in addition:
        # 从空文件重建的 FTS 写者从第 1 轮起步；不许旧轮次倒灌，也不能
        # 把新旧两份不同的清理证据拼在一起。仅接收独立的新字段。
        epoch = addition["maintenance_epoch"]
        prior = old.get("maintenance_epoch", 0)
        if type(epoch) is not int or type(prior) is not int or min(epoch, prior) < 0:
            _conflict()
        if epoch < prior and ("storage_maintenance" in addition or "retention_decision_epoch" in addition):
            _conflict()
        old["maintenance_epoch"] = max(prior, addition.pop("maintenance_epoch"))
    for key, value in addition.items():
        if key in old and _compact(old[key]) != _compact(value):
            _conflict()
        old[key] = value
    return _split(old, maps)


def _declare(name, path, maps=()):
    def parse(source, data):
        if source != path or not isinstance(data, bytes):
            raise OwnerStateError("CORE_STATE_WRONG_SOURCE")
        return _parse(data)

    def importer(source, data):
        return _split(parse(source, data), maps)

    def verifier(source, data):
        # 独立检查反向映射和完整对象的规范字节，不能只散列一次拆分结果。
        original = parse(source, data)
        rows = tuple(_split(original, maps))
        if _encoded(_assemble(rows, maps)) != _encoded(original):
            raise OwnerStateError("CORE_STATE_ROUNDTRIP_MISMATCH")
        return state.canonical_digest(rows)

    def exporter(rows):
        yield path, _encoded(_assemble(rows, maps))

    return Domain(name, 1, (Source(path, writer_lock="json_io"),), importer, verifier, exporter,
                  lambda rows: (), lambda current, incoming, phase: _delta(current, incoming, phase, maps))


MAINTENANCE = _declare("core_maintenance", "data/maintenance.json", _MAINTENANCE_MAPS)
CURSOR = _declare("core_retention_cursor", "data/retention_scan_cursor.json")
DECISION = _declare("core_decision_hour", "data/decision/reach_counts.json", _DECISION_MAPS)
DOMAINS = (MAINTENANCE, CURSOR, DECISION)


def activate_core_state(root: Path, *, ready: bool, deadline_s: float,
                        proof_for: Callable[[Domain], state.RetireProof | None]):
    """仅封口方能提供已有旁锁及源的授权。缺件留 idle，半退源须重交原证明。"""
    outcomes = {}
    for domain in DOMAINS:
        imported = state.activate(root, domain, ready=ready)
        retired = None
        if imported.state == "imported" and imported.retained:
            retired = state.retire_source(root, domain, ready=ready, deadline_s=deadline_s,
                                          proof=proof_for(domain))
        outcomes[domain.name] = imported, retired
    return outcomes


class CoreConflict(OwnerStateError):
    def __init__(self, code, reason="前像已经变化，本次补丁未写；重新读取该户状态并重算下一片"):
        super().__init__(code)
        self.args = (f"{code}: {reason}",)


@dataclass(frozen=True)
class Snapshot:
    revision: int
    rows: tuple[Row, ...]
    epoch: str

    def payload(self, domain):
        return _assemble(self.rows, _maps(domain))


def _maps(domain):
    if domain is MAINTENANCE:
        return _MAINTENANCE_MAPS
    return _DECISION_MAPS if domain is DECISION else ()


def _root(path, domain):
    tail = Path(domain.sources[0].pattern).parts
    path = Path(path)
    if path.parts[-len(tail):] != tail or len(path.parts) <= len(tail):
        return None
    root = path.parents[len(tail) - 1]
    if (root.parts[-3:-1] == ("owners", "local") or
            (root.parts[-5:-3] == ("owners", "providers") and root.parent.name in ("users", "groups"))):
        return root.absolute()
    return None


@dataclass
class Pass:
    path: Path
    domain: Domain
    thread: int
    root: Path | None
    moved: bool | state.Refusal | None = None
    first: Snapshot | None = None
    active: bool = True

    @property
    def scoped(self):
        return _CURRENT.get() is self

    def routed(self, *, locked=False):
        if self.root is None:
            return False
        if self.moved is True or isinstance(self.moved, state.Refusal):
            return self.moved
        if not storage_control.needs_route(self.root, self.domain):
            return False
        try:
            self.root.lstat()
        except FileNotFoundError:
            return False
        except PermissionError:
            self.moved = state.Refusal("OWNER_STATE_PERMISSION_DENIED")
            return self.moved
        # 已迁只判一次。未迁若在等旧锁时已有域开始交接，必须在锁内再查，
        # 不能拿锁外的 False 作为覆盖旧名的凭据。
        if self.moved is None or (locked and not self.moved and os.path.lexists(self.root / "owner_state.sqlite3")):
            self.moved = state.domain_moved(self.root, self.domain)
        return self.moved

    def require_route(self, *, locked=False):
        decision = self.routed(locked=locked)
        if isinstance(decision, state.Refusal):
            raise state.AccessDenied(decision.code)
        return decision

    def snapshot(self):
        snap = Snapshot(*state.read_snapshot(self.root, self.domain))
        if self.first is not None and self.first.epoch != snap.epoch:
            raise OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
        if self.first is None:
            self.first = snap
        return snap

    def update(self, compute: Callable[[dict], dict], *, before: Snapshot | None = None):
        """compute 必须是无副作用的纯变换；真实提交失败不重放，只重试明确的 CAS 冲突。"""
        snap = before or self.snapshot()
        for attempt in range(2):
            desired = compute(snap.payload(self.domain))
            rows = state._checked_rows(_split(desired, _maps(self.domain)))
            if len(_encoded(desired)) > state._OWNER_STATE_MAX_BYTES:
                raise OwnerStateError("CORE_STATE_EXPORT_BYTE_LIMIT")
            prior = {r.key: r for r in snap.rows}
            changed = tuple(row for row in rows if prior.get(row.key) != row)
            removed = prior.keys() - {r.key for r in rows}
            try:
                rev = state.write_rows(self.root, self.domain, changed, removed=removed,
                                       expected_rev=snap.revision, expected_epoch=snap.epoch, ready=True)
            except OwnerStateError as exc:
                if exc.code != "OWNER_STATE_REV_CONFLICT":
                    raise
                if attempt:
                    raise CoreConflict("CORE_STATE_CAS_RETRY_EXHAUSTED") from exc
                snap = self.snapshot()
            else:
                self.first = Snapshot(rev, rows, snap.epoch)
                return

    def publish(self, payload, *, validate=None):
        """只重放从原前像产生的差异，保留另一进程的无关字段。"""
        before = self.first or self.snapshot()
        maps = _maps(self.domain)
        base = {r.key: r for r in before.rows}
        target = {r.key: r for r in _split(payload, maps)}
        dirty = {key for key in base.keys() | target.keys() if base.get(key) != target.get(key)}

        def rebase(current):
            if validate is not None:
                validate(current)
            merged = {r.key: r for r in _split(current, maps)}
            for key in dirty:
                if merged.get(key) not in (base.get(key), target.get(key)):
                    raise CoreConflict("CORE_STATE_EDIT_CONFLICT")
                if key in target:
                    merged[key] = target[key]
                else:
                    merged.pop(key, None)
            return _assemble(merged.values(), maps)

        self.update(rebase, before=before)


_CURRENT: ContextVar[Pass | None] = ContextVar("core_state_pass", default=None)


def route(path: Path, domain: Domain) -> Pass:
    current = _CURRENT.get()
    if (current is not None and current.active and current.thread == get_ident()
            and current.domain is domain and current.path == path):
        return current
    return Pass(path, domain, get_ident(), _root(path, domain))


@contextmanager
def pass_scope(path, domain):
    current = route(path, domain)
    if current is _CURRENT.get():
        yield current
        return
    token = _CURRENT.set(current)
    try:
        yield current
    finally:
        current.active = False
        _CURRENT.reset(token)


@contextmanager
def writer(path, domain, *, lock=locked_json_path, deadline=None):
    """已迁不重新创建旁锁；若已在旧锁前排队，须等拿到同一锁再决定走哪边。"""
    with pass_scope(path, domain) as current:
        if current.require_route():
            yield current
            return
        options = {} if deadline is None else {"deadline_s": deadline}
        if current.root is not None and current.moved is False:
            # 不走通用锁的 chmod 修复；既有旁锁按原身份核对，缺锁仍由原私有原语创建。
            name = domain.sources[0].pattern

            def existing_or_new(_create):
                state._legacy_source(current.root, name)
                fd = open_private_lock_beneath(current.root, tuple((name + ".lock").split("/")))
                try:
                    state._private_source(os.fstat(fd))
                except BaseException:
                    os.close(fd)
                    raise
                return fd

            options["birth_commit"] = existing_or_new
        with lock(path, **options):
            if not current.require_route(locked=True) and current.root is not None:
                state._legacy_source(current.root, domain.sources[0].pattern)
            yield current


@dataclass(frozen=True)
class _Access:
    """给业务层的固定域接口；不提供迁移、退源或跳过准入的入口。"""
    domain: Domain

    def scope(self, path):
        return pass_scope(path, self.domain)

    def writer(self, path, *, lock=locked_json_path, deadline=None):
        return writer(path, self.domain, lock=lock, deadline=deadline)

    def route(self, path):
        return route(path, self.domain)


class CoreStateIO:
    maintenance = _Access(MAINTENANCE)
    cursor = _Access(CURSOR)
    decision = _Access(DECISION)
    batch_field = BATCH_FIELD
    Error = OwnerStateError
    AccessDenied = state.AccessDenied
    Conflict = CoreConflict
