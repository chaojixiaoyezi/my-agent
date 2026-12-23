"""Gateway 延迟消息队列及 canonical 请求定位；旧历史按固定切片重建，未追平不猜测缺失。"""
from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path

from ..common.cache_freshness import cache_stat_signature
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..concurrency.retry import jittered_backoff
from ..conversation import transcript_generation
from ..conversation.message_scan import (
    TRANSCRIPT_MAX_SEGMENT_BYTES,
    TranscriptReader,
    is_verified_transcript_rotation_predecessor,
    manifest_absent_in_settled_dir,
    transcript_coverage_generation,
    transcript_manifest,
)
from ..conversation.models import MessageLogEntry
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import (
    connect_projection_sqlite,
    retire_borrowed_connection,
    scoped_connection,
    sqlite_connection_factory,
)
from ..runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_corruption_recovery_pending,
)
from ..runtime_errors import DataCorruptionError
from ..turn_end import normalize_turn_end_reason


class HistoryIndexPending(DataCorruptionError):
    """本轮已推进有界重建，但还不能裁决请求是否存在。"""


class HistoryLedgerChanged(BlockingIOError):
    """同一安全账本的并发发表使原仅读快照须重取。"""

    error_code = "GATEWAY_HISTORY_LEDGER_VERSION_BUSY"


_LEDGER_CORE_TABLES = frozenset({"coverage", "facts", "repairs"})
_LEDGER_SCHEMA_LOCK = threading.Lock()
_LEDGER_SCHEMA_INSTALLED: OrderedDict[tuple[str, int, int], int] = OrderedDict()
_LEDGER_SCHEMA_MAX_ENTRIES = 2048


def _ledger_schema_key(path: Path, info: os.stat_result) -> tuple[str, int, int]:
    return (str(path.absolute()), info.st_dev, info.st_ino)


def _ledger_schema_cached(path: Path, info: os.stat_result) -> int | None:
    if not info.st_size and not Path(str(path.absolute()) + "-wal").exists():
        return None
    key = _ledger_schema_key(path, info)
    with _LEDGER_SCHEMA_LOCK:
        version = _LEDGER_SCHEMA_INSTALLED.get(key)
        if version is not None:
            _LEDGER_SCHEMA_INSTALLED.move_to_end(key)
        return version


def _remember_ledger_schema(path: Path, info: os.stat_result, schema_version: int) -> None:
    key = _ledger_schema_key(path, info)
    with _LEDGER_SCHEMA_LOCK:
        _LEDGER_SCHEMA_INSTALLED[key] = schema_version
        _LEDGER_SCHEMA_INSTALLED.move_to_end(key)
        while len(_LEDGER_SCHEMA_INSTALLED) > _LEDGER_SCHEMA_MAX_ENTRIES:
            _LEDGER_SCHEMA_INSTALLED.popitem(last=False)


def _forget_ledger_schema(path: Path, info: os.stat_result | None = None) -> None:
    abs_path = str(path.absolute())
    with _LEDGER_SCHEMA_LOCK:
        if info is not None:
            _LEDGER_SCHEMA_INSTALLED.pop((abs_path, info.st_dev, info.st_ino), None)
        else:
            for key in [k for k in _LEDGER_SCHEMA_INSTALLED if k[0] == abs_path]:
                del _LEDGER_SCHEMA_INSTALLED[key]


def _prepare_history_schema(conn, *, empty_birth):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if tables >= _LEDGER_CORE_TABLES:
        if "coverage_revision" not in tables:
            conn.execute('CREATE TABLE IF NOT EXISTS coverage_revision(thread TEXT PRIMARY KEY, revision TEXT NOT NULL)')
        return
    if tables or not empty_birth:
        raise DataCorruptionError("GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING: preserve original ledger for repair")
    conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE coverage(thread TEXT PRIMARY KEY, identity TEXT, cursor INTEGER, stamp TEXT);
        CREATE TABLE coverage_revision(thread TEXT PRIMARY KEY, revision TEXT NOT NULL);
        CREATE TABLE facts(thread TEXT, request TEXT, role TEXT, part TEXT,
            attempt TEXT, reason TEXT, channel_message TEXT,
            PRIMARY KEY(thread,request,role,part,attempt,reason,channel_message));
        CREATE INDEX completed_lookup ON facts(thread,request,role,part,reason,attempt);
        CREATE INDEX channel_lookup ON facts(thread,role,channel_message);
        CREATE TABLE repairs(id INTEGER PRIMARY KEY, source TEXT UNIQUE,
            thread TEXT NOT NULL, request TEXT NOT NULL, final INTEGER NOT NULL,
            queued INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX repair_order ON repairs(thread,queued,id);
        COMMIT;
    ''')


def _is_transient_sqlite_lock_error(exc: BaseException) -> bool:
    """只匹配瞬时 SQLITE_BUSY / SQLITE_LOCKED，绝不掩盖损坏或结构异常。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", 0)
    if code:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


_GATEWAY_HISTORY_SWITCH_META_KEY = "fc120.gateway_history.switched"
_switched_gw_history_owners: set[str] = set()
_reconciled_gw_history_owners: set[str] = set()
_gw_history_close_hook_registered = False


def _clear_switched_gw_history_owners(root: Path | None) -> None:
    if root is None:
        _switched_gw_history_owners.clear()
        _reconciled_gw_history_owners.clear()
        return
    key = str(Path(root))
    _switched_gw_history_owners.discard(key)
    _reconciled_gw_history_owners.discard(key)


def _register_gw_history_close_hook() -> None:
    global _gw_history_close_hook_registered
    if not _gw_history_close_hook_registered:
        from ..user_space import kept_files

        kept_files.register_close_hook(_clear_switched_gw_history_owners)
        _gw_history_close_hook_registered = True


def resolve_gateway_history_owner_scope(storage_root: Path) -> tuple[Path, str] | None:
    """用 extract_user_owner_root 解析会话根目录所属 owner 与会话域相对键，不做系统调用。"""
    from ..user_space.kept_file_families import _valid_wildcard_value, extract_user_owner_root

    split = extract_user_owner_root(Path(storage_root).parts)
    if split is None:
        return None
    owner_root, remainder = split
    if remainder == ("conversations",):
        return owner_root, "conversations"
    if (
        len(remainder) == 5
        and remainder[:3] == ("workspace", "runtime", "workspaces")
        and _valid_wildcard_value(remainder[3])
        and remainder[4] == "conversations"
    ):
        return owner_root, "/".join(remainder)
    return None


def is_owner_gateway_history_marked(owner_root: Path) -> bool:
    _register_gw_history_close_hook()
    key = str(owner_root)
    if key in _switched_gw_history_owners:
        return True
    from ..user_space import kept_files

    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return False
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata' LIMIT 1"
        ).fetchone()
        if has_table is None:
            return False
        row = conn.execute(
            "SELECT value FROM metadata WHERE key=?", (_GATEWAY_HISTORY_SWITCH_META_KEY,),
        ).fetchone()
        marked = row is not None and str(row[0]) == "1"
    if marked:
        _switched_gw_history_owners.add(key)
    return marked


def _iter_owner_legacy_gateway_ledgers(owner_root: Path) -> list[tuple[str, Path]]:
    from ..user_space.kept_file_families import _valid_wildcard_value

    candidates: list[tuple[str, Path]] = [("conversations", owner_root / "conversations" / ".gateway-history.sqlite3")]
    ws_root = owner_root / "workspace" / "runtime" / "workspaces"
    if ws_root.is_dir():
        try:
            with os.scandir(ws_root) as entries:
                ws_names = sorted(
                    entry.name
                    for entry in entries
                    if _valid_wildcard_value(entry.name) and entry.is_dir(follow_symlinks=False)
                )
        except FileNotFoundError:  # absent: workspaces directory removed concurrently
            ws_names = []
        for ws_name in ws_names:
            candidates.append(
                (
                    f"workspace/runtime/workspaces/{ws_name}/conversations",
                    ws_root / ws_name / "conversations" / ".gateway-history.sqlite3",
                )
            )
    found: list[tuple[str, Path]] = []
    for scope_key, db_file in candidates:
        try:
            info = db_file.lstat()
        except FileNotFoundError:  # absent: legacy gateway history sqlite not present
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
        found.append((scope_key, db_file))
    return found


def _read_legacy_gateway_ledger_snapshot(db_file: Path) -> dict | None:
    try:
        info = db_file.lstat()
    except FileNotFoundError:  # absent: legacy gateway history sqlite removed concurrently
        return None
    if info.st_size == 0 and not Path(f"{db_file}-wal").exists():
        return {"repairs": [], "coverage": [], "revisions": [], "facts": []}
    uri = db_file.absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if not tables:
                return {"repairs": [], "coverage": [], "revisions": [], "facts": []}
            if not (_LEDGER_CORE_TABLES <= tables):
                raise DataCorruptionError(
                    "GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING: preserve original ledger for repair"
                )
            repairs = conn.execute(
                "SELECT source,thread,request,final,queued,payload FROM repairs ORDER BY queued,id"
            ).fetchall()
            coverage = conn.execute("SELECT thread,identity,cursor,stamp FROM coverage").fetchall()
            revisions = (
                conn.execute("SELECT thread,revision FROM coverage_revision").fetchall()
                if "coverage_revision" in tables
                else []
            )
            facts = conn.execute(
                "SELECT thread,request,role,part,attempt,reason,channel_message FROM facts"
            ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise DataCorruptionError(
            "GATEWAY_HISTORY_REPAIR_MIGRATION_FAILED: preserve original ledger for repair"
        ) from exc
    return {
        "repairs": repairs,
        "coverage": coverage,
        "revisions": revisions,
        "facts": facts,
    }


def _import_legacy_gateway_ledger_into_tx(conn: sqlite3.Connection, scope_key: str, snap: dict) -> int:
    imported_repairs = 0
    for source, thread, request, final, queued, payload in snap["repairs"]:
        cur = conn.execute(
            "INSERT OR IGNORE INTO gateway_history_repairs("
            "conv_scope,source,thread,request,final,queued,payload) VALUES (?,?,?,?,?,?,?)",
            (scope_key, source, thread, request, int(final), int(queued), payload),
        )
        imported_repairs += cur.rowcount
    for thread, identity, cursor_val, stamp in snap["coverage"]:
        conn.execute(
            "INSERT OR IGNORE INTO gateway_history_coverage(conv_scope,thread,identity,cursor,stamp) "
            "VALUES (?,?,?,?,?)",
            (scope_key, thread, identity, cursor_val, stamp),
        )
    for thread, revision in snap["revisions"]:
        conn.execute(
            "INSERT OR IGNORE INTO gateway_history_coverage_revision(conv_scope,thread,revision) "
            "VALUES (?,?,?)",
            (scope_key, thread, revision),
        )
    for thread, request, role, part, attempt, reason, channel_msg in snap["facts"]:
        conn.execute(
            "INSERT OR IGNORE INTO gateway_history_facts("
            "conv_scope,thread,request,role,part,attempt,reason,channel_message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (scope_key, thread, request, role, part, attempt, reason, channel_msg),
        )
    return imported_repairs


def _unlink_legacy_gateway_ledger(db_file: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal", ".lock"):
        try:
            Path(f"{db_file}{suffix}").unlink()
        except FileNotFoundError:  # absent: legacy gateway history sidecar not present
            pass


def switch_owner_gateway_history(owner_root: Path, *, crash_hook=None) -> int:
    """单写事务切换 owner 网关历史小库：无损搬迁 repairs/coverage/facts -> 打标 -> 提交 -> 删旧库。"""
    from ..user_space import kept_files

    _register_gw_history_close_hook()
    owner_root = Path(owner_root)
    key = str(owner_root)
    discovered = _iter_owner_legacy_gateway_ledgers(owner_root)
    snapshots = [(scope_key, db_file, _read_legacy_gateway_ledger_snapshot(db_file)) for scope_key, db_file in discovered]
    already_marked = False
    imported = 0
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        row = conn.execute(
            "SELECT value FROM metadata WHERE key=?", (_GATEWAY_HISTORY_SWITCH_META_KEY,),
        ).fetchone()
        if row is not None and str(row[0]) == "1":
            already_marked = True
        else:
            for scope_key, _db_file, snap in snapshots:
                if snap is not None:
                    imported += _import_legacy_gateway_ledger_into_tx(conn, scope_key, snap)
            if crash_hook is not None:
                crash_hook("after_import")
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, '1')",
                (_GATEWAY_HISTORY_SWITCH_META_KEY,),
            )
    _switched_gw_history_owners.add(key)
    if already_marked:
        if key not in _reconciled_gw_history_owners:
            _reconcile_owner_gateway_history(owner_root)
        return 0
    _reconciled_gw_history_owners.add(key)
    if crash_hook is not None:
        crash_hook("before_unlink")
    for _scope_key, db_file, _snap in snapshots:
        _unlink_legacy_gateway_ledger(db_file)
    return imported


def _reconcile_owner_gateway_history(owner_root: Path) -> None:
    from ..user_space import kept_files

    key = str(owner_root)
    _reconciled_gw_history_owners.add(key)
    discovered = _iter_owner_legacy_gateway_ledgers(owner_root)
    if not discovered:
        return
    snapshots = [(scope_key, db_file, _read_legacy_gateway_ledger_snapshot(db_file)) for scope_key, db_file in discovered]
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        for scope_key, _db_file, snap in snapshots:
            if snap is not None:
                _import_legacy_gateway_ledger_into_tx(conn, scope_key, snap)
    for _scope_key, db_file, _snap in snapshots:
        _unlink_legacy_gateway_ledger(db_file)


def ensure_owner_gateway_history(owner_root: Path, *, for_write: bool = True) -> bool:
    from ..user_space import kept_files

    _register_gw_history_close_hook()
    key = str(owner_root)
    if key in _switched_gw_history_owners:
        if kept_files.is_writable_process() and key not in _reconciled_gw_history_owners:
            _reconcile_owner_gateway_history(owner_root)
        return True
    if is_owner_gateway_history_marked(owner_root):
        if kept_files.is_writable_process() and key not in _reconciled_gw_history_owners:
            _reconcile_owner_gateway_history(owner_root)
        return True
    if not kept_files.is_writable_process():
        return False
    if not for_write and not _iter_owner_legacy_gateway_ledgers(owner_root):
        return True
    switch_owner_gateway_history(owner_root)
    return True


def inspect_owner_rollback_export_readonly(owner_root: Path) -> tuple[int, bool]:
    """用 readonly_shm=True 稳定快照一次只读检查 (待导回 repairs 数, 是否有 kept_files 状态)，零 WAL/SHM 时间戳写入。"""
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from ..user_space import kept_files

    db_path = kept_files.db_path_for_root(Path(owner_root), "user")
    if not os.path.exists(db_path):
        return 0, False
    with readonly_sqlite_connection(
        db_path,
        blocking=True,
        require_private_directory=False,
        stable_wal_snapshot=True,
        readonly_shm=True,
    ) as conn:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gateway_history_repairs' LIMIT 1"
        ).fetchone()
        repairs = (
            int(conn.execute("SELECT COUNT(*) FROM gateway_history_repairs").fetchone()[0])
            if has_tbl is not None
            else 0
        )
        has_kept = kept_files.has_kept_state(conn)
    return repairs, has_kept


def count_gateway_history_repairs_for_1208(owner_root: Path) -> int:
    """稳定只读快照统计待导回 1208 的未落盘 repairs 条数，不创建或触碰冷 WAL/SHM。"""
    return inspect_owner_rollback_export_readonly(owner_root)[0]


def export_gateway_history_for_1208(owner_root: Path, *, target_root: Path | None = None) -> list[Path]:
    """退回 1208 导回：把待补交 repairs 与覆盖事实写回原位 .gateway-history.sqlite3，不丢未落盘正文。"""
    from ..runtime_db.repository import RuntimeRepository
    from ..user_space import kept_files

    owner_root = Path(owner_root)
    dest_root = owner_root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == owner_root.resolve(strict=False)
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return []
    repo = RuntimeRepository(db_path, read_only=True, existing_only=True)
    with repo._runtime_connection() as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "gateway_history_repairs" not in tables:
            return []
        scopes = [
            str(sc)
            for (sc,) in conn.execute(
                "SELECT DISTINCT conv_scope FROM gateway_history_repairs ORDER BY conv_scope"
            ).fetchall()
        ]
        if not scopes:
            return []
        by_scope: dict[str, dict] = {}
        for sc in scopes:
            by_scope[sc] = {
                "repairs": [
                    tuple(r)
                    for r in conn.execute(
                        "SELECT id,source,thread,request,final,queued,payload "
                        "FROM gateway_history_repairs WHERE conv_scope=? ORDER BY queued,id",
                        (sc,),
                    ).fetchall()
                ],
                "coverage": (
                    [
                        tuple(r)
                        for r in conn.execute(
                            "SELECT thread,identity,cursor,stamp FROM gateway_history_coverage WHERE conv_scope=?",
                            (sc,),
                        ).fetchall()
                    ]
                    if "gateway_history_coverage" in tables
                    else []
                ),
                "revisions": (
                    [
                        tuple(r)
                        for r in conn.execute(
                            "SELECT thread,revision FROM gateway_history_coverage_revision WHERE conv_scope=?",
                            (sc,),
                        ).fetchall()
                    ]
                    if "gateway_history_coverage_revision" in tables
                    else []
                ),
                "facts": (
                    [
                        tuple(r)
                        for r in conn.execute(
                            "SELECT thread,request,role,part,attempt,reason,channel_message "
                            "FROM gateway_history_facts WHERE conv_scope=?",
                            (sc,),
                        ).fetchall()
                    ]
                    if "gateway_history_facts" in tables
                    else []
                ),
            }

    written: list[Path] = []
    for sc, data in by_scope.items():
        if not (data["repairs"] or data["coverage"] or data["facts"]):
            continue
        dest_db = dest_root.joinpath(*sc.split("/"), ".gateway-history.sqlite3")
        ensure_private_dir(dest_db.parent)
        tmp_db = dest_db.parent / f".gateway-history.{uuid.uuid4().hex}.tmp.sqlite3"
        replaced = False
        try:
            from ..io.sqlite_scope import ensure_private_sqlite_birth

            ensure_private_sqlite_birth(tmp_db)
            with closing(sqlite3.connect(tmp_db)) as out_conn:
                out_conn.execute("PRAGMA journal_mode=DELETE")
                out_conn.execute("PRAGMA synchronous=FULL")
                _prepare_history_schema(out_conn, empty_birth=True)
                with out_conn:
                    out_conn.executemany(
                        "INSERT OR REPLACE INTO repairs(id,source,thread,request,final,queued,payload) "
                        "VALUES (?,?,?,?,?,?,?)",
                        data["repairs"],
                    )
                    out_conn.executemany(
                        "INSERT OR REPLACE INTO coverage(thread,identity,cursor,stamp) VALUES (?,?,?,?)",
                        data["coverage"],
                    )
                    out_conn.executemany(
                        "INSERT OR REPLACE INTO coverage_revision(thread,revision) VALUES (?,?)",
                        data["revisions"],
                    )
                    out_conn.executemany(
                        "INSERT OR IGNORE INTO facts(thread,request,role,part,attempt,reason,channel_message) "
                        "VALUES (?,?,?,?,?,?,?)",
                        data["facts"],
                    )
            if os.name == "posix":
                os.chmod(tmp_db, 0o600)
            tmp_db.replace(dest_db)
            replaced = True
            kept_files._sync_parent_dir(dest_db.parent)
            written.append(dest_db)
        finally:
            for suffix in ("", "-journal", "-wal", "-shm"):
                if not replaced or suffix:
                    try:
                        Path(f"{tmp_db}{suffix}").unlink()
                    except FileNotFoundError:  # absent: temporary export sqlite sidecar not created
                        pass

    if in_place and written:
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for tbl in (
                "gateway_history_repairs",
                "gateway_history_coverage",
                "gateway_history_coverage_revision",
                "gateway_history_facts",
            ):
                if tbl in tables:
                    conn.execute(f"DELETE FROM {tbl}")
            if "metadata" in tables:
                conn.execute(
                    "DELETE FROM metadata WHERE key=?", (_GATEWAY_HISTORY_SWITCH_META_KEY,),
                )
        kept_files.close_connections(owner_root, scope="user")
        _clear_switched_gw_history_owners(owner_root)
    return written


class _TupleCursor:
    """将 RuntimeRepository 的 sqlite3.Row 游标归一化为原历史小库一致的 tuple 行。"""

    __slots__ = ("_cursor",)

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    def fetchone(self):
        row = self._cursor.fetchone()
        return tuple(row) if row is not None else None

    def fetchall(self):
        return [tuple(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield tuple(row)


class _RuntimeGatewayHistoryAdapter:
    """将 GatewayHistoryLedger 连接调用透明映射至 owner runtime.db 的 gateway_history_* 表。"""

    def __init__(self, conn, conv_scope: str, *, read_only: bool = False) -> None:
        self._conn = conn
        self._scope = conv_scope
        self._read_only = read_only

    @property
    def in_transaction(self) -> bool:
        return bool(self._conn.in_transaction)

    def commit(self) -> None:
        if not self._read_only and self._conn.in_transaction:
            self._conn.commit()

    def rollback(self) -> None:
        if not self._read_only and self._conn.in_transaction:
            self._conn.rollback()

    def _exec(self, sql: str, params: tuple = ()) -> _TupleCursor:
        return _TupleCursor(self._conn.execute(sql, params))

    def execute(self, sql: str, params: tuple | list = ()):
        normalized = " ".join(sql.strip().split())
        upper = normalized.upper()
        tup = tuple(params)
        if upper in ("BEGIN", "BEGIN IMMEDIATE"):
            if not self._read_only and not self._conn.in_transaction:
                return self._exec(normalized)
            return self._exec("SELECT 1")
        if upper == "COMMIT":
            self.commit()
            return self._exec("SELECT 1")
        if upper == "ROLLBACK":
            self.rollback()
            return self._exec("SELECT 1")
        if "name='coverage_revision'" in normalized and upper.startswith("SELECT 1 FROM SQLITE_"):
            return self._exec("SELECT 1")
        if normalized == "SELECT identity,cursor,stamp FROM coverage WHERE thread=?":
            return self._exec(
                "SELECT identity,cursor,stamp FROM gateway_history_coverage WHERE conv_scope=? AND thread=?",
                (self._scope, *tup),
            )
        if normalized == "INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)":
            return self._exec(
                "INSERT OR REPLACE INTO gateway_history_coverage(conv_scope,thread,identity,cursor,stamp) "
                "VALUES(?,?,?,?,?)",
                (self._scope, *tup),
            )
        if normalized == "DELETE FROM coverage WHERE thread=?":
            return self._exec(
                "DELETE FROM gateway_history_coverage WHERE conv_scope=? AND thread=?",
                (self._scope, *tup),
            )
        if " FROM coverage WHERE " in normalized:
            rewritten = normalized.replace(
                " FROM coverage WHERE ",
                " FROM gateway_history_coverage WHERE conv_scope=? AND ",
                1,
            )
            return self._exec(rewritten, (self._scope, *tup))
        if normalized.startswith("UPDATE coverage SET "):
            suffix = normalized[len("UPDATE coverage ") :]
            if " WHERE " in suffix:
                return self._exec(
                    f"UPDATE gateway_history_coverage {suffix} AND conv_scope=?",
                    (*tup, self._scope),
                )
            return self._exec(
                f"UPDATE gateway_history_coverage {suffix} WHERE conv_scope=?",
                (*tup, self._scope),
            )
        if normalized == "SELECT revision FROM coverage_revision WHERE thread=?":
            return self._exec(
                "SELECT revision FROM gateway_history_coverage_revision WHERE conv_scope=? AND thread=?",
                (self._scope, *tup),
            )
        if normalized == "INSERT OR REPLACE INTO coverage_revision VALUES(?,?)":
            return self._exec(
                "INSERT OR REPLACE INTO gateway_history_coverage_revision(conv_scope,thread,revision) "
                "VALUES(?,?,?)",
                (self._scope, *tup),
            )
        if normalized == "DELETE FROM coverage_revision WHERE thread=?":
            return self._exec(
                "DELETE FROM gateway_history_coverage_revision WHERE conv_scope=? AND thread=?",
                (self._scope, *tup),
            )
        if normalized == (
            "DELETE FROM facts WHERE rowid IN (SELECT rowid FROM facts WHERE thread=? LIMIT 500)"
        ):
            return self._exec(
                "DELETE FROM gateway_history_facts WHERE rowid IN ("
                "SELECT rowid FROM gateway_history_facts WHERE conv_scope=? AND thread=? LIMIT 500)",
                (self._scope, *tup),
            )
        if normalized == "INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?)":
            return self._exec(
                "INSERT OR IGNORE INTO gateway_history_facts("
                "conv_scope,thread,request,role,part,attempt,reason,channel_message) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (self._scope, *tup),
            )
        if " FROM facts WHERE thread=?" in normalized:
            rewritten = normalized.replace(
                " FROM facts WHERE thread=?",
                " FROM gateway_history_facts WHERE conv_scope=? AND thread=?",
                1,
            )
            return self._exec(rewritten, (self._scope, *tup))
        if normalized == (
            "INSERT OR IGNORE INTO repairs(source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?)"
        ):
            return self._exec(
                "INSERT OR IGNORE INTO gateway_history_repairs("
                "conv_scope,source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?,?)",
                (self._scope, *tup),
            )
        if normalized == "DELETE FROM repairs WHERE id=?":
            return self._exec(
                "DELETE FROM gateway_history_repairs WHERE conv_scope=? AND id=?",
                (self._scope, *tup),
            )
        if " FROM repairs WHERE " in normalized:
            rewritten = normalized.replace(
                " FROM repairs WHERE ",
                " FROM gateway_history_repairs WHERE conv_scope=? AND ",
                1,
            )
            return self._exec(rewritten, (self._scope, *tup))
        if normalized.endswith(" FROM repairs"):
            rewritten = normalized[: -len(" FROM repairs")] + " FROM gateway_history_repairs WHERE conv_scope=?"
            return self._exec(rewritten, (self._scope, *tup))
        return self._exec(sql, tup)


def read_runtime_gateway_history_state(owner_root: Path, conv_scope: str, thread_id: str, *, include_revision: bool = False):
    if not ensure_owner_gateway_history(owner_root, for_write=False):
        return (False, None, None) if include_revision else (False, None)
    from ..user_space import kept_files

    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return (False, None, None) if include_revision else (False, None)
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        adapter = _RuntimeGatewayHistoryAdapter(conn, conv_scope, read_only=True)
        pending = adapter.execute("SELECT 1 FROM repairs WHERE thread=? LIMIT 1", (thread_id,)).fetchone()
        coverage = adapter.execute(
            "SELECT identity,cursor,stamp FROM coverage WHERE thread=?", (thread_id,),
        ).fetchone()
        covered = (
            GatewayHistoryLedger.covered_revision(adapter, thread_id, coverage)
            if include_revision and coverage is not None
            else None
        )
    return (pending is not None, coverage, covered) if include_revision else (pending is not None, coverage)


class GatewayHistoryLedger:
    def __init__(self, store):
        self.store = store
        self.path = Path(store.storage.root) / '.gateway-history.sqlite3'
        self._owner_scope = resolve_gateway_history_owner_scope(Path(store.storage.root))

    @property
    def uses_runtime_db(self) -> bool:
        if self._owner_scope is None:
            return False
        from ..user_space import kept_files

        if kept_files.is_writable_process():
            return True
        return is_owner_gateway_history_marked(self._owner_scope[0])

    def _active_owner_target(self, *, for_write: bool = False) -> tuple[Path, str] | None:
        if self._owner_scope is None:
            return None
        if not ensure_owner_gateway_history(self._owner_scope[0], for_write=for_write):
            return None
        return self._owner_scope

    def read_thread_state(self, thread_id: str, *, include_revision: bool = False):
        target = self._active_owner_target()
        if target is None:
            return (False, None, None) if include_revision else (False, None)
        return read_runtime_gateway_history_state(target[0], target[1], thread_id, include_revision=include_revision)

    def generation_identity(self) -> tuple:
        from ..user_space import kept_files

        owner_root = self._owner_scope[0] if self._owner_scope is not None else self.path.parent
        db_path = kept_files.db_path_for_root(owner_root, "user")
        identities = []
        for candidate in (self.path.parent, db_path):
            try:
                info = candidate.lstat()
            except OSError:  # absent: directory or runtime.db not created yet
                identities.append(None)
            else:
                identities.append((info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)))
        return tuple(identities)

    def has_user_channel_fact(self, thread_id: str, request_id: str, client_message_id: str) -> bool:
        target = self._active_owner_target()
        if target is None:
            return False
        from ..user_space import kept_files

        owner_root, conv_scope = target
        db_path = kept_files.db_path_for_root(owner_root, "user")
        if not os.path.exists(db_path):
            return False
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            row = conn.execute(
                "SELECT 1 FROM gateway_history_facts "
                "WHERE conv_scope=? AND thread=? AND request=? AND role='user' AND channel_message=? LIMIT 1",
                (conv_scope, thread_id, request_id, client_message_id),
            ).fetchone()
        return row is not None

    def has_any_repairs(self) -> bool:
        target = self._active_owner_target()
        if target is None:
            return False
        from ..user_space import kept_files

        owner_root, conv_scope = target
        db_path = kept_files.db_path_for_root(owner_root, "user")
        if not os.path.exists(db_path):
            return False
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            row = conn.execute(
                "SELECT 1 FROM gateway_history_repairs WHERE conv_scope=? LIMIT 1",
                (conv_scope,),
            ).fetchone()
        return row is not None

    def record_appended_entry_in_tx(
        self,
        entry: MessageLogEntry,
        post_revision: tuple | None = None,
        post_snapshot: tuple | None = None,
        rot_token: str | None = None,
    ) -> None:
        """在消息追加所在的同一个 runtime.db 事务内直接登记事实并推进覆盖水位。"""
        target = self._active_owner_target(for_write=True)
        if target is None:
            return
        with self.connection(durable=False) as conn:
            metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
            conn.execute(
                "INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?)",
                (
                    entry.thread_id,
                    str(metadata.get("gateway_request_id") or ""),
                    entry.role,
                    str(metadata.get("assistant_part_id") or "final").strip() or "final",
                    str(metadata.get("gateway_execution_attempt_id") or ""),
                    normalize_turn_end_reason(metadata.get("turn_end_reason")),
                    entry.channel_message_id,
                ),
            )
            revision = self.store.messages.history_revision(entry.thread_id) if post_revision is None else post_revision
            identity, end, stamp = self._snapshot(entry.thread_id) if post_snapshot is None else post_snapshot
            conn.execute("INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)", (entry.thread_id, identity, end, stamp))
            proof: dict[str, object] = {"revision": revision, "coverage": (identity, end, stamp)}
            if rot_token is not None:
                proof["rotation_generation"] = rot_token
            elif post_snapshot is None:
                source_path = self.store.storage.message_path(entry.thread_id)
                generation = transcript_coverage_generation(source_path, identity, stamp)
                if generation is not None:
                    proof["rotation_generation"] = generation[0]
            conn.execute("INSERT OR REPLACE INTO coverage_revision VALUES(?,?)", (entry.thread_id, json.dumps(proof)))

    @contextmanager
    def read_connection(self, *, blocking=True, sqlite_timeout=5.0):
        """无文件锁借用只读 WAL 快照连接；库未建好或 WAL 过渡中时返回 None，不写盘、不提交。"""
        target = self._active_owner_target()
        if target is not None:
            from ..user_space import kept_files

            owner_root, conv_scope = target
            db_path = kept_files.db_path_for_root(owner_root, "user")
            if not os.path.exists(db_path):
                yield None
                return
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                yield _RuntimeGatewayHistoryAdapter(conn, conv_scope, read_only=True)
            return
        abs_path = self.path.absolute()
        wait_s = 0.0 if not blocking else max(0.0, float(sqlite_timeout))

        def _sidecar(suffix: str):
            try:
                s_info = Path(str(abs_path) + suffix).lstat()
            except FileNotFoundError:
                return None
            if not stat.S_ISREG(s_info.st_mode):
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            # SQLite 关闭最后一条连接摘除 WAL/SHM 时，lstat 可能短暂看到 st_nlink==0 的过渡态；按不存在处理。
            if s_info.st_nlink == 0 and suffix in ("-wal", "-shm"):
                return None
            if s_info.st_nlink != 1:
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            return s_info

        for _attempt in range(3):
            try:
                info = abs_path.lstat()
            except FileNotFoundError:
                yield None
                return
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            wal_info = _sidecar("-wal")
            shm_info = _sidecar("-shm")
            journal_info = _sidecar("-journal")
            if not info.st_size and wal_info is None:
                yield None
                return

            def _verify_schema_ro(ro_conn, *, db_info=info) -> bool:
                cached_version = _ledger_schema_cached(abs_path, db_info)
                current_version = ro_conn.execute("PRAGMA schema_version").fetchone()[0]
                if cached_version is not None and cached_version == current_version:
                    return True
                tables = {row[0] for row in ro_conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                if not (tables >= _LEDGER_CORE_TABLES and "coverage_revision" in tables):
                    return False
                _remember_ledger_schema(abs_path, db_info, current_version)
                return True

            if wal_info is None and shm_info is None and journal_info is None:
                if runtime_db_corruption_recovery_pending(abs_path):
                    yield None
                    return
                uri = abs_path.as_uri() + "?mode=ro&immutable=1"
                conn = None
                retry = False
                data_version = None

                def _cold_snapshot_intact(*, ro_conn=None, expected_data_version=None) -> bool:
                    try:
                        current = abs_path.lstat()
                    except FileNotFoundError:
                        return False
                    if (
                        (current.st_dev, current.st_ino, current.st_size,
                         current.st_mtime_ns, current.st_ctime_ns, current.st_nlink)
                        != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, 1)
                        or any(_sidecar(s) is not None for s in ("-wal", "-shm", "-journal"))
                        or runtime_db_corruption_recovery_pending(abs_path)
                    ):
                        return False
                    if ro_conn is not None and expected_data_version is not None:
                        return ro_conn.execute("PRAGMA data_version").fetchone()[0] == expected_data_version
                    return True

                try:
                    conn = open_budgeted_sqlite(
                        abs_path, uri, uri=True, timeout=wait_s, factory=sqlite_connection_factory()
                    )
                    try:
                        conn.execute("PRAGMA query_only=ON")
                        conn.execute("BEGIN")
                        if not _verify_schema_ro(conn):
                            conn.rollback()
                            conn.close()
                            conn = None
                        else:
                            data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                            if not _cold_snapshot_intact(ro_conn=conn, expected_data_version=data_version):
                                conn.rollback()
                                conn.close()
                                conn = None
                                retry = not runtime_db_corruption_recovery_pending(abs_path)
                    except BaseException:
                        if conn is not None:
                            conn.close()
                            conn = None
                        raise
                except RuntimeDatabaseDeferred:
                    if not runtime_db_corruption_recovery_pending(abs_path):
                        raise
                    conn = None
                except sqlite3.DatabaseError as exc:
                    if getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        raise
                    _forget_ledger_schema(abs_path, info)
                    conn = None
                if retry:
                    continue
                caller_exc = None
                try:
                    yield conn
                except BaseException as exc:
                    caller_exc = exc
                    if conn is not None and isinstance(exc, sqlite3.DatabaseError):
                        if not _cold_snapshot_intact():
                            raise HistoryLedgerChanged("history version changed during immutable read") from exc
                    raise
                finally:
                    try:
                        if conn is not None and caller_exc is None:
                            if not _cold_snapshot_intact(ro_conn=conn, expected_data_version=data_version):
                                raise HistoryLedgerChanged("history version changed during immutable verification")
                    finally:
                        if conn is not None:
                            try:
                                if conn.in_transaction:
                                    conn.rollback()
                            finally:
                                conn.close()
                return

            if wal_info is None or shm_info is None:
                if _attempt < 2:
                    time.sleep(0.001)
                    continue
                yield None
                return

            conn = None
            with ExitStack() as stack:
                def connect_ro():
                    return connect_projection_sqlite(
                        abs_path, read_only=True, timeout=max(0.0, float(sqlite_timeout)), reusable=True
                    )

                def begin(ro_conn):
                    ro_conn.execute(f"PRAGMA busy_timeout={int(wait_s * 1000)}")
                    ro_conn.execute("PRAGMA query_only=ON")
                    ro_conn.execute("BEGIN")
                    if not _verify_schema_ro(ro_conn):
                        raise DataCorruptionError("GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING: preserve original ledger for repair")

                try:
                    conn = stack.enter_context(
                        scoped_connection(
                            abs_path, True, connect_ro, admission_wait_seconds=wait_s,
                            shared=(type(self).__qualname__, "read"), prepare=begin,
                        )
                    )
                    current = abs_path.lstat()
                    if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                        retire_borrowed_connection(conn, DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: read retired"))
                        stack.close()
                        conn = None
                except RuntimeDatabaseDeferred:
                    if not runtime_db_corruption_recovery_pending(abs_path):
                        raise
                    conn = None
                except DataCorruptionError:
                    _forget_ledger_schema(abs_path, info)
                    conn = None
                except sqlite3.DatabaseError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        _forget_ledger_schema(abs_path, info)
                        conn = None
                    elif code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY) and _attempt < 2:
                        continue
                    else:
                        raise
                caller_exc = None
                try:
                    yield conn
                except BaseException as exc:
                    caller_exc = exc
                    raise
                finally:
                    if conn is not None and caller_exc is None:
                        try:
                            current = abs_path.lstat()
                        except FileNotFoundError:
                            current = None
                        if current is None or (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                            err = DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: read retired")
                            retire_borrowed_connection(conn, err)
                            raise err
                return
        yield None

    @contextmanager
    def connection(self, *, blocking=True, sqlite_timeout=5.0, repair_thread=None, read_only=False, durable=False):
        if read_only:
            with self.read_connection(blocking=blocking, sqlite_timeout=sqlite_timeout) as conn:
                yield conn
            return
        target = self._active_owner_target(for_write=True)
        if target is not None:
            from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
            from ..user_space import kept_files

            owner_root, conv_scope = target
            db_path = kept_files.db_path_for_root(owner_root, "user")
            db_key = str(db_path)
            if kept_files._LOCAL.txn_depth.get(db_key, 0) > 0:
                with kept_files.transaction(owner_root, scope="user", durable=durable) as conn:
                    yield _RuntimeGatewayHistoryAdapter(conn, conv_scope)
                return
            repo = kept_files._user_repo(owner_root, writable=True)
            durability = SQLiteCommitDurability.PRE_EFFECT if durable else SQLiteCommitDurability.POST_EFFECT
            with sqlite_commit_durability(durability), repo.transaction() as conn:
                conn.execute("BEGIN" if repair_thread is not None else "BEGIN IMMEDIATE")
                yield _RuntimeGatewayHistoryAdapter(conn, conv_scope)
            return
        ensure_private_dir(self.path.parent)
        abs_path = self.path.absolute()
        needs_birth_lock = False
        if repair_thread is None:
            try:
                pre_info = abs_path.lstat()
            except FileNotFoundError:
                needs_birth_lock = True
            else:
                if (not stat.S_ISREG(pre_info.st_mode) or pre_info.st_nlink != 1
                        or (not pre_info.st_size and not Path(str(abs_path) + "-wal").exists())
                        or stat.S_IMODE(pre_info.st_mode) != 0o600
                        or _ledger_schema_cached(abs_path, pre_info) is None):
                    needs_birth_lock = True
        # 仅在建库出生/权限修复/表结构升级时取文件锁；稳态调用跳过路径锁，由 SQLite WAL 短事务仲裁。
        scope = locked_json_path(self.path, blocking=blocking) if needs_birth_lock else nullcontext()
        with scope:
            if repair_thread is None:
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                                 getattr(os, 'O_NOFOLLOW', 0), 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            if repair_thread is None and stat.S_IMODE(info.st_mode) != 0o600:
                os.chmod(self.path, 0o600, follow_symlinks=False)

            def connect():
                uri = abs_path.as_uri() + "?mode=rw"
                conn = (connect_projection_sqlite(abs_path, timeout=sqlite_timeout, reusable=True)
                        if os.name == "posix" else
                        sqlite3.connect(uri, uri=True, timeout=sqlite_timeout, factory=sqlite_connection_factory()))
                try:
                    conn.execute('PRAGMA synchronous=NORMAL')
                    conn.execute('PRAGMA journal_size_limit=1048576')
                    return conn
                except BaseException:
                    conn.close()
                    raise

            def prepare(conn):
                busy_ms = 0 if not blocking else int(max(0.0, float(sqlite_timeout)) * 1000)
                conn.execute(f'PRAGMA busy_timeout={busy_ms}')
                conn.execute('PRAGMA synchronous=FULL' if durable else 'PRAGMA synchronous=NORMAL')
                if repair_thread is None:
                    cached_version = _ledger_schema_cached(abs_path, info)
                    current_version = conn.execute('PRAGMA schema_version').fetchone()[0]
                    if cached_version is None or cached_version != current_version:
                        _forget_ledger_schema(abs_path, info)
                        _prepare_history_schema(conn, empty_birth=not info.st_size)
                        post_info = self.path.lstat()
                        post_version = conn.execute('PRAGMA schema_version').fetchone()[0]
                        _remember_ledger_schema(abs_path, post_info, post_version)

            max_retries = 3 if (blocking and float(sqlite_timeout) > 0) else 0
            retry_attempt = 0
            while True:
                cm = scoped_connection(
                    self.path, False, connect, admission_wait_seconds=sqlite_timeout,
                    scope_tag=(type(self).__qualname__, "write") if os.name == "posix" else None,
                    prepare=prepare,
                )
                conn = None
                entered = False
                try:
                    conn = cm.__enter__()
                    entered = True
                    current = self.path.lstat()
                    if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                        raise DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: index transaction not_started")
                    conn.execute('BEGIN' if repair_thread is not None else 'BEGIN IMMEDIATE')
                except BaseException as exc:
                    if entered:
                        try:
                            if conn.in_transaction:
                                conn.rollback()
                        finally:
                            cm.__exit__(type(exc), exc, exc.__traceback__)
                    if retry_attempt < max_retries and _is_transient_sqlite_lock_error(exc):
                        retry_attempt += 1
                        time.sleep(jittered_backoff(retry_attempt, base_delay=0.01, max_delay=0.08))
                        continue
                    raise
                break
            try:
                yield conn
                current = self.path.lstat()
                if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                    raise DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: inspect original effects before retry")
                conn.commit()
            except BaseException as exc:
                try:
                    conn.rollback()
                finally:
                    cm.__exit__(type(exc), exc, exc.__traceback__)
                raise
            else:
                cm.__exit__(None, None, None)

    def _snapshot(self, thread):
        path = self.store.storage.message_path(thread)
        if manifest_absent_in_settled_dir(path):
            try:
                info = path.lstat()
            except FileNotFoundError:  # absent: unsegmented transcript not created yet
                return 'missing', 0, 'missing'
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and transcript_generation.is_known_clean_head(cache_stat_signature(info))
            ):
                identity = json.dumps([info.st_dev, info.st_ino, 0, ""])
                stamp = json.dumps([info.st_size, info.st_mtime_ns, info.st_ctime_ns])
                return identity, info.st_size, stamp
        if not path.exists() and transcript_manifest(path) is None:
            return 'missing', 0, 'missing'
        with TranscriptReader(path) as reader:
            stat_info = os.fstat(reader.hot.fileno())
            identity = json.dumps([stat_info.st_dev, stat_info.st_ino, reader.base,
                                   (reader.manifest or {}).get('chain_sha256', '')])
            return identity, reader.end, json.dumps([stat_info.st_size, stat_info.st_mtime_ns, stat_info.st_ctime_ns])

    @staticmethod
    def _coverage_proof(conn, thread, coverage):
        row = conn.execute('SELECT revision FROM coverage_revision WHERE thread=?', (thread,)).fetchone()
        if row is None or coverage is None:
            return None
        proof = json.loads(row[0])
        if not isinstance(proof, dict) or proof.get("coverage") != list(coverage):
            return None
        return proof

    @staticmethod
    def covered_revision(conn, thread, coverage):
        proof = GatewayHistoryLedger._coverage_proof(conn, thread, coverage)
        return json.dumps(proof.get("revision")) if proof is not None else None

    def append_index_ready(self, conn, thread, *, progress=None, read_only: bool = False):
        """提交者只追加已经覆盖的账本及紧随原正常提交的小尾段。"""
        revision = self.store.messages.history_revision(thread)
        manifest_rev, hot_rev = (
            revision if isinstance(revision, tuple) and len(revision) == 2 else (object(), None)
        )
        if manifest_rev is None and hot_rev is None:
            identity, end, stamp = "missing", 0, "missing"
        elif (
            manifest_rev is None
            and isinstance(hot_rev, tuple)
            and len(hot_rev) >= 5
            and transcript_generation.is_known_clean_head(hot_rev[:5])
        ):
            identity = json.dumps([hot_rev[0], hot_rev[1], 0, ""])
            end = hot_rev[2]
            stamp = json.dumps([hot_rev[2], hot_rev[3], hot_rev[4]])
        else:
            identity, end, stamp = self._snapshot(thread)
        row = conn.execute('SELECT identity,cursor,stamp FROM coverage WHERE thread=?', (thread,)).fetchone()
        if row is not None and tuple(row) == (identity, end, stamp):
            if self.covered_revision(conn, thread, row) == json.dumps(revision):
                if progress is not None:
                    progress["verified_revision"] = revision
                return True
            if progress is not None:
                progress.pop("verified_revision", None)
            return False if read_only else self.catch_up(conn, thread, progress=progress)
        if progress is not None:
            progress.pop("verified_revision", None)
        if read_only:
            return False
        if end == 0:
            return self.catch_up(conn, thread, progress=progress)
        if row is not None and type(row[1]) is int and 0 <= row[1] <= end and end - row[1] <= 256 * 1024:
            # 空账本的首条原文才有 inode；用原空修订证明区分首次创建和既有原文被替换。
            if row[1] < end and (
                row[0] == identity or (tuple(row) == ('missing', 0, 'missing')
                                       and self.covered_revision(conn, thread, row) == json.dumps((None, None)))
            ):
                return self.catch_up(conn, thread, progress=progress)
            if row[0] != identity:
                return self.catch_up(conn, thread, progress=progress, rotation_rebind_only=True)
        return False

    def catch_up(self, conn, thread, *, progress=None, rotation_rebind_only: bool = False):
        revision = self.store.messages.history_revision(thread)
        identity, end, stamp = self._snapshot(thread)
        removed = 0
        previous = conn.execute('SELECT identity,cursor,stamp FROM coverage WHERE thread=?', (thread,)).fetchone()
        source_path = self.store.storage.message_path(thread)
        try:
            previous_proof = self._coverage_proof(conn, thread, previous) if previous is not None else None
        except (TypeError, ValueError, RecursionError):
            previous_proof = None
        previous_generation = previous_proof.get('rotation_generation') if previous_proof is not None else None
        valid = False
        rebound = False
        if previous is not None and type(previous[1]) is int and 0 <= previous[1] <= end:
            if previous[0] == identity:
                valid = previous[1] != end or previous[2] == stamp
            else:
                rebound = is_verified_transcript_rotation_predecessor(
                    source_path, previous[0], identity, old_stamp=previous[2], old_generation=previous_generation
                )
                valid = rebound
        cursor = previous[1] if valid else 0
        if rotation_rebind_only and (not valid or end - cursor > 256 * 1024):
            # 在线提交只消费已验证的轮转和有界尾部，重置仍由后台逐片推进。
            return False
        reset_batch = ('DELETE FROM facts WHERE rowid IN '
                       '(SELECT rowid FROM facts WHERE thread=? LIMIT 500)')
        if not valid and conn.execute(
            'SELECT 1 FROM facts WHERE thread=? LIMIT 1 OFFSET 500', (thread,)
        ).fetchone():
            removed = conn.execute(reset_batch, (thread,)).rowcount
            conn.execute('DELETE FROM coverage_revision WHERE thread=?', (thread,))
            conn.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)', (thread, 'reset', 0, ''))
            if progress is not None:
                progress.update(cursor_before=0, cursor_after=0, source_end=end, reset_removed=removed)
                progress.pop("verified_revision", None)
            return False
        cursor_before = cursor
        rows = []
        if cursor < end:
            start = cursor
            with TranscriptReader(source_path) as reader:
                reader.seek(cursor)
                for _ in range(500):
                    remaining = min(end - cursor, 1024 * 1024 - (cursor - start))
                    if remaining <= 0:
                        break
                    raw = reader.readline(remaining + 1)
                    if len(raw) > remaining:
                        if cursor != start:
                            break
                        # 原canonical允许单条大消息；只对首条借用现有64MiB上限，随后结束此片。
                        reader.seek(cursor)
                        raw = reader.readline(TRANSCRIPT_MAX_SEGMENT_BYTES + 1)
                        if len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES:
                            raise HistoryIndexPending("GATEWAY_HISTORY_ROW_EXCEEDS_BUDGET: unchanged cursor, no append")
                    if not raw.endswith(b"\n"):
                        raise DataCorruptionError("GATEWAY_HISTORY_TRUNCATED: no complete canonical row")
                    cursor = reader.tell()
                    try:
                        value = json.loads(raw)
                    except (ValueError, UnicodeError):
                        if reader.manifest is not None:
                            raise DataCorruptionError("GATEWAY_HISTORY_COLD_ROW_INVALID: index not complete") from None
                        logging.getLogger(__name__).warning("JSONL_ROW_SKIPPED context=gateway.dedupe offset=%s", cursor - len(raw))
                        continue
                    if not isinstance(value, dict):
                        if reader.manifest is not None:
                            raise DataCorruptionError("GATEWAY_HISTORY_COLD_ROW_INVALID: index not complete")
                        logging.getLogger(__name__).warning("JSONL_ROW_SKIPPED context=gateway.dedupe offset=%s", cursor - len(raw))
                        continue
                    rows.append(MessageLogEntry.from_dict(value))
        # BEGIN 保留原覆盖快照，解析原文时不占 SQLite 写锁；如果另一线程
        # 已先提交，由 SQLITE_BUSY_SNAPSHOT 退回维护队列。
        if not valid:
            removed = conn.execute(reset_batch, (thread,)).rowcount
        for row in rows:
            metadata = row.metadata if isinstance(row.metadata, dict) else {}
            conn.execute('INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?)', (
                thread, str(metadata.get('gateway_request_id') or ''), row.role,
                str(metadata.get('assistant_part_id') or 'final').strip() or 'final',
                str(metadata.get('gateway_execution_attempt_id') or ''),
                normalize_turn_end_reason(metadata.get('turn_end_reason')), row.channel_message_id))
        current_identity, current_end, current_stamp = self._snapshot(thread)
        if identity != current_identity or current_end < end or (current_end == end and current_stamp != stamp):
            raise DataCorruptionError('GATEWAY_HISTORY_SOURCE_CHANGED: canonical changed during indexing')
        current_revision = self.store.messages.history_revision(thread)
        covered = cursor == current_end and current_revision == revision
        if (valid and not rows and covered and previous == (identity, cursor, current_stamp)
                and self.covered_revision(conn, thread, previous) == json.dumps(revision)):
            if progress is not None:
                progress.update(cursor_before=cursor_before, cursor_after=cursor, source_end=current_end,
                                reset_removed=removed, source_advanced=current_end > end or current_revision != revision,
                                verified_revision=revision)
            return True
        conn.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)', (thread, identity, cursor, current_stamp))
        if covered:
            proof = {"revision": revision, "coverage": (identity, cursor, current_stamp)}
            generation = transcript_coverage_generation(source_path, identity, current_stamp)
            if generation is not None:
                token, origin_stamp = generation
                if (not cursor_before or rebound or previous_generation == token
                        or (previous[0] == identity and previous[2] in {origin_stamp, current_stamp})):
                    # 记录本次完整覆盖观察到的追加代次，后续合法追加保持该代次。
                    proof['rotation_generation'] = token
            conn.execute('INSERT OR REPLACE INTO coverage_revision VALUES(?,?)', (thread, json.dumps(proof)))
        else:
            conn.execute('DELETE FROM coverage_revision WHERE thread=?', (thread,))
        if progress is not None:
            progress.update(cursor_before=cursor_before, cursor_after=cursor, source_end=current_end,
                            reset_removed=removed, source_advanced=current_end > end or current_revision != revision)
            if covered:
                progress["verified_revision"] = revision
            else:
                progress.pop("verified_revision", None)
        return covered

    def matches(self, conn, thread, *, role, request_id, channel_message_id,
                assistant_part_id, execution_attempt_id='', turn_end_reason=''):
        base = (thread, request_id, role)
        if role != 'assistant':
            if conn.execute('SELECT 1 FROM facts WHERE thread=? AND request=? AND role=? LIMIT 1', base).fetchone():
                return True
            return bool(channel_message_id and conn.execute(
                'SELECT 1 FROM facts WHERE thread=? AND role=? AND channel_message=? LIMIT 1',
                (thread, role, channel_message_id)).fetchone())
        # 每个分支使用精确复合索引，不随当前请求的历史尝试数线性扫描。
        completed_sql = "SELECT 1 FROM facts WHERE thread=? AND request=? AND role=? AND part='final' AND reason='completed'"
        completed_params = list(base)
        if assistant_part_id != 'final':
            completed_sql += ' AND attempt != ?'
            completed_params.append(execution_attempt_id)
        if conn.execute(completed_sql + ' LIMIT 1', completed_params).fetchone():
            return True
        query = 'SELECT 1 FROM facts WHERE thread=? AND request=? AND role=? AND part=?'
        params = [*base, assistant_part_id]
        if execution_attempt_id:
            query += " AND attempt IN ('',?)"
            params.append(execution_attempt_id)
        if assistant_part_id == 'final' and normalize_turn_end_reason(turn_end_reason) == 'completed':
            query += " AND reason IN ('','completed')"
        return conn.execute(query + ' LIMIT 1', params).fetchone() is not None

    def import_repair(self, conn, source, payload, queued):
        metadata = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else {}
        when = metadata.get('gateway_repair_queued_at_ns')
        conn.execute('INSERT OR IGNORE INTO repairs(source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?)', (
            source, str(payload.get('thread_id') or ''), str(metadata.get('gateway_request_id') or ''),
            int(str(metadata.get('assistant_part_id') or 'final') == 'final'),
            when if type(when) is int else queued, json.dumps(payload, ensure_ascii=False)))


# 旧平铺目录没有可持久化的分页索引；有限、可关闭的目录游标只负责迁移发现。
# 进程重启可重扫，已提交的队列按source去重；未遍历完整前不消费候选。
_DISCOVERY = OrderedDict()
_DISCOVERY_LOCK = threading.Lock()


def legacy_repair_page(directory, limit=1000, *, progress=None):
    key = str(directory)
    stamp = directory.stat()
    identity = (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns)
    now = time.monotonic()
    with _DISCOVERY_LOCK:
        for stale_key, item in list(_DISCOVERY.items()):
            if now - item[3] > 300 or (stale_key == key and item[0] != identity):
                item[1].close()
                del _DISCOVERY[stale_key]
        item = _DISCOVERY.pop(key, None)
        if item is None:
            while len(_DISCOVERY) >= 64:
                _, old = _DISCOVERY.popitem(last=False)
                old[1].close()
            stack = ExitStack()
            try:
                iterator = stack.enter_context(os.scandir(directory))
            except BaseException:
                stack.close()
                raise
            item = (identity, stack, iterator, now)
        rows = []
        try:
            for _ in range(limit):
                rows.append(next(item[2]))
        except StopIteration:
            item[1].close()
            rows.sort(key=lambda entry: entry.name)
            if progress is not None:
                progress.update(legacy_entries_advanced=len(rows), legacy_source_stamp=identity)
            return rows, True
        except BaseException:
            item[1].close()
            raise
        rows.sort(key=lambda entry: entry.name)
        _DISCOVERY[key] = (item[0], item[1], item[2], now)
        if progress is not None:
            progress.update(legacy_entries_advanced=len(rows), legacy_source_stamp=identity)
        return rows, False


def acknowledge_legacy_repair_page(directory, *, succeeded):
    """原账锁内确认本轮删除；失败必须从头重验，不能丢掉失败页。"""
    key = str(directory)
    with _DISCOVERY_LOCK:
        item = _DISCOVERY.pop(key, None)
        if item is None:
            return
        if not succeeded or not directory.exists():
            item[1].close()
            return
        stamp = directory.stat()
        identity = (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns)
        _DISCOVERY[key] = (identity, item[1], item[2], item[3])


def _close_discovery():
    with _DISCOVERY_LOCK:
        while _DISCOVERY:
            _, item = _DISCOVERY.popitem()
            item[1].close()


atexit.register(_close_discovery)
