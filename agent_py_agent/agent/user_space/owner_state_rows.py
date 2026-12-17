"""K0 内的有界热行仓库。准备不等于发表，读取只认已提交头。
墓碑区别于从未迁入的键，不能因为看不见正文而降级到旧件。
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..io.sqlite_scope import sqlite_owner_lane
from . import owner_state as k0
from .owner_state_row_schema import EXPORT_WATERMARK_KEY

_MAX_REV = (1 << 63) - 1
_WHERE_NAMESPACE = "physical_owner=? AND workspace=? AND incarnation=? AND domain=? AND epoch=?"
_ROW = "canonical_key,revision,deleted,source_signature,value"


@dataclass(frozen=True)
class Namespace:
    owner: str
    workspace: str
    incarnation: str
    domain: str
    epoch: str

    def params(self):
        return self.owner, self.workspace, self.incarnation, self.domain, self.epoch


@dataclass(frozen=True)
class Prepared:
    namespace: Namespace
    key: str
    expected_rev: int
    token: str


@dataclass(frozen=True)
class Entity:
    key: str
    revision: int
    deleted: bool
    source_signature: bytes | None
    value: bytes | None


@dataclass(frozen=True)
class Observed:
    """已经由旧件发表的镜像，不是业务写票。"""
    key: str
    expected_rev: int
    value: bytes
    source_signature: bytes


@dataclass(frozen=True)
class Cursor:
    namespace: Namespace
    after: int
    upper: int


@dataclass(frozen=True)
class Page:
    rows: tuple[Entity, ...]
    cursor: Cursor | None


def _text_bytes(text):
    if type(text) is not str or not text or "\0" in text or len(text) > k0._OWNER_STATE_MAX_BYTES:
        raise ValueError("OWNER_STATE_FR_INVALID_KEY_OR_LIMIT")
    size = len(text.encode())
    if size > k0._OWNER_STATE_MAX_BYTES:
        raise ValueError("OWNER_STATE_FR_INVALID_KEY_OR_LIMIT")
    return size


def _revision(value):
    if type(value) is not int or not 0 <= value <= _MAX_REV:
        raise ValueError("OWNER_STATE_FR_INVALID_REVISION")


def _match_revision(observed, expected_rev):
    if observed != expected_rev:
        raise k0.OwnerStateError("OWNER_STATE_FR_REV_CONFLICT",
                                 detail=f"期望修订 {expected_rev}，当前为 {observed}；未改动，请重新读取当前头。")


def _cas(head, expected_rev):
    _match_revision(head[0] if head else 0, expected_rev)
    if expected_rev == _MAX_REV:
        raise k0.OwnerStateError("OWNER_STATE_FR_REVISION_EXHAUSTED")


def _ns(db, namespace, *, create=False):
    args = namespace.params()
    found = db.execute(f"SELECT id,last_birth FROM fr_namespace WHERE {_WHERE_NAMESPACE}", args).fetchone()
    if found or not create:
        return found
    inserted = db.execute("""INSERT INTO fr_namespace(physical_owner,workspace,incarnation,domain,epoch)
                             VALUES(?,?,?,?,?)""", args)
    return inserted.lastrowid, 0


def _head(db, ns, key):
    return db.execute("SELECT revision,deleted,birth,committed_token FROM fr_entity "
                      "WHERE ns=? AND canonical_key=?", (ns, key)).fetchone()


def _next_birth(db, ns):
    row = db.execute("UPDATE fr_namespace SET last_birth=last_birth+1 WHERE id=? AND last_birth<? "
                     "RETURNING last_birth", (ns, _MAX_REV)).fetchone()
    if row is None:
        raise k0.OwnerStateError("OWNER_STATE_FR_SEQUENCE_EXHAUSTED")
    return row[0]


def _entity(row):
    return Entity(row[0], row[1], bool(row[2]), row[3], row[4])


def _stage(db, ns, key, expected_rev, value, source_signature):
    head = _head(db, ns, key)
    _cas(head, expected_rev)
    if head and head[1]:
        raise k0.OwnerStateError("OWNER_STATE_FR_TOMBSTONED", detail="已记录删除，保留墓碑，不重新导入旧来源。")
    stage = db.execute("SELECT token,expected_rev=? AND value=? AND source_signature=? FROM fr_staging "
                       "WHERE ns=? AND canonical_key=?", (expected_rev, value, source_signature, ns, key)).fetchone()
    if stage:
        if not stage[1]:
            raise k0.OwnerStateError("OWNER_STATE_FR_PREPARE_CONFLICT", detail="已有不同候选；先用 pending 核对，再确认或撤回。")
        token = stage[0]
    else:
        token = uuid.uuid4().hex
        db.execute("""INSERT INTO fr_staging(ns,canonical_key,expected_rev,token,value,source_signature)
                      VALUES(?,?,?,?,?,?)""", (ns, key, expected_rev, token, value, source_signature))
    return token


def _publish(db, ns, key, expected, token):
    head = _head(db, ns, key)
    if head and not head[1] and head[0] == expected + 1 and head[3] == token:
        return head[0]
    _cas(head, expected)
    if head and head[1]:
        raise k0.OwnerStateError("OWNER_STATE_FR_TOMBSTONED")
    birth = head[2] if head else _next_birth(db, ns)
    args = (ns, key, expected, token)
    changed = db.execute("""INSERT INTO fr_entity
        (ns,canonical_key,revision,birth,deleted,source_signature,value,committed_token)
        SELECT ns,canonical_key,expected_rev+1,?,0,source_signature,value,token FROM fr_staging
        WHERE ns=? AND canonical_key=? AND expected_rev=? AND token=?
        ON CONFLICT(ns,canonical_key) DO UPDATE SET revision=excluded.revision,value=excluded.value,
        source_signature=excluded.source_signature,committed_token=excluded.committed_token
        WHERE fr_entity.revision=excluded.revision-1 AND fr_entity.deleted=0""", (birth, *args))
    if changed.rowcount != 1:
        raise k0.OwnerStateError("OWNER_STATE_FR_PREPARE_MISSING", detail="未发表；重读当前头并核对对应准备票。")
    db.execute("DELETE FROM fr_staging WHERE ns=? AND canonical_key=? AND expected_rev=? AND token=?", args)
    return expected + 1


@dataclass(frozen=True)
class FileRows:
    root: Path
    namespace: Namespace
    nonblocking: bool = False

    @classmethod
    def open(cls, root: Path, *, workspace: str, incarnation: str, domain: str, nonblocking: bool = False) -> FileRows:
        """按既有见证绑定，不因打开仓库创建数据库、命名空间或启动迁移。"""
        root = Path(root)
        if sum(_text_bytes(part) for part in (workspace, incarnation, domain)) > k0._OWNER_STATE_MAX_BYTES:
            raise ValueError("OWNER_STATE_FR_NAMESPACE_LIMIT")
        with k0._owner(root) as owner:
            ticket = k0._confirmed_file_row_ticket(owner)
            with k0._file_row_snapshot(owner, ticket, blocking=not nonblocking) as db:
                if not k0._file_row_schema_current(db):
                    raise k0.OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
            return cls(root, Namespace(owner.key, workspace, incarnation, domain, ticket.epoch), nonblocking)

    @contextmanager
    def _session(self, *, write=False, ready=False):
        if write and ready is not True:
            raise k0.OwnerStateError("OWNER_STATE_FENCED")
        with k0._owner(self.root) as owner:
            ticket = k0._confirmed_file_row_ticket(owner)
            if self.namespace.owner != owner.key or self.namespace.epoch != ticket.epoch:
                raise k0.OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
            if not write:
                with k0._file_row_snapshot(owner, ticket, blocking=not self.nonblocking) as db:
                    if not k0._file_row_schema_current(db):
                        raise k0.OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
                    yield db
                return
            with sqlite_owner_lane(self.root), k0._state(owner, ticket, write=True, nonblocking=self.nonblocking) as (db, _):
                if not k0._file_row_schema_current(db):
                    raise k0.OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
                if db.execute("SELECT 1 FROM meta WHERE state IN ('exporting','exported') LIMIT 1").fetchone():
                    raise k0.OwnerStateError("OWNER_STATE_EXPORT_PENDING")
                if db.execute(f"""SELECT 1 FROM fr_watermark WHERE ns=(
                        SELECT id FROM fr_namespace WHERE {_WHERE_NAMESPACE})
                        AND kind='export' AND canonical_key=?""",
                              (*self.namespace.params(), EXPORT_WATERMARK_KEY)).fetchone():
                    raise k0.OwnerStateError("OWNER_STATE_EXPORT_PENDING")
                yield db

    def mirror_heads(self, keys: tuple[str, ...]) -> dict[str, Entity | None]:
        """同一快照只看指定的头。缺键或负读都不产生行。"""
        if not 0 < len(keys) <= k0._OWNER_STATE_MAX_ENTRIES or len(set(keys)) != len(keys):
            raise ValueError("OWNER_STATE_FR_INVALID_KEY_OR_LIMIT")
        key_bytes = sum(_text_bytes(key) for key in keys)
        if key_bytes > k0._OWNER_STATE_MAX_BYTES:
            raise k0.OwnerStateError("OWNER_STATE_FR_BYTE_LIMIT")
        with self._session() as db:
            ns = _ns(db, self.namespace)
            result = dict.fromkeys(keys)
            if not ns:
                return result
            where = " WHERE ns=? AND canonical_key IN (" + ",".join("?" for _ in keys) + ")"
            args = (ns[0], *keys)
            size = db.execute("SELECT SUM(COALESCE(length(value),0)+COALESCE(length(source_signature),0)) "
                              "FROM fr_entity" + where, args).fetchone()[0]
            if key_bytes + (size or 0) > k0._OWNER_STATE_MAX_BYTES:
                raise k0.OwnerStateError("OWNER_STATE_FR_BYTE_LIMIT")
            for row in db.execute(f"SELECT {_ROW} FROM fr_entity" + where, args):
                result[row[0]] = _entity(row)
            return result

    def commit_observations(self, rows: tuple[Observed, ...], *, still_current: Callable[[], bool],
                            ready: bool = False) -> None:
        """旧写者已发表：在一个 CAS 中确认一组关联文件的镜像。不能接管其他准备或覆盖墓碑。"""
        if not 0 < len(rows) <= k0._OWNER_STATE_MAX_ENTRIES:
            raise ValueError("OWNER_STATE_FR_INVALID_KEY_OR_LIMIT")
        total = 0
        keys = set()
        for row in rows:
            _revision(row.expected_rev)
            if (type(row.value) is not bytes or type(row.source_signature) is not bytes
                    or not row.source_signature or row.key in keys):
                raise ValueError("OWNER_STATE_FR_INVALID_SOURCE_OR_VALUE")
            total += _text_bytes(row.key) + len(row.value) + len(row.source_signature)
            keys.add(row.key)
        if total > k0._OWNER_STATE_MAX_BYTES:
            raise k0.OwnerStateError("OWNER_STATE_FR_BYTE_LIMIT")
        with self._session(write=True, ready=ready) as db:
            if not still_current():
                raise k0.OwnerStateError("OWNER_STATE_FR_SOURCE_CHANGED")
            ns, _ = _ns(db, self.namespace, create=True)
            for row in rows:
                token = _stage(db, ns, row.key, row.expected_rev, row.value, row.source_signature)
                _publish(db, ns, row.key, row.expected_rev, token)
            if not still_current():
                raise k0.OwnerStateError("OWNER_STATE_FR_SOURCE_CHANGED")

    def prepare(self, key: str, *, expected_rev: int, value: bytes, source_signature: bytes,
                ready: bool = False) -> Prepared:
        """在当前头上准备一个有界候选；精确重试取回相同的持久票。"""
        key_bytes = _text_bytes(key)
        _revision(expected_rev)
        if type(value) is not bytes or type(source_signature) is not bytes or not source_signature:
            raise ValueError("OWNER_STATE_FR_INVALID_SOURCE_OR_VALUE")
        if key_bytes + len(value) + len(source_signature) > k0._OWNER_STATE_MAX_BYTES:
            raise k0.OwnerStateError("OWNER_STATE_FR_BYTE_LIMIT")
        with self._session(write=True, ready=ready) as db:
            ns, _ = _ns(db, self.namespace, create=True)
            token = _stage(db, ns, key, expected_rev, value, source_signature)
            return Prepared(self.namespace, key, expected_rev, token)

    def pending(self, key: str, *, expected_rev: int, ready: bool = False) -> tuple[Prepared, bytes, bytes] | None:
        """仅供导入方显式回读和恢复候选，业务读不能在缺行时降级到这一入口。"""
        if ready is not True:
            raise k0.OwnerStateError("OWNER_STATE_FENCED")
        _text_bytes(key)
        _revision(expected_rev)
        with self._session() as db:
            scope = _ns(db, self.namespace)
            head = _head(db, scope[0], key) if scope else None
            _match_revision(head[0] if head else 0, expected_rev)
            if scope is None:
                return None
            row = db.execute("SELECT token,source_signature,value FROM fr_staging WHERE ns=? "
                             "AND canonical_key=? AND expected_rev=?", (scope[0], key, expected_rev)).fetchone()
            return (Prepared(self.namespace, key, expected_rev, row[0]), row[1], row[2]) if row else None

    def discard(self, prepared: Prepared, *, ready: bool = False) -> bool:
        """只撤回指定的未提交准备票；迟到的撤回不能清掉后继票。"""
        if not isinstance(prepared, Prepared) or prepared.namespace != self.namespace:
            raise k0.OwnerStateError("OWNER_STATE_FR_PREPARE_NAMESPACE_MISMATCH")
        _text_bytes(prepared.key)
        _revision(prepared.expected_rev)
        with self._session(write=True, ready=ready) as db:
            scope = _ns(db, self.namespace)
            _cas(_head(db, scope[0], prepared.key) if scope else None, prepared.expected_rev)
            if scope is None:
                return False
            row = db.execute("SELECT token FROM fr_staging WHERE ns=? AND canonical_key=?",
                             (scope[0], prepared.key)).fetchone()
            if row is None:
                return False
            if row[0] != prepared.token:
                raise k0.OwnerStateError("OWNER_STATE_FR_PREPARE_CONFLICT", detail="待处理票已变化；未撤回，请先用 pending 重读。")
            return db.execute("DELETE FROM fr_staging WHERE ns=? AND canonical_key=? AND expected_rev=? AND token=?",
                              (scope[0], prepared.key, prepared.expected_rev, prepared.token)).rowcount == 1

    def commit(self, prepared: Prepared, *, ready: bool = False) -> int:
        """仅发表这张票对应的候选；提交后丢失回执时重试不再推进版本。"""
        if not isinstance(prepared, Prepared) or prepared.namespace != self.namespace:
            raise k0.OwnerStateError("OWNER_STATE_FR_PREPARE_NAMESPACE_MISMATCH")
        key, expected, token = prepared.key, prepared.expected_rev, prepared.token
        _text_bytes(key)
        _revision(expected)
        with self._session(write=True, ready=ready) as db:
            scope = _ns(db, self.namespace)
            if scope is None:
                raise k0.OwnerStateError("OWNER_STATE_FR_PREPARE_MISSING")
            ns = scope[0]
            return _publish(db, ns, key, expected, token)

    def tombstone(self, key: str, *, expected_rev: int, ready: bool = False) -> int:
        """删除同时撤销未提交导入；未导入的旧键也可先留墓碑。"""
        _text_bytes(key)
        _revision(expected_rev)
        with self._session(write=True, ready=ready) as db:
            ns, _ = _ns(db, self.namespace, create=True)
            head = _head(db, ns, key)
            _cas(head, expected_rev)
            if head and head[1]:
                return head[0]
            if head:
                db.execute("""UPDATE fr_entity SET revision=revision+1,deleted=1,value=NULL,committed_token=NULL
                              WHERE ns=? AND canonical_key=? AND revision=?""", (ns, key, expected_rev))
            else:
                db.execute("""INSERT INTO fr_entity(ns,canonical_key,revision,birth,deleted,source_signature)
                              VALUES(?,?,1,?,1,(SELECT source_signature FROM fr_staging WHERE ns=? AND canonical_key=?))""",
                           (ns, key, _next_birth(db, ns), ns, key))
            db.execute("DELETE FROM fr_staging WHERE ns=? AND canonical_key=?", (ns, key))
            return expected_rev + 1

    def head(self, key: str, *, expected_rev: int | None = None) -> Entity | None:
        """区分墓碑和从未发表的键。指定修订时不得返回另一个版本。"""
        _text_bytes(key)
        if expected_rev is not None:
            _revision(expected_rev)
        with self._session() as db:
            scope = _ns(db, self.namespace)
            row = (db.execute(f"SELECT {_ROW} FROM fr_entity WHERE ns=? AND canonical_key=?", (scope[0], key)).fetchone()
                   if scope is not None else None)
            if expected_rev is not None:
                _match_revision(row[1] if row else 0, expected_rev)
            return _entity(row) if row is not None else None

    def get(self, key: str, *, expected_rev: int | None = None) -> Entity | None:
        """仅取可见正文；行源判定应使用 head，不能根据这个方法的 None 回落到旧文件。"""
        head = self.head(key, expected_rev=expected_rev)
        return head if head is not None and not head.deleted else None

    def page(self, *, limit: int, cursor: Cursor | None = None) -> Page:
        """按不变的首次发表序分页。首次页冻结新增上界；每一页在单一快照读当时的已提交版。
        尚未访问的行可在下页反映改写或墓碑；不持长读事务，也不保留历史正文。
        """
        if type(limit) is not int or not 1 <= limit <= k0._OWNER_STATE_MAX_ROWS:
            raise ValueError("OWNER_STATE_FR_PAGE_LIMIT")
        if cursor is not None and (not isinstance(cursor, Cursor) or cursor.namespace != self.namespace
                or type(cursor.after) is not int or type(cursor.upper) is not int or not 0 < cursor.after < cursor.upper):
            raise k0.OwnerStateError("OWNER_STATE_FR_CURSOR_MISMATCH")
        with self._session() as db:
            scope = _ns(db, self.namespace)
            if cursor is not None and (scope is None or cursor.upper > scope[1]):
                raise k0.OwnerStateError("OWNER_STATE_FR_CURSOR_MISMATCH")
            if scope is None:
                return Page((), None)
            ns, newest = scope
            after, upper = (cursor.after, cursor.upper) if cursor else (0, newest)
            where = "FROM fr_entity INDEXED BY fr_visible_keyset WHERE ns=? AND deleted=0 AND birth>? AND birth<=? ORDER BY birth"
            # SQLite 只凭元数据取 BLOB 长度；先核整页字节预算，再读正文，不预取下一页的大件。
            sizes = db.execute("SELECT birth,length(CAST(canonical_key AS BLOB))+length(value)+length(source_signature) "
                               + where + " LIMIT ?", (ns, after, upper, limit + 1))
            last, count, total = after, 0, 0
            following = None
            for birth, size in sizes:
                if type(size) is not int or not 0 < size <= k0._OWNER_STATE_MAX_BYTES:
                    raise k0.OwnerStateError("OWNER_STATE_FR_INVALID_STORED_SIZE")
                if count == limit or total + size > k0._OWNER_STATE_MAX_BYTES:
                    following = Cursor(self.namespace, last, upper)
                    break
                last, count, total = birth, count + 1, total + size
            rows = tuple(_entity(row) for row in db.execute("SELECT " + _ROW + " " + where, (ns, after, last)))
            return Page(rows, following)
