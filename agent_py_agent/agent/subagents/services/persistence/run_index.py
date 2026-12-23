"""子代理容量及请求谱系的增量查找投影；规范状态仍由原文件写者负责。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from sqlite3 import OperationalError
from types import SimpleNamespace
from weakref import WeakValueDictionary

from ....common import nofollow_fs
from ....common.json_io import locked_json_path
from ....common.nofollow_fs import (
    NoFollowPathError,
    open_directory_beneath,
    open_private_lock_beneath,
    open_readonly_file_beneath,
)
from ....common.opaque_id import validate_opaque_id
from ....common.value_parsing import text_value
from ....concurrency.retry import retry_remaining_seconds
from ....conversation.authority import CONVERSATION_REQUEST_ID_ATTR
from ....io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, TrackedSQLiteConnection, sqlite_error_details
from ....io.sqlite_pool import (
    PooledSqlite,
    nonblocking_sqlite_checkout,
    retire_idle_connections,
    sqlite_checkout_may_wait,
)
from ....io.sqlite_scope import ensure_private_sqlite_birth, rebuild_damaged_projection
from ....runtime_errors import RecoverableRuntimeError
from ...coordination import active_creation_root, creation_guard_held, note_creation_commit
from ...direct_parent_lifecycle import parent_wait_blocks_dispatch
from ...model_capabilities import capability_request_requires_parent_resolution
from ...models import (
    SUBAGENT_ENDED_STATUSES,
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    SUBAGENT_REUSABLE_STATUSES,
    TaskStatus,
    task_status_in,
)
from ...recovery_eligibility import is_retired_audit_run
from ..agent_run_state import canonical_state_path_from_payload
from ..contract_identity import (
    idempotency_contract_identity_from_context_packs,
    repair_contract_identity_from_context_packs,
)
from ....user_space import kept_files
from ....user_space.kept_file_families import extract_user_owner_root

logger = logging.getLogger(__name__)

_RUN_INDEX_SCHEMA_GENERATION = 4
# SQLite 状态读取每执行这批虚拟机指令就核对一次预算。
_STATUS_SQL_PROGRESS_OP_COUNT = 256
# 状态读取至多接受这么多次预算回调，范围过大时返回覆盖未知。
_STATUS_SQL_MAX_CALLBACK_COUNT = 512


# 与 backfill 的确定性结项契约对齐。占用为零的确认缺失不进入容量维护库存页。
CAPACITY_INVENTORY_CONTRIBUTORS = (
    "done=1 AND error_type!='' AND error_type NOT IN "
    "('FileNotFoundError','NotADirectoryError','NoFollowPathError')"
)


def has_capacity_inventory_index(db):
    if getattr(db, "uses_runtime_db", False):
        return True
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='inventory_capacity_contributors'",
    ).fetchone() is not None


def _install_capacity_inventory_index(db):
    if getattr(db, "uses_runtime_db", False):
        return
    db.execute(
        "CREATE INDEX IF NOT EXISTS inventory_capacity_contributors ON inventory(seq) "
        f"WHERE {CAPACITY_INVENTORY_CONTRIBUTORS}",
    )


_RUN_ENABLED_FAMILIES: set[tuple[str, str]] = set()


def _clear_run_enabled_cache(root: Path | None = None) -> None:
    if root is None:
        _RUN_ENABLED_FAMILIES.clear()
        return
    root_str = str(root)
    for item in tuple(_RUN_ENABLED_FAMILIES):
        if item[0] == root_str:
            _RUN_ENABLED_FAMILIES.discard(item)


kept_files.register_close_hook(_clear_run_enabled_cache)


def _is_run_family_marked(owner_root: Path, family_name: str) -> bool:
    key = (str(owner_root), family_name)
    if key in _RUN_ENABLED_FAMILIES:
        return True
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return False
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1").fetchone() is None:
            return False
        row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (family_name,)).fetchone()
    if row is not None and int(row[0]) == 1:
        _RUN_ENABLED_FAMILIES.add(key)
        return True
    return False


def _has_legacy_subagent_dirs(workspace: Path) -> bool:
    try:
        with os.scandir(workspace) as entries:
            sampled = [
                entry for entry in islice(entries, 16)
                if entry.name != ".DS_Store" and not entry.name.startswith(".pending-")
            ]
    except FileNotFoundError:
        return False
    return len(sampled) >= 8 or any(entry.is_dir(follow_symlinks=False) or entry.is_symlink() for entry in sampled)


def _unlink_legacy_run_index_files(workspace: Path, path: Path) -> None:
    for candidate in (
        path,
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
        Path(f"{path}-journal"),
        workspace / ".run-index-access.guard",
        workspace / ".run-index-access.guard.lock",
        workspace / ".run-index-maintenance.guard",
        workspace / ".run-index-maintenance.guard.lock",
    ):
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass


class _RunRuntimeConnection:
    """封装 owner runtime.db 连接，为 run_* 表提供 root_key 与事务上下文。"""

    uses_runtime_db = True

    def __init__(self, conn: sqlite3.Connection, root_key: str, *, read_snapshot: bool = False) -> None:
        self._conn = conn
        self.root_key = root_key
        self._read_snapshot = read_snapshot
        self._started_read_tx = False
        self.run_creation_basis_changed = False
        self.owner_capacity_changes: dict[str, tuple[int] | None] = {}
        self.owner_capacity_versions: dict[str, int] = {}

    @property
    def total_changes(self) -> int:
        return self._conn.total_changes

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def execute(self, sql: str, parameters=()):
        if sql.strip().upper() == "BEGIN":
            if self._conn.in_transaction:
                return self._conn.execute("SELECT 1")
            self._started_read_tx = True
            return self._conn.execute("BEGIN")
        return self._conn.execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters):
        return self._conn.executemany(sql, seq_of_parameters)

    def set_progress_handler(self, handler, n: int) -> None:
        self._conn.set_progress_handler(handler, n)

    def finish_read_snapshot(self) -> None:
        if self._started_read_tx and self._conn.in_transaction:
            self._conn.execute("ROLLBACK")
            self._started_read_tx = False


def _ensure_runtime_meta_in_tx(conn: sqlite3.Connection, root_key: str, workspace: Path) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'current_membership_revision',?)",
        (root_key, secrets.randbits(62) + 1),
    )
    conn.execute(
        "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'skill_reference_revision',?)",
        (root_key, secrets.randbits(62) + 1),
    )
    gen_row = conn.execute(
        "SELECT value FROM run_meta WHERE root_key=? AND key='index_generation_id'", (root_key,),
    ).fetchone()
    if gen_row is None or not (isinstance(gen_row[0], str) and gen_row[0].startswith("uuid:") and len(gen_row[0]) > 5):
        conn.execute(
            "INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'index_generation_id',?)",
            (root_key, f"uuid:{uuid.uuid4().hex}"),
        )
    conn.execute(
        "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'capacity_version_seq',1)",
        (root_key,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'capacity_outbox_ready',1)",
        (root_key,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'stop_dirty_seq',1)",
        (root_key,),
    )
    schema_row = conn.execute(
        "SELECT value FROM run_meta WHERE root_key=? AND key='schema'", (root_key,),
    ).fetchone()
    if schema_row is None or schema_row[0] != _RUN_INDEX_SCHEMA_GENERATION:
        has_runs = conn.execute("SELECT 1 FROM run_runs WHERE root_key=? LIMIT 1", (root_key,)).fetchone() is not None
        legacy = has_runs or _has_legacy_subagent_dirs(workspace)
        conn.executemany(
            "INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,?,?)",
            [
                (root_key, "complete", int(not legacy)),
                (root_key, "offset", 0),
                (root_key, "inventory_ready", int(not legacy)),
                (root_key, "schema", _RUN_INDEX_SCHEMA_GENERATION),
                (root_key, "stop_index_ready", int(not legacy)),
            ],
        )
        conn.execute("DELETE FROM run_meta WHERE root_key=? AND key='stop_projection_revision'", (root_key,))
    had_rev = conn.execute(
        "SELECT value FROM run_meta WHERE root_key=? AND key='stop_projection_revision'", (root_key,),
    ).fetchone()
    has_runs = conn.execute("SELECT 1 FROM run_runs WHERE root_key=? LIMIT 1", (root_key,)).fetchone() is not None
    complete_row = conn.execute(
        "SELECT value FROM run_meta WHERE root_key=? AND key='complete'", (root_key,),
    ).fetchone()
    complete = complete_row is not None and complete_row[0] == 1
    if had_rev is None:
        if has_runs:
            conn.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',0)", (root_key,))
            conn.execute("INSERT OR IGNORE INTO run_stop_index_backfill(root_key,after_run_id,had_errors) VALUES (?,'',0)", (root_key,))
            conn.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_projection_revision',0)", (root_key,))
        else:
            conn.execute(
                "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',?)",
                (root_key, int(complete)),
            )
            seq = conn.execute("SELECT value FROM run_meta WHERE root_key=? AND key='stop_dirty_seq'", (root_key,)).fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_projection_revision',?)",
                (root_key, seq),
            )


def _import_legacy_run_index_in_tx(conn: sqlite3.Connection, root_key: str, legacy_db: Path) -> None:
    src = sqlite3.connect(str(legacy_db), timeout=5.0)
    try:
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        legacy_meta = dict(src.execute("SELECT key,value FROM meta")) if "meta" in tables else {}
        conn.execute(
            "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'stop_dirty_seq',?)",
            (root_key, legacy_meta.get("stop_dirty_seq", 1)),
        )
        if legacy_meta:
            conn.executemany(
                "INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,?,?)",
                [(root_key, k, v) for k, v in legacy_meta.items()],
            )
        if "runs" in tables:
            rows = src.execute("SELECT run_id,active,audit_epoch,updated,pending FROM runs").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_runs(root_key,run_id,active,audit_epoch,updated,pending) VALUES (?,?,?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "membership" in tables:
            rows = src.execute("SELECT scope_id,kind,run_id FROM membership").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_membership(root_key,scope_id,kind,run_id) VALUES (?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "run_lookup" in tables:
            rows = src.execute("SELECT run_id,parent_id,cover_open FROM run_lookup").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_lookup(root_key,run_id,parent_id,cover_open) VALUES (?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "system_names" in tables:
            rows = src.execute("SELECT run_id,parent_id,depth,ordinal FROM system_names").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_system_names(root_key,run_id,parent_id,depth,ordinal) VALUES (?,?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "reusable" in tables:
            rows = src.execute(
                "SELECT kind,identity,parent_id,root_id,role,write_roots,display_identity,run_id,updated FROM reusable",
            ).fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_reusable(root_key,kind,identity,parent_id,root_id,role,write_roots,"
                "display_identity,run_id,updated) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "inventory" in tables:
            rows = src.execute("SELECT run_id,done,error_type FROM inventory ORDER BY seq").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_inventory(root_key,run_id,done,error_type) VALUES (?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "pending_commits" in tables:
            rows = src.execute("SELECT run_id,recovery,was_published FROM pending_commits").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_pending_commits(root_key,run_id,recovery,was_published) VALUES (?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "skill_reference_fingerprints" in tables:
            rows = src.execute("SELECT run_id,digest FROM skill_reference_fingerprints").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_skill_reference_fingerprints(root_key,run_id,digest) VALUES (?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "capacity_outbox" in tables:
            rows = src.execute("SELECT run_id,version,active FROM capacity_outbox").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_capacity_outbox(root_key,run_id,version,active) VALUES (?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "stop_obligations" in tables:
            rows = src.execute("SELECT scope_id,kind,run_id,stop_open,stop_exit_at FROM stop_obligations").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_stop_obligations(root_key,scope_id,kind,run_id,stop_open,stop_exit_at) "
                "VALUES (?,?,?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        if "stop_index_backfill" in tables:
            row = src.execute("SELECT after_run_id,had_errors FROM stop_index_backfill WHERE id=1").fetchone()
            if row is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO run_stop_index_backfill(root_key,after_run_id,had_errors) VALUES (?,?,?)",
                    (root_key, row[0], row[1]),
                )
        if "owner_capacity_binding" in tables:
            row = src.execute("SELECT directory FROM owner_capacity_binding LIMIT 1").fetchone()
            if row is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO run_owner_capacity_binding(root_key,directory) VALUES (?,?)",
                    (root_key, row[0]),
                )
        if "creation_root_retirement" in tables:
            rows = src.execute("SELECT task_id,thread_id,run_epoch,store_root,due FROM creation_root_retirement").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_creation_root_retirement(root_key,task_id,thread_id,run_epoch,store_root,due) "
                "VALUES (?,?,?,?,?,?)",
                [(root_key, *r) for r in rows],
            )
        # 迁移插入 run_runs / run_membership 会触发脏跟踪触发器，恢复旧库精确的 stop_dirty_runs 与 meta 水位。
        conn.execute("DELETE FROM run_stop_dirty_runs WHERE root_key=?", (root_key,))
        if "stop_dirty_runs" in tables:
            rows = src.execute("SELECT run_id,dirty_rev FROM stop_dirty_runs").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO run_stop_dirty_runs(root_key,run_id,dirty_rev) VALUES (?,?,?)",
                [(root_key, *r) for r in rows],
            )
        for key in ("stop_dirty_seq", "stop_projection_revision", "stop_index_ready"):
            if key in legacy_meta:
                conn.execute(
                    "INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,?,?)",
                    (root_key, key, legacy_meta[key]),
                )
    finally:
        src.close()


def _ensure_run_migrated(owner_root: Path, root_key: str, family_name: str, workspace: Path, legacy_path: Path) -> None:
    if _is_run_family_marked(owner_root, family_name):
        return
    migrated_now = False
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (family_name,)).fetchone()
        if row is None or int(row[0]) != 1:
            if legacy_path.is_file():
                _import_legacy_run_index_in_tx(conn, root_key, legacy_path)
            _ensure_runtime_meta_in_tx(conn, root_key, workspace)
            conn.execute(
                "INSERT INTO kept_families(family, enabled, changes) VALUES (?, 1, 0) "
                "ON CONFLICT(family) DO UPDATE SET enabled=1",
                (family_name,),
            )
            migrated_now = True
    _RUN_ENABLED_FAMILIES.add((str(owner_root), family_name))
    if migrated_now:
        from ....io.sqlite_pool import invalidate

        invalidate(legacy_path)
        _unlink_legacy_run_index_files(workspace, legacy_path)


class SubagentRunIndexUnavailable(RecoverableRuntimeError):
    """索引或候选 canonical 尚不可用，不能当作空的当前集合。"""

    error_code = "SUBAGENT_RUN_INDEX_UNAVAILABLE"

    def __init__(self, message, *, pending_canonical_commit=False, stop_backfill_pending=False,
                 schema_upgrade_required=False):
        super().__init__(message)
        self.pending_canonical_commit = pending_canonical_commit
        self.stop_backfill_pending = stop_backfill_pending
        self.schema_upgrade_required = schema_upgrade_required


class SubagentStatusCoverageUnavailable(RecoverableRuntimeError):
    """读取预算或未结提交使状态计数无法证明完整。"""

    def __init__(self, reason: str):
        super().__init__(f"后台子代理状态覆盖不全: {reason}")
        self.error_code = f"IM_STATUS_SUBAGENTS_{reason}"


@dataclass(frozen=True, slots=True)
class CandidatePage:
    run_ids: tuple[str, ...]
    after: str
    pending_ids: tuple[str, ...]
    complete: bool
    generation: int


@dataclass(frozen=True, slots=True)
class StopCandidateSelection:
    """按原作用域归属的未结或时间窗相交停止候选与覆盖事实；唯一执行身份只计数一次。"""

    by_root: dict[str, tuple[str, ...]]
    unique_run_ids: tuple[str, ...]
    complete: bool
    pending_canonical_commit: bool = False
    pending_stop_backfill: bool = False
    limit_exceeded: bool = False
    overflow_roots: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class _RunProjection:
    run: tuple
    membership: tuple[tuple[str, str, str], ...]
    current_membership: frozenset[tuple[str, str, str]]
    skill_digest: str | None
    lookup: tuple[str, str, int]
    system_name: tuple[str, str, int, str] | None
    reusable: tuple[tuple, ...]
    stop_obligations: tuple[tuple[str, str, str, int, float], ...] = ()


class _RunIndexConnection(TrackedSQLiteConnection):
    """池中的连接保留 SQLite 自身的检查点策略，归还只结束本次借用的游标。"""


class _RunIndexWriteGate:
    """Per-path condition variable to wake deadline-bounded writers without 20ms sleep polling."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.active_writers = 0


_WRITE_GATES: WeakValueDictionary[str, _RunIndexWriteGate] = WeakValueDictionary()
_WRITE_GATES_LOCK = threading.Lock()
_PRE_STAGED_CAPACITY = threading.local()


def _reset_write_gates_after_fork() -> None:
    global _WRITE_GATES, _WRITE_GATES_LOCK
    _WRITE_GATES, _WRITE_GATES_LOCK = WeakValueDictionary(), threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_write_gates_after_fork)


def _write_gate_for(path: Path) -> _RunIndexWriteGate:
    key = str(path.absolute())
    with _WRITE_GATES_LOCK:
        gate = _WRITE_GATES.get(key)
        if gate is None:
            gate = _RunIndexWriteGate()
            _WRITE_GATES[key] = gate
        return gate


class _RunIndexPool(PooledSqlite):
    def __init__(self, index):
        self.read_only = index.read_only
        self._schema_current = index.schema_current
        self._runtime_schema_current = getattr(index, "_runtime_schema_current", None)
        self._check_meta = type(index) is SubagentRunIndex
        self._check_stop_index = self._check_meta and not index.read_only
        self.workspace = index.workspace
        super().__init__(index.path, verify_open=index._open_verified, ensure_schema=index._ensure_schema)
        self._write_gate = _write_gate_for(self.path)
        # 冷读实例之间共用同线程连接，且冷读从不借用可写连接。
        self._cache_kind = type(self), self.read_only

    @contextmanager
    def _writer_guard(self, state):
        gate = self._write_gate
        with super()._writer_guard(state):
            with gate.condition:
                gate.active_writers += 1
            try:
                yield
            finally:
                with gate.condition:
                    gate.active_writers -= 1
                    gate.condition.notify_all()

    @contextmanager
    def _open_guard(self, state):
        guard = (nullcontext() if self.read_only else
                 locked_json_path(self.workspace / ".run-index-access.guard", blocking=sqlite_checkout_may_wait()))
        with (nullcontext() if self.read_only else self._writer_guard(state)), guard:
            yield

    def _fingerprint(self, root, db):
        if _reparse_point(root) or not _private_sqlite_file(db):
            return None
        identity = super()._fingerprint(root, db)
        files = _sqlite_file_infos(self.path, main=db)
        self._check_file_binding(files)
        if self.read_only:
            journal = Path(f"{self.path}-journal")
            wal, shm = Path(f"{self.path}-wal"), Path(f"{self.path}-shm")
            if journal in files or (wal in files) != (shm in files):
                return None
            # 活 WAL 的 SQL 事务固定已提交快照，追加帧不是换库。immutable 冷读则核完整文件版本。
            if wal in files:
                return (*identity, tuple((path, info.st_dev, info.st_ino) for path, info in files.items()))
            return (*identity, tuple((path, _read_signature(path, info)) for path, info in files.items()))
        return identity

    def _check_file_binding(self, files, *, checked_main=None):
        main = files[self.path]
        current = (main.st_dev, main.st_ino)
        if checked_main is not None and current != checked_main:
            raise SubagentRunIndexUnavailable("subagent run index main file changed before binding")
        sidecars = {path: (info.st_dev, info.st_ino) for path, info in files.items() if path != self.path}
        _, state = self._state()
        with state.lock:
            previous = state.file_binding
            if previous is not None:
                last_main, last_sidecars = previous
                if last_main == current:
                    last_sidecars.update(sidecars)
                    return
                if any(last_sidecars.get(path) == stamp for path, stamp in sidecars.items()):
                    raise SubagentRunIndexUnavailable(
                        "subagent run index main inode changed with retained sidecars; "
                        "effect_outcome=not_started; next_action=restore a coherent SQLite generation"
                    )
            if checked_main is not None:
                state.file_binding = current, sidecars

    def _bind_born_main(self, main):
        # 只由原写者门内的新库出生路径调用。旧侧车 inode 可被新一代重新分配。
        _, state = self._state()
        with state.lock:
            state.file_binding = (main.st_dev, main.st_ino), {}

    def _cached_schema_current(self, db):
        # 池已比对目录、主库、侧车和池代次。只在独占物理连接上记一次完整核验的结果。
        # 只读连接不做 DDL；写连接还要识别不会增加 total_changes 的本地 DDL。
        if not self._check_meta or db.in_transaction:
            return self._verify_schema(db)
        stamp = (db._index_identity, self.read_only, db.total_changes,
                 db.execute("PRAGMA data_version").fetchone()[0],
                 None if self.read_only else db.execute("PRAGMA schema_version").fetchone()[0])
        if getattr(db, "_verified_index_schema", None) == stamp:
            return True
        if not self._verify_schema(db):
            return False
        db._verified_index_schema = stamp
        return True

    def _verify_schema(self, db):
        if not self._schema_current(db):
            return False
        if self._runtime_schema_current is not None and not self._runtime_schema_current(db):
            return False
        if not self._check_meta:
            return True
        if self._check_stop_index:
            row = db.execute(
                "SELECT count(*) FROM meta WHERE key IN "
                "('current_membership_revision','skill_reference_revision','stop_index_ready','stop_projection_revision','capacity_outbox_ready','index_generation_id')"
            ).fetchone()
            return row is not None and row[0] == 6
        row = db.execute(
            "SELECT count(*) FROM meta WHERE key IN ('current_membership_revision','skill_reference_revision')"
        ).fetchone()
        return row is not None and row[0] == 2

    def _initialize(self, db):
        # 只有实际安装或迁移会推进整个路径的池代次。
        return self._ensure_schema(db)

    def _validate_before_return(self, db, identity):
        if self._identity() != identity:
            raise SubagentRunIndexUnavailable("subagent run index changed during read or write")
        _, state = self._state()
        with state.lock:
            bound = state.file_binding
            if bound is not None and bound[0] == identity[1]:
                return
        # 仅在实际健康连接确认这一代时换绑定。热路复用 _identity 已取过的文件信息。
        self._check_file_binding(_sqlite_file_infos(self.path), checked_main=identity[1])


# LLM: 新索引只登记规范写者提交的标量；pending 先于文件发表耐久提交，未知覆盖不得当作零占用。
# 函数用途: 为容量、派工身份和请求定位保存按行索引，不在热查询中枚举历史文件。
class SubagentRunIndex:
    # LLM: 初始化仅采样八项；旧投影版本必须重核 canonical，库存完成前所有热查询 fail closed。
    # 函数用途: 初始化私有查找库及迁移状态，后续只在借用期间操作池化连接。
    filename = ".run-index.sqlite3"

    @staticmethod
    def schema_current(db):
        return _schema_current(db)

    def __init__(self, workspace: Path, *, read_only: bool = False, capacity_directory=None):
        self.workspace = Path(workspace)
        self.path = self.workspace / self.filename
        self.capacity_directory = capacity_directory
        self.read_only = read_only
        self._owner_root: Path | None = None
        self.root_key: str = ""
        self._family_name: str = ""
        self._lazy_empty_cached: bool | None = False
        if type(self) is SubagentRunIndex:
            extracted = extract_user_owner_root(Path(os.path.abspath(self.workspace)).parts)
            if extracted is not None:
                owner_root, remainder = extracted
                self._owner_root = owner_root
                self.root_key = "/".join(remainder) if remainder else "."
                self._family_name = f"subagent_run_index:{self.root_key}"
                self.uses_runtime_db = True
                self._lazy_empty_cached = None
                self._write_gate = _write_gate_for(kept_files.db_path_for_root(owner_root, "user"))
                self._pool = None
                self._reader = self if read_only else type(self)(
                    self.workspace, read_only=True, capacity_directory=capacity_directory,
                )
                if not read_only and not self.is_lazy_empty():
                    _ensure_run_migrated(owner_root, self.root_key, self._family_name, self.workspace, self.path)
                return
            self.uses_runtime_db = False
        elif getattr(self, "uses_runtime_db", False):
            self._pool = None
            self._reader = self
            return
        self._pool = _RunIndexPool(self)
        self._reader = self if read_only else type(self)(self.workspace, read_only=True)
        if not read_only:
            opening = self._main_inode()
            try:
                with self.connect():
                    pass
            except sqlite3.DatabaseError as error:
                if sqlite_error_details(error).get("category") != "structural":
                    raise
                # 构造 Agent 时就打开本索引，它写坏了不能让网关或这位用户起不来；各 run 的 task.json 才是原件，新库按原库存流程回填。
                # 两个线程可能同时在构造：沿原打开门一个接一个，后来的看到库在自己打开之后换过就不再动它。
                with locked_json_path(self.workspace / ".run-index-access.guard"):
                    if self._main_inode() == opening:
                        retire_idle_connections(now=float("inf"), path=self.path)
                        rebuild_damaged_projection(self.path, error, lambda: {"source": "subagent_canonical_runs"})
                logger.warning("SUBAGENT_RUN_INDEX_REBUILT path=%s reason=%s", self.path, error)
                with self.connect():
                    pass

    def is_lazy_empty(self) -> bool:
        if not getattr(self, "uses_runtime_db", False) or self._owner_root is None:
            return False
        if self._lazy_empty_cached is not None:
            return self._lazy_empty_cached
        if _is_run_family_marked(self._owner_root, self._family_name):
            self._lazy_empty_cached = False
            return False
        if os.path.exists(self.path):
            self._lazy_empty_cached = False
            return False
        if _has_legacy_subagent_dirs(self.workspace):
            self._lazy_empty_cached = False
            return False
        self._lazy_empty_cached = True
        return True

    def _clear_lazy_empty(self) -> None:
        self._lazy_empty_cached = False
        reader = getattr(self, "_reader", self)
        if reader is not self:
            reader._lazy_empty_cached = False

    def ensure_initialized(self) -> None:
        if not getattr(self, "uses_runtime_db", False) or self._owner_root is None or self.read_only:
            return
        self._clear_lazy_empty()
        _ensure_run_migrated(self._owner_root, self.root_key, self._family_name, self.workspace, self.path)

    def is_empty_committed(self) -> str:
        if self.is_lazy_empty():
            return "empty:1"
        with self.committed() as db:
            db.execute("BEGIN")
            if getattr(db, "uses_runtime_db", False):
                rk = db.root_key
                comp = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='complete'", (rk,)).fetchone()
                if comp is None or comp[0] != 1:
                    return "incomplete"
                if not self._is_stop_index_ready(db):
                    return "incomplete"
                if (
                    db.execute("SELECT 1 FROM run_runs WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
                    or db.execute("SELECT 1 FROM run_inventory WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
                    or db.execute("SELECT 1 FROM run_pending_commits WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
                ):
                    return "non_empty"
                return f"empty:{self._membership_revision(db)}"
            comp = db.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
            if comp is None or comp[0] != 1:
                return "incomplete"
            if not self._is_stop_index_ready(db):
                return "incomplete"
            if (
                db.execute("SELECT 1 FROM runs LIMIT 1").fetchone() is not None
                or db.execute("SELECT 1 FROM inventory LIMIT 1").fetchone() is not None
                or db.execute("SELECT 1 FROM pending_commits LIMIT 1").fetchone() is not None
            ):
                return "non_empty"
            return f"empty:{self._membership_revision(db)}"

    def _main_inode(self):
        try:
            return self.path.lstat().st_ino
        except FileNotFoundError:  # absent: 新工作区还没有索引，打开时才建。
            return None

    # LLM: 只复用原DDL和八项旧源采样，原始运行目录保留且partial不得冒充完整覆盖。
    # 函数用途: 在当前连接重装查找表与原覆盖元数据，不同步扫描历史。
    def _install(self, db):
        db.executescript("""
                    CREATE TABLE IF NOT EXISTS runs (
                        run_id TEXT PRIMARY KEY, active INTEGER NOT NULL,
                        audit_epoch INTEGER, updated REAL NOT NULL, pending INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS runs_active ON runs(active, run_id);
                    CREATE INDEX IF NOT EXISTS runs_pending ON runs(pending, run_id);
                    CREATE TABLE IF NOT EXISTS membership (
                        scope_id TEXT NOT NULL, kind TEXT NOT NULL, run_id TEXT NOT NULL,
                        PRIMARY KEY(scope_id, kind, run_id)
                    );
                    CREATE INDEX IF NOT EXISTS membership_run ON membership(run_id);
                    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS run_lookup (
                        run_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, cover_open INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS lookup_parent_cover ON run_lookup(parent_id,cover_open,run_id);
                    CREATE TABLE IF NOT EXISTS system_names (
                        run_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, depth INTEGER NOT NULL,
                        ordinal TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS system_parent_max
                        ON system_names(parent_id,depth,length(ordinal) DESC,ordinal DESC);
                    CREATE TABLE IF NOT EXISTS reusable (
                        kind TEXT NOT NULL, identity TEXT NOT NULL, parent_id TEXT NOT NULL,
                        root_id TEXT NOT NULL, role TEXT NOT NULL, write_roots TEXT NOT NULL,
                        display_identity TEXT NOT NULL, run_id TEXT NOT NULL, updated REAL NOT NULL,
                        PRIMARY KEY(kind,run_id)
                    );
                    CREATE INDEX IF NOT EXISTS reuse_exact
                        ON reusable(kind,identity,parent_id,write_roots,root_id,role,display_identity,updated,run_id);
                    CREATE INDEX IF NOT EXISTS reuse_order
                        ON reusable(kind,identity,parent_id,write_roots,updated ASC,run_id DESC);
                    CREATE TABLE IF NOT EXISTS inventory (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL UNIQUE,
                        done INTEGER NOT NULL DEFAULT 0, error_type TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS inventory_remaining ON inventory(done,seq);
                    CREATE INDEX IF NOT EXISTS inventory_skipped ON inventory(seq) WHERE done=1 AND error_type!='';
                    CREATE TABLE IF NOT EXISTS pending_commits (
                        run_id TEXT PRIMARY KEY, recovery TEXT NOT NULL, was_published INTEGER NOT NULL
                    );
        """)
        # 新库为空。旧库的回填索引由独立维护写事务建立。
        if db.execute("SELECT 1 FROM inventory LIMIT 1").fetchone() is None:
            _install_capacity_inventory_index(db)
        self._ensure_membership_revision(db)
        self._ensure_skill_reference_projection(db)
        self._ensure_index_generation_id(db)
        self._ensure_capacity_outbox(db)
        if not _schema_current(db):
            with os.scandir(self.workspace) as entries:
                sampled = list(islice(entries, 8))
            legacy = (bool(db.execute("SELECT 1 FROM runs LIMIT 1").fetchone())
                      or len(sampled) == 8 or any(entry.is_dir(follow_symlinks=False) or entry.is_symlink() for entry in sampled))
            db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                           [("complete", int(not legacy)), ("offset", 0),
                            ("inventory_ready", int(not legacy)), ("schema", _RUN_INDEX_SCHEMA_GENERATION),
                            ("stop_index_ready", int(not legacy))])
            db.execute("DELETE FROM meta WHERE key='stop_projection_revision'")
        self._ensure_stop_obligation_projection(db)

    _STOP_PROJECTION_DDL = (
        """CREATE TABLE IF NOT EXISTS stop_obligations (
            scope_id TEXT NOT NULL, kind TEXT NOT NULL, run_id TEXT NOT NULL,
            stop_open INTEGER NOT NULL, stop_exit_at REAL NOT NULL,
            PRIMARY KEY(scope_id, kind, run_id)
        )""",
        "CREATE INDEX IF NOT EXISTS stop_obligations_run ON stop_obligations(run_id)",
        """CREATE INDEX IF NOT EXISTS stop_obligations_open
            ON stop_obligations(scope_id, kind, run_id) WHERE stop_open=1""",
        """CREATE INDEX IF NOT EXISTS stop_obligations_exit
            ON stop_obligations(scope_id, kind, stop_exit_at DESC, run_id)
            WHERE stop_open=0 AND stop_exit_at>0""",
        "CREATE INDEX IF NOT EXISTS membership_run_scope ON membership(run_id, kind, scope_id)",
        """CREATE TABLE IF NOT EXISTS stop_index_backfill (
            id INTEGER PRIMARY KEY CHECK(id=1),
            after_run_id TEXT NOT NULL,
            had_errors INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE IF NOT EXISTS stop_dirty_runs (
            run_id TEXT PRIMARY KEY,
            dirty_rev INTEGER NOT NULL
        )""",
        """CREATE TRIGGER IF NOT EXISTS stop_dirty_runs_insert
        AFTER INSERT ON runs
        WHEN NEW.pending = 0
        BEGIN
            UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (NEW.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        END""",
        """CREATE TRIGGER IF NOT EXISTS stop_dirty_runs_update
        AFTER UPDATE OF active, audit_epoch, pending ON runs
        WHEN NEW.pending = 0
        BEGIN
            UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (NEW.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        END""",
        """CREATE TRIGGER IF NOT EXISTS stop_dirty_runs_delete
        AFTER DELETE ON runs
        BEGIN
            UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (OLD.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        END""",
        """CREATE TRIGGER IF NOT EXISTS stop_dirty_membership_insert
        AFTER INSERT ON membership
        WHEN NEW.kind IN ('lineage', 'request', 'status')
        BEGIN
            UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (NEW.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        END""",
        """CREATE TRIGGER IF NOT EXISTS stop_dirty_membership_update
        AFTER UPDATE ON membership
        WHEN NEW.kind IN ('lineage', 'request', 'status') OR OLD.kind IN ('lineage', 'request', 'status')
        BEGIN
            UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (OLD.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (NEW.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        END""",
        """CREATE TRIGGER IF NOT EXISTS stop_dirty_membership_delete
        AFTER DELETE ON membership
        WHEN OLD.kind IN ('lineage', 'request', 'status')
        BEGIN
            UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
            INSERT INTO stop_dirty_runs(run_id, dirty_rev)
            VALUES (OLD.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
            ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        END""",
    )

    @staticmethod
    def _stop_dirty_seq(db) -> int:
        if getattr(db, "uses_runtime_db", False):
            row = db.execute(
                "SELECT value FROM run_meta WHERE root_key=? AND key='stop_dirty_seq'", (db.root_key,),
            ).fetchone()
        else:
            row = db.execute("SELECT value FROM meta WHERE key='stop_dirty_seq'").fetchone()
        if row is None or type(row[0]) is not int or row[0] <= 0:
            raise SubagentRunIndexUnavailable("stop dirty sequence is unavailable")
        return row[0]

    @staticmethod
    def _is_stop_index_ready(db) -> bool:
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            meta = dict(db.execute(
                "SELECT key, value FROM run_meta WHERE root_key=? AND key IN "
                "('stop_index_ready', 'stop_dirty_seq', 'stop_projection_revision')",
                (rk,),
            ))
            if meta.get("stop_index_ready") != 1:
                return False
            seq = meta.get("stop_dirty_seq")
            rev = meta.get("stop_projection_revision")
            if type(seq) is not int or type(rev) is not int or seq <= 0 or rev <= 0 or seq != rev:
                return False
            if db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None:
                return False
            if db.execute("SELECT 1 FROM run_stop_index_backfill WHERE root_key=?", (rk,)).fetchone() is not None:
                return False
            return True
        meta = dict(db.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('stop_index_ready', 'stop_dirty_seq', 'stop_projection_revision')",
        ))
        if meta.get("stop_index_ready") != 1:
            return False
        seq = meta.get("stop_dirty_seq")
        rev = meta.get("stop_projection_revision")
        if type(seq) is not int or type(rev) is not int or seq <= 0 or rev <= 0 or seq != rev:
            return False
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_dirty_runs'",
        ).fetchone() is None:
            return False
        if db.execute("SELECT 1 FROM stop_dirty_runs LIMIT 1").fetchone() is not None:
            return False
        if db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is not None:
            return False
        return True

    @classmethod
    def _acknowledge_stop_dirty_run(
        cls, db, run_id: str, *, max_rev: int | None = None, exact_rev: int | None = None,
    ) -> None:
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            if exact_rev is not None:
                db.execute("DELETE FROM run_stop_dirty_runs WHERE root_key=? AND run_id=? AND dirty_rev=?", (rk, run_id, exact_rev))
            elif max_rev is not None:
                db.execute("DELETE FROM run_stop_dirty_runs WHERE root_key=? AND run_id=? AND dirty_rev<=?", (rk, run_id, max_rev))
            ready_row = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='stop_index_ready'", (rk,)).fetchone()
            if (
                ready_row is not None and ready_row[0] == 1
                and db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? LIMIT 1", (rk,)).fetchone() is None
                and db.execute("SELECT 1 FROM run_stop_index_backfill WHERE root_key=?", (rk,)).fetchone() is None
            ):
                seq = cls._stop_dirty_seq(db)
                db.execute(
                    "INSERT INTO run_meta(root_key,key,value) VALUES (?,'stop_projection_revision',?) "
                    "ON CONFLICT(root_key,key) DO UPDATE SET value=excluded.value "
                    "WHERE run_meta.value IS NOT excluded.value", (rk, seq),
                )
            return
        if exact_rev is not None:
            db.execute("DELETE FROM stop_dirty_runs WHERE run_id=? AND dirty_rev=?", (run_id, exact_rev))
        elif max_rev is not None:
            db.execute("DELETE FROM stop_dirty_runs WHERE run_id=? AND dirty_rev<=?", (run_id, max_rev))
        ready_row = db.execute("SELECT value FROM meta WHERE key='stop_index_ready'").fetchone()
        if (
            ready_row is not None and ready_row[0] == 1
            and db.execute("SELECT 1 FROM stop_dirty_runs LIMIT 1").fetchone() is None
            and db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is None
        ):
            seq = cls._stop_dirty_seq(db)
            db.execute(
                "INSERT INTO meta VALUES ('stop_projection_revision',?) ON CONFLICT(key) DO UPDATE "
                "SET value=excluded.value WHERE meta.value IS NOT excluded.value", (seq,),
            )

    @classmethod
    def _ensure_stop_obligation_projection(cls, db) -> bool:
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            db.execute("INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'stop_dirty_seq',1)", (rk,))
            dirty_exists = db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
            ready_row = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='stop_index_ready'", (rk,)).fetchone()
            if dirty_exists and (ready_row is None or ready_row[0] != 0):
                db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',0)", (rk,))
                return True
            return False
        """安装停止未结责任表、部分索引及回退脏跟踪；旧库或未打标库若已有 runs 行则标记待有界回填，绝不伪装就绪。"""
        had_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_obligations'",
        ).fetchone() is not None
        had_dirty_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_dirty_runs'",
        ).fetchone() is not None
        had_rev = db.execute(
            "SELECT value FROM meta WHERE key='stop_projection_revision'",
        ).fetchone()
        existing_ready = db.execute(
            "SELECT value FROM meta WHERE key='stop_index_ready'",
        ).fetchone()
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('stop_dirty_seq', 1)")
        trig_row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='stop_dirty_runs_update'",
        ).fetchone()
        trigger_upgraded = (
            trig_row is not None
            and "UPDATE OF active, audit_epoch, pending" not in str(trig_row[0] or "")
        )
        if trigger_upgraded:
            db.execute("DROP TRIGGER IF EXISTS stop_dirty_runs_update")
        for ddl in cls._STOP_PROJECTION_DDL:
            db.execute(ddl)
        has_runs = db.execute("SELECT 1 FROM runs LIMIT 1").fetchone() is not None
        comp_row = db.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
        complete = comp_row is not None and comp_row[0] == 1
        dirty_exists = db.execute("SELECT 1 FROM stop_dirty_runs LIMIT 1").fetchone() is not None
        changed = (not had_table) or (not had_dirty_table) or (had_rev is None) or trigger_upgraded

        if had_rev is None:
            # 首次安装或从无修订号旧版/回退前 HEAD 升级：若库内已有 runs 行，必须经过一次完整核验回填。
            if has_runs:
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('stop_index_ready', 0)")
                db.execute("INSERT OR IGNORE INTO stop_index_backfill(id,after_run_id,had_errors) VALUES (1,'',0)")
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('stop_projection_revision', 0)")
            else:
                ready = int(complete)
                db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('stop_index_ready',?)", (ready,))
                seq = cls._stop_dirty_seq(db)
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('stop_projection_revision', ?)", (seq,))
            return True

        if existing_ready is None:
            if has_runs:
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('stop_index_ready', 0)")
                db.execute("INSERT OR IGNORE INTO stop_index_backfill(id,after_run_id,had_errors) VALUES (1,'',0)")
            else:
                db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('stop_index_ready', ?)", (int(complete),))
            changed = True
        elif (
            existing_ready[0] == 0
            and has_runs
            and had_rev[0] == 0
            and db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is None
        ):
            db.execute("INSERT OR IGNORE INTO stop_index_backfill(id,after_run_id,had_errors) VALUES (1,'',0)")
            changed = True

        ready_row = db.execute("SELECT value FROM meta WHERE key='stop_index_ready'").fetchone()
        if dirty_exists and (ready_row is None or ready_row[0] != 0):
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('stop_index_ready', 0)")
            changed = True

        return changed

    @staticmethod
    def _ensure_skill_reference_projection(db):
        db.execute("CREATE TABLE IF NOT EXISTS skill_reference_fingerprints ("
                   "run_id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('skill_reference_revision',?)",
                   (secrets.randbits(62) + 1,))

    def skill_reference_generation(self) -> list[int]:
        """Read the committed reference generation only when canonical coverage is complete."""
        if self.is_lazy_empty():
            return [1, 1]
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_complete(db)
            if getattr(db, "uses_runtime_db", False):
                row = db.execute(
                    "SELECT value FROM run_meta WHERE root_key=? AND key='skill_reference_revision'",
                    (db.root_key,),
                ).fetchone()
            else:
                row = db.execute("SELECT value FROM meta WHERE key='skill_reference_revision'").fetchone()
            if row is None or type(row[0]) is not int or row[0] <= 0:
                raise SubagentRunIndexUnavailable("skill reference generation is unavailable")
            # Older committed runs may have no fingerprint until their first new write.
            return [self._membership_revision(db), row[0]]

    @staticmethod
    def _skill_reference_digest(attrs, *, active, in_recovery):
        # 恢复范围可能含已结束的 run，其 Skill 引用不再保护 Skill。
        if active:
            projection = ({key: attrs[key] for key in (
                "skill_snapshot_refs", "skill_refs", "scheduler_skill_refs", "allowed_skills",
            ) if key in attrs} if isinstance(attrs, dict) else attrs)
            return hashlib.sha256(_identity_key(projection).encode()).hexdigest()
        return "closed" if in_recovery else None

    @staticmethod
    def _write_skill_reference_fingerprint(db, run_id, digest):
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            if digest is None:
                changed = db.execute(
                    "DELETE FROM run_skill_reference_fingerprints WHERE root_key=? AND run_id=?", (rk, run_id),
                ).rowcount
            else:
                changed = db.execute(
                    "INSERT INTO run_skill_reference_fingerprints(root_key,run_id,digest) VALUES (?,?,?) "
                    "ON CONFLICT(root_key,run_id) DO UPDATE SET digest=excluded.digest "
                    "WHERE run_skill_reference_fingerprints.digest!=excluded.digest",
                    (rk, run_id, digest),
                ).rowcount
            if changed:
                db.execute(
                    "UPDATE run_meta SET value=value+1 WHERE root_key=? AND key='skill_reference_revision'",
                    (rk,),
                )
            return
        if digest is None:
            changed = db.execute("DELETE FROM skill_reference_fingerprints WHERE run_id=?", (run_id,)).rowcount
        else:
            changed = db.execute(
                "INSERT INTO skill_reference_fingerprints VALUES (?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "digest=excluded.digest WHERE digest!=excluded.digest", (run_id, digest),
            ).rowcount
        if changed:
            db.execute("UPDATE meta SET value=value+1 WHERE key='skill_reference_revision'")

    @staticmethod
    def _ensure_capacity_outbox(db) -> bool:
        had_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='capacity_outbox'",
        ).fetchone() is not None
        had_seq = db.execute(
            "SELECT 1 FROM meta WHERE key='capacity_version_seq'",
        ).fetchone() is not None
        had_ready = db.execute(
            "SELECT 1 FROM meta WHERE key='capacity_outbox_ready'",
        ).fetchone() is not None
        db.execute(
            "CREATE TABLE IF NOT EXISTS capacity_outbox ("
            "run_id TEXT PRIMARY KEY, version INTEGER NOT NULL, active INTEGER)"
        )
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('capacity_version_seq', 1)")
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('capacity_outbox_ready', 1)")
        return not (had_table and had_seq and had_ready)

    @staticmethod
    def _ensure_index_generation_id(db) -> tuple[bool, str]:
        row = db.execute("SELECT value FROM meta WHERE key='index_generation_id'").fetchone()
        if row is not None and isinstance(row[0], str) and row[0].startswith("uuid:") and len(row[0]) > 5:
            return False, row[0]
        gen_id = f"uuid:{uuid.uuid4().hex}"
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES ('index_generation_id', ?)",
            (gen_id,),
        )
        return True, gen_id

    def index_generation_id(self) -> str | None:
        """读取本运行索引的持久化 UUID 身份，供跨重启代次比对；旧库尚未写入时返回 None。"""
        if getattr(self, "uses_runtime_db", False):
            if self.is_lazy_empty():
                return None
            cached = getattr(self, "_cached_generation", None)
            if cached is not None and cached[0] == ("runtime_db", self.root_key):
                return cached[1]
            with self.committed() as db:
                db.execute("BEGIN")
                row = db.execute(
                    "SELECT value FROM run_meta WHERE root_key=? AND key='index_generation_id'",
                    (self.root_key,),
                ).fetchone()
            gen_id = row[0] if row is not None and isinstance(row[0], str) and row[0].startswith("uuid:") else None
            if gen_id is not None:
                self._cached_generation = (("runtime_db", self.root_key), gen_id)
            return gen_id
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0:
            return None
        stamp = (info.st_dev, info.st_ino)
        cached = getattr(self, "_cached_generation", None)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        with self.committed() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT value FROM meta WHERE key='index_generation_id'").fetchone()
        gen_id = row[0] if row is not None and isinstance(row[0], str) and row[0].startswith("uuid:") else None
        if gen_id is not None:
            self._cached_generation = (stamp, gen_id)
        return gen_id

    @staticmethod
    def _ensure_membership_revision(db):
        # 首次建立用随机持久代次，缺失不等同旧缓存中的零；不改变原覆盖完成证明。
        if getattr(db, "uses_runtime_db", False):
            db.execute(
                "INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'current_membership_revision',?)",
                (db.root_key, secrets.randbits(62) + 1),
            )
            return
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('current_membership_revision',?)",
                   (secrets.randbits(62) + 1,))

    def current_membership_revision(self):
        """短事务读取当前选择集合的持久代次；未知迁移/pending绝不返回默认零。"""
        if self.is_lazy_empty():
            return 1
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_complete(db)
            return self._membership_revision(db)

    @staticmethod
    def _membership_revision(db) -> int:
        if getattr(db, "uses_runtime_db", False):
            row = db.execute(
                "SELECT value FROM run_meta WHERE root_key=? AND key='current_membership_revision'",
                (db.root_key,),
            ).fetchone()
        else:
            row = db.execute("SELECT value FROM meta WHERE key='current_membership_revision'").fetchone()
        if row is None or type(row[0]) is not int or row[0] <= 0:
            raise SubagentRunIndexUnavailable("current membership generation is unavailable")
        return row[0]

    # LLM: 每连接只点查schema键；缺表或未完成种子复用原安装器，异常不能伪装成空库存。
    # 函数用途: 补未初始化的表及元数据，返回是否推进池代次，由调用者复核身份后提交。
    def _ensure_schema(self, db):
        generation = _schema_generation(db)
        current = generation == _RUN_INDEX_SCHEMA_GENERATION
        if self.read_only:
            if not current:
                raise SubagentRunIndexUnavailable(
                    "subagent run index schema unavailable",
                    schema_upgrade_required=type(generation) is int and 0 < generation < _RUN_INDEX_SCHEMA_GENERATION,
                )
            return False
        if type(generation) is int and generation > _RUN_INDEX_SCHEMA_GENERATION:
            raise SubagentRunIndexUnavailable(
                f"subagent run index schema generation {generation} exceeds {_RUN_INDEX_SCHEMA_GENERATION}; "
                "effect_outcome=not_started; next_action=use a compatible Gateway version"
            )
        if current:
            missing = {"current_membership_revision", "skill_reference_revision"} - {
                row[0] for row in db.execute("SELECT key FROM meta WHERE key IN "
                                             "('current_membership_revision','skill_reference_revision')")
            }
            if "current_membership_revision" in missing:
                self._ensure_membership_revision(db)
            if "skill_reference_revision" in missing:
                self._ensure_skill_reference_projection(db)
            gen_added, _gen_id = self._ensure_index_generation_id(db)
            outbox_upgraded = self._ensure_capacity_outbox(db)
            stop_upgraded = self._ensure_stop_obligation_projection(db)
            return bool(missing or gen_added or outbox_upgraded or stop_upgraded)
        self._install(db)
        logger.warning("SQLITE_SCHEMA_REINSTALLED store=subagent_run_index path=%s", self.path)
        return True

    def connect(self, *, write: bool = False):
        """兼容旧的延迟事务调用，新写路径显式请求 IMMEDIATE 事务。"""
        if self.read_only:
            if write:
                raise PermissionError("read-only subagent run index")
            return self._connect_existing()
        return self._tracked_transaction(immediate=write)

    @contextmanager
    def _tracked_transaction(self, *, immediate):
        if getattr(self, "uses_runtime_db", False) and self._owner_root is not None:
            self._clear_lazy_empty()
            _ensure_run_migrated(self._owner_root, self.root_key, self._family_name, self.workspace, self.path)
            pre_stack = getattr(_PRE_STAGED_CAPACITY, "stack", None)
            pre_entry = pre_stack[-1] if pre_stack and not pre_stack[-1][2] else None
            if pre_entry is not None:
                pre_entry[2] = True
            pre_changes = pre_entry[0] if pre_entry is not None else {}
            pre_intent = pre_entry[1] if pre_entry is not None else None
            raced_actual: dict[str, tuple[int] | None] = {}
            if immediate:
                ctx = kept_files.transaction(self._owner_root, scope="user", durable=True)
            else:
                ctx = kept_files._borrow_read_connection(self._owner_root, "user", writable_hint=True)
            with ctx as raw_conn:
                db = _RunRuntimeConnection(raw_conn, self.root_key, read_snapshot=not immediate)
                before_changes = db.total_changes
                try:
                    yield db
                finally:
                    if not immediate:
                        db.finish_read_snapshot()
                wrote_index = immediate or db.total_changes != before_changes
                changed = db.run_creation_basis_changed
                post_changes = dict(db.owner_capacity_changes)
                post_versions = dict(db.owner_capacity_versions)
                if pre_intent is not None and pre_changes:
                    for rid in pre_changes:
                        if rid not in post_changes:
                            raced_actual[rid] = db.execute(
                                "SELECT active FROM run_runs WHERE root_key=? AND run_id=?",
                                (self.root_key, rid),
                            ).fetchone()
            self._post_transaction_hooks(
                wrote_index=wrote_index, changed=changed, pre_intent=pre_intent,
                pre_changes=pre_changes, post_changes=post_changes,
                post_versions=post_versions, raced_actual=raced_actual,
            )
            return
        remaining = retry_remaining_seconds()
        gate = self._pool._write_gate
        pre_stack = getattr(_PRE_STAGED_CAPACITY, "stack", None)
        pre_entry = pre_stack[-1] if pre_stack and not pre_stack[-1][2] else None
        if pre_entry is not None:
            pre_entry[2] = True
        pre_changes = pre_entry[0] if pre_entry is not None else {}
        pre_intent = pre_entry[1] if pre_entry is not None else None
        raced_actual: dict[str, tuple[int] | None] = {}
        with ExitStack() as resources:
            if remaining is None:
                db = resources.enter_context(self._pool.checkout(write=immediate))
            else:
                if remaining <= 0:
                    raise BlockingIOError("subagent run index checkout deadline expired")
                while True:
                    try:
                        with nonblocking_sqlite_checkout():
                            db = resources.enter_context(self._pool.checkout(write=immediate))
                        break
                    except (BlockingIOError, sqlite3.OperationalError) as exc:
                        if isinstance(exc, sqlite3.OperationalError):
                            code = getattr(exc, "sqlite_errorcode", None)
                            busy_codes = tuple(
                                c for c in (getattr(sqlite3, "SQLITE_BUSY", None), getattr(sqlite3, "SQLITE_LOCKED", None))
                                if c is not None
                            )
                            if code not in busy_codes and "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                                raise
                        with gate.condition:
                            rem = retry_remaining_seconds()
                            if rem is None or rem <= 0:
                                if isinstance(exc, BlockingIOError):
                                    raise
                                raise BlockingIOError("subagent run index checkout deadline expired") from exc
                            if isinstance(exc, BlockingIOError) and gate.active_writers > 0:
                                gate.condition.wait_for(lambda: gate.active_writers == 0, timeout=rem)
                            else:
                                gate.condition.wait(timeout=min(rem, 0.05))
            before_changes = db.total_changes
            db.run_creation_basis_changed = False
            db.owner_capacity_changes = {}
            db.owner_capacity_versions = {}
            yield db
            wrote_index = immediate or db.total_changes != before_changes
            changed = db.run_creation_basis_changed
            post_changes = dict(db.owner_capacity_changes)
            post_versions = dict(db.owner_capacity_versions)
            if pre_intent is not None and pre_changes:
                for rid in pre_changes:
                    if rid not in post_changes:
                        raced_actual[rid] = db.execute(
                            "SELECT active FROM runs WHERE run_id=?", (rid,),
                        ).fetchone()
        self._post_transaction_hooks(
            wrote_index=wrote_index, changed=changed, pre_intent=pre_intent,
            pre_changes=pre_changes, post_changes=post_changes,
            post_versions=post_versions, raced_actual=raced_actual,
        )

    def _post_transaction_hooks(
        self, *, wrote_index, changed, pre_intent, pre_changes, post_changes, post_versions, raced_actual,
    ) -> None:
        if wrote_index:
            from .service import invalidate_empty_subagent_workspace

            invalidate_empty_subagent_workspace(self.workspace)
        remaining_changes = dict(post_changes)
        confirmed_versions: dict[str, int] = {}
        if pre_intent is not None:
            from .owner_capacity import _bind_settlement_versions, settle_capacity_changes

            proj, project, gen, token, _staged_map = pre_intent
            matched = {}
            for rid, staged_row in pre_changes.items():
                actual_row = post_changes[rid] if rid in post_changes else raced_actual.get(rid)
                if actual_row == staged_row:
                    matched[rid] = staged_row
                    remaining_changes.pop(rid, None)
            if matched:
                matched_versions = {rid: post_versions[rid] for rid in matched if rid in post_versions}
                with _bind_settlement_versions(matched_versions, confirmed_versions):
                    settle_capacity_changes((proj, project, gen, token, matched))
            for rid, staged_row in pre_changes.items():
                if rid not in matched and rid not in post_changes:
                    remaining_changes[rid] = raced_actual.get(rid)
        if remaining_changes:
            from .owner_capacity import (
                _bind_settlement_versions,
                _bind_stage_versions,
                _defer_capacity_settlement,
                _track_capacity_snapshot,
                settle_capacity_changes,
            )

            remaining_versions = {rid: post_versions[rid] for rid in remaining_changes if rid in post_versions}
            project_key = str(self.workspace.resolve())
            with _track_capacity_snapshot(project_key):
                try:
                    with _bind_stage_versions(remaining_versions):
                        intent = self._stage_capacity_outside_tx(remaining_changes)
                except (OSError, sqlite3.Error, SubagentRunIndexUnavailable) as exc:
                    _defer_capacity_settlement(self, exc)
                    intent = None
                if intent is not None:
                    with _bind_settlement_versions(remaining_versions, confirmed_versions):
                        settle_capacity_changes(intent)
        if confirmed_versions:
            self._ack_capacity_outbox(confirmed_versions)
        if changed:
            note_creation_commit(self.workspace)

    def _stage_capacity_outside_tx(self, changes):
        if not changes or self.read_only or type(self).filename != SubagentRunIndex.filename:
            return None
        from .owner_capacity import stage_capacity_changes

        if self.capacity_directory is not None:
            return stage_capacity_changes(self, None, changes)
        try:
            with self.committed() as rdb:
                return stage_capacity_changes(self, rdb, changes)
        except SubagentRunIndexUnavailable:
            return None

    def _capacity_directory_for_index(self) -> Path | None:
        if self.read_only or type(self).filename != SubagentRunIndex.filename:
            return None
        from .owner_capacity import _capacity_for_workspace

        directory = self.capacity_directory
        if directory is not None:
            return Path(directory)
        directory = _capacity_for_workspace(self.workspace.resolve())
        if directory is not None:
            return directory
        if self.is_lazy_empty():
            return None
        try:
            with self.committed() as rdb:
                if getattr(rdb, "uses_runtime_db", False):
                    binding = rdb.execute(
                        "SELECT directory FROM run_owner_capacity_binding WHERE root_key=?",
                        (rdb.root_key,),
                    ).fetchone()
                    if binding and binding[0]:
                        return Path(binding[0])
                elif rdb.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='owner_capacity_binding' AND type='table'",
                ).fetchone():
                    binding = rdb.execute("SELECT directory FROM owner_capacity_binding").fetchone()
                    if binding and binding[0]:
                        return Path(binding[0])
        except (OSError, sqlite3.Error, SubagentRunIndexUnavailable):
            return None
        return None

    def _sample_owner_prune_epoch(self) -> None:
        from .owner_capacity import _read_project_prune_epoch

        directory = self._capacity_directory_for_index()
        _PRE_STAGED_CAPACITY.prune_epoch = _read_project_prune_epoch(
            directory, str(self.workspace.resolve()),
        )

    @contextmanager
    def _pre_stage_capacity(self, changes):
        if not changes:
            try:
                yield
            finally:
                _PRE_STAGED_CAPACITY.prune_epoch = None
            return
        from .owner_capacity import (
            _bind_pre_stage_collector,
            _bind_stage_prune_epoch,
            _unregister_in_flight_intent,
        )

        prune_epoch = getattr(_PRE_STAGED_CAPACITY, "prune_epoch", None)
        _PRE_STAGED_CAPACITY.prune_epoch = None
        registered: list[tuple[str, str, str]] = []
        try:
            with _bind_pre_stage_collector(registered), _bind_stage_prune_epoch(prune_epoch):
                intent = self._stage_capacity_outside_tx(changes)
            stack = getattr(_PRE_STAGED_CAPACITY, "stack", None)
            if stack is None:
                stack = _PRE_STAGED_CAPACITY.stack = []
            stack.append([dict(changes), intent, False])
            try:
                yield
            finally:
                stack.pop()
        finally:
            if registered:
                _unregister_in_flight_intent(registered)

    def _pre_stage_changes_for_active(self, run_id: str, active: int) -> dict[str, tuple[int] | None]:
        if self.read_only or type(self).filename != SubagentRunIndex.filename:
            return {}
        self._sample_owner_prune_epoch()
        if self.is_lazy_empty():
            if active == 1:
                self.ensure_initialized()
                return {run_id: (1,)}
            _PRE_STAGED_CAPACITY.prune_epoch = None
            return {}
        try:
            with self.committed() as rdb:
                if getattr(rdb, "uses_runtime_db", False):
                    prev = rdb.execute(
                        "SELECT active FROM run_runs WHERE root_key=? AND run_id=?", (rdb.root_key, run_id),
                    ).fetchone()
                else:
                    prev = rdb.execute("SELECT active FROM runs WHERE run_id=?", (run_id,)).fetchone()
        except SubagentRunIndexUnavailable:
            _PRE_STAGED_CAPACITY.prune_epoch = None
            return {}
        prev_active = prev is not None and prev[0] == 1
        if (prev_active and active == 0) or (not prev_active and active == 1):
            return {run_id: (active,)}
        _PRE_STAGED_CAPACITY.prune_epoch = None
        return {}

    def _pre_stage_changes_for_pending(self, run_id: str, *, can_reactivate: bool) -> dict[str, tuple[int] | None]:
        if self.read_only or type(self).filename != SubagentRunIndex.filename:
            return {}
        self._sample_owner_prune_epoch()
        if self.is_lazy_empty():
            self.ensure_initialized()
            return {run_id: (1,)}
        try:
            with self.committed() as rdb:
                if getattr(rdb, "uses_runtime_db", False):
                    prior = rdb.execute(
                        "SELECT active FROM run_runs WHERE root_key=? AND run_id=?", (rdb.root_key, run_id),
                    ).fetchone()
                else:
                    prior = rdb.execute("SELECT active FROM runs WHERE run_id=?", (run_id,)).fetchone()
        except SubagentRunIndexUnavailable:
            _PRE_STAGED_CAPACITY.prune_epoch = None
            return {}
        if prior is None or (not prior[0] and can_reactivate):
            return {run_id: (1,)}
        _PRE_STAGED_CAPACITY.prune_epoch = None
        return {}

    def _pre_stage_changes_for_discard(self, run_id: str) -> dict[str, tuple[int] | None]:
        if self.read_only or type(self).filename != SubagentRunIndex.filename:
            return {}
        if self.is_lazy_empty():
            _PRE_STAGED_CAPACITY.prune_epoch = None
            return {}
        self._sample_owner_prune_epoch()
        try:
            with self.committed() as rdb:
                if getattr(rdb, "uses_runtime_db", False):
                    found = rdb.execute(
                        "SELECT 1 FROM run_runs WHERE root_key=? AND run_id=? AND pending=1",
                        (rdb.root_key, run_id),
                    ).fetchone()
                else:
                    found = rdb.execute("SELECT 1 FROM runs WHERE run_id=? AND pending=1", (run_id,)).fetchone()
                if found is not None:
                    return {run_id: None}
        except SubagentRunIndexUnavailable:
            pass
        _PRE_STAGED_CAPACITY.prune_epoch = None
        return {}

    def bind_capacity_directory(self, directory):
        """自定义项目目录的直接写者从同一已提交索引读原 owner 绑定。"""
        directory = str(Path(directory).resolve())
        with self.connect(write=True) as db:
            if getattr(db, "uses_runtime_db", False):
                previous = db.execute(
                    "SELECT directory FROM run_owner_capacity_binding WHERE root_key=?", (db.root_key,),
                ).fetchone()
                if previous is None:
                    db.execute(
                        "INSERT INTO run_owner_capacity_binding(root_key,directory) VALUES (?,?)",
                        (db.root_key, directory),
                    )
                elif previous[0] != directory:
                    raise SubagentRunIndexUnavailable("project capacity owner binding changed")
                return
            db.execute("CREATE TABLE IF NOT EXISTS owner_capacity_binding (directory TEXT NOT NULL)")
            previous = db.execute("SELECT directory FROM owner_capacity_binding").fetchone()
            if previous is None:
                db.execute("INSERT INTO owner_capacity_binding VALUES (?)", (directory,))
            elif previous[0] != directory:
                raise SubagentRunIndexUnavailable("project capacity owner binding changed")

    @contextmanager
    def committed(self):
        """读取现有提交；投影异常沿原 recoverable 状态报告，禁止安装和创建锁。"""
        if getattr(self, "uses_runtime_db", False) and self._owner_root is not None:
            if not self.read_only and not self.is_lazy_empty():
                _ensure_run_migrated(self._owner_root, self.root_key, self._family_name, self.workspace, self.path)
            try:
                with kept_files._borrow_read_connection(
                    self._owner_root, "user", writable_hint=not self.read_only,
                ) as conn:
                    proxy = _RunRuntimeConnection(conn, self.root_key, read_snapshot=True)
                    try:
                        yield proxy
                    finally:
                        proxy.finish_read_snapshot()
            except (OSError, sqlite3.Error) as exc:
                kind = getattr(exc, "sqlite_errorname", type(exc).__name__)
                raise SubagentRunIndexUnavailable(
                    f"subagent run index committed read unavailable: {kind}; "
                    "effect_outcome=not_started; next_action=retry after run index maintenance"
                ) from exc
            return
        try:
            with self._reader._connect_existing() as db:
                yield db
        except (OSError, sqlite3.Error) as exc:
            kind = getattr(exc, "sqlite_errorname", type(exc).__name__)
            raise SubagentRunIndexUnavailable(
                f"subagent run index committed read unavailable: {kind}; "
                "effect_outcome=not_started; next_action=retry after run index maintenance"
            ) from exc

    def _connect_existing(self):
        if getattr(self, "uses_runtime_db", False) and self._owner_root is not None:
            return self.committed()
        return self._pool.checkout()

    def reinstallable_after_read(self, error: SubagentRunIndexUnavailable) -> bool:
        """维护只重装缺失或支持的旧代索引，损坏和不明代次仍拒绝。"""
        if getattr(self, "uses_runtime_db", False):
            return False
        if error.schema_upgrade_required:
            return True
        if not isinstance(error.__cause__, FileNotFoundError):
            return False
        return _sqlite_family_absent(self.path)

    def _open_verified(self) -> sqlite3.Connection:
        """冷开复核目录和边车文件，不开关可能持有记录锁的数据库 FD。"""
        with ExitStack() as resources:
            parent_fd = None
            if not self.read_only and nofollow_fs._supports_dir_fd():
                parent_fd = open_directory_beneath(self.workspace, (), require_dir_fd=True)
                resources.callback(os.close, parent_fd)
                root = os.fstat(parent_fd)
            else:
                root = nofollow_fs._portable_directory(self.workspace, (), create=False).lstat()
            born_without_family = False
            if not self.read_only:
                family_absent = _sqlite_family_absent(self.path)
                born_without_family = ensure_private_sqlite_birth(self.path, parent_fd=parent_fd) and family_absent
            files = _sqlite_file_infos(self.path, tighten=not self.read_only)
            verified = _verify_sqlite_files(self.workspace, self.path, root, files)
            self._pool._check_file_binding(files)
            if born_without_family:
                _require_empty_sqlite_birth(self.path, verified)
                # 必须在 SQLite 建立本代 WAL 前关闭旧空闲者，避免旧关闭操作碰到新侧车。
                retire_idle_connections(path=self.path, now=float("inf"))
                _require_empty_sqlite_birth(self.path, _verify_sqlite_files(self.workspace, self.path, root, files))

            uri = self.path.absolute().as_uri() + ("?mode=ro" if self.read_only else "?mode=rw")
            if self.read_only:
                wal, shm = Path(f"{self.path}-wal"), Path(f"{self.path}-shm")
                if Path(f"{self.path}-journal") in files or (wal in files) != (shm in files):
                    raise SubagentRunIndexUnavailable("subagent run index WAL coverage unavailable")
                if len(files) == 1:
                    uri += "&immutable=1"
            # 3.14t 的 Python 语句缓存可能把已关闭连接的 FD 留到原线程再次运行。
            # 只读连接在允许等待的常规路径下同样需要 busy_timeout，避免与并发开/关连接时的短暂 WAL 恢复竞争立即报 SQLITE_BUSY_RECOVERY；
            # 非阻塞上下文（may_wait=False）仍以 timeout=0 开库并在返回池前恢复 5000ms，交由 PooledSqlite._without_busy_wait 临时压零。
            may_wait = sqlite_checkout_may_wait()
            db = sqlite3.connect(uri, uri=True, timeout=0 if not may_wait else 5,
                                 check_same_thread=False, cached_statements=0, factory=_RunIndexConnection)
            try:
                verified = _verify_sqlite_files(self.workspace, self.path, root, files)
                main = verified[self.path]
                db._index_identity = main.st_dev, main.st_ino
                if born_without_family:
                    self._pool._bind_born_main(_require_empty_sqlite_birth(self.path, verified))
                if self.read_only:
                    db.execute("PRAGMA query_only=ON").close()
                else:
                    # 原生 SQLite 能力允许最后一个写者关闭时保留已建 WAL/SHM；后续读者无需重建边车。
                    persist_sidecars = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
                    if persist_sidecars is not None and hasattr(db, "setconfig"):
                        db.setconfig(persist_sidecars, True)
                    # 2.1：写者保持 WAL + 默认 FULL 同步以守住持久性，并沿用全局规范 WAL 体积上限防止无界膨胀。
                    try:
                        mode_row = db.execute("PRAGMA journal_mode").fetchone()
                        if mode_row is None or str(mode_row[0]).lower() != "wal":
                            db.execute("PRAGMA journal_mode=WAL").close()
                        db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}").close()
                    except sqlite3.OperationalError:
                        pass
                if not may_wait:
                    db.execute("PRAGMA busy_timeout=5000").close()
                return db
            except BaseException:
                db.close()
                raise

    # LLM: 每次规范提交先登记 pending；旧 pending 无恢复凭据仍视为可能已发表，不能重试后降格为未发表。
    # 函数用途: 在规范文件写入前留下精确 run 未结记录及首存没有 locator 时的恢复定位字段。
    def mark_pending(self, run_id: str, *, task=None) -> None:
        from .service import note_subagent_created

        note_subagent_created(self.workspace)
        run_id = validate_opaque_id(run_id, kind="run_id")
        recovery_json, published, can_reactivate = None, False, False
        if task is not None:
            if task.id != run_id:
                raise ValueError("pending canonical identity mismatch")
            recovery = {"id": run_id, "created_at": task.created_at, "task_dir": task.task_dir,
                        "task_workspace_dir": task.task_workspace_dir,
                        "agent_run_workspace_dir": task.agent_run_workspace_dir}
            attrs = task.attributes if isinstance(task.attributes, dict) else {}
            parent = text_value(task.parent_id)
            recovery["scope"] = {
                "parent_id": parent,
                "lineage_ids": sorted(filter(None, {run_id, parent, text_value(task.root_id),
                                                      text_value(attrs.get("conversation_task_id"))})),
                "request_key": text_value(attrs.get(CONVERSATION_REQUEST_ID_ATTR)),
            }
            canonical = canonical_state_path_from_payload(recovery)
            if canonical is None:
                raise ValueError("pending canonical path unavailable")
            published = canonical.exists() or (self.workspace / run_id / "task.json").exists()
            recovery_json = _identity_key(recovery)
            can_reactivate = not task_status_in(task.status, SUBAGENT_ENDED_STATUSES)
        pre_changes = self._pre_stage_changes_for_pending(run_id, can_reactivate=can_reactivate)
        with self._pre_stage_capacity(pre_changes), self.connect(write=True) as db:
            if getattr(db, "uses_runtime_db", False):
                rk = db.root_key
                prior = db.execute("SELECT active,pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
                if recovery_json is not None:
                    published = published or bool(db.execute(
                        "SELECT 1 FROM run_runs r WHERE r.root_key=? AND r.run_id=? AND (r.pending=0 OR EXISTS "
                        "(SELECT 1 FROM run_lookup l WHERE l.root_key=r.root_key AND l.run_id=r.run_id) OR NOT EXISTS "
                        "(SELECT 1 FROM run_pending_commits p WHERE p.root_key=r.root_key AND p.run_id=r.run_id))",
                        (rk, run_id),
                    ).fetchone())
                    db.execute(
                        "INSERT INTO run_pending_commits(root_key,run_id,recovery,was_published) VALUES (?,?,?,?) "
                        "ON CONFLICT(root_key,run_id) DO UPDATE SET "
                        "recovery=excluded.recovery,was_published=max(was_published,excluded.was_published) "
                        "WHERE run_pending_commits.recovery IS NOT excluded.recovery "
                        "OR run_pending_commits.was_published<excluded.was_published",
                        (rk, run_id, recovery_json, int(published)),
                    )
                db.execute(
                    "INSERT INTO run_runs(root_key,run_id,active,audit_epoch,updated,pending) VALUES (?,?,1,NULL,0,1) "
                    "ON CONFLICT(root_key,run_id) DO UPDATE SET pending=1 WHERE run_runs.pending=0",
                    (rk, run_id),
                )
                reactivation = prior is not None and not prior[0] and can_reactivate
                if reactivation:
                    db.execute("UPDATE run_runs SET active=1 WHERE root_key=? AND run_id=?", (rk, run_id))
                if prior is None or reactivation:
                    self._record_capacity_change(db, run_id)
                if prior is None or not prior[1] or reactivation:
                    db.run_creation_basis_changed = True
                return
            prior = db.execute("SELECT active,pending FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if recovery_json is not None:
                # 旧 committed 或没有恢复凭据的未知 pending 都不可因文件缺失而删除占位。
                published = published or bool(db.execute(
                    "SELECT 1 FROM runs r WHERE r.run_id=? AND (r.pending=0 OR EXISTS "
                    "(SELECT 1 FROM run_lookup l WHERE l.run_id=r.run_id) OR NOT EXISTS "
                    "(SELECT 1 FROM pending_commits p WHERE p.run_id=r.run_id))", (run_id,)).fetchone())
                db.execute("INSERT INTO pending_commits VALUES (?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                           "recovery=excluded.recovery,was_published=max(was_published,excluded.was_published) "
                           "WHERE pending_commits.recovery IS NOT excluded.recovery "
                           "OR pending_commits.was_published<excluded.was_published",
                           (run_id, recovery_json, int(published)))
            db.execute("INSERT INTO runs(run_id,active,audit_epoch,updated,pending) VALUES (?,1,NULL,0,1) "
                       "ON CONFLICT(run_id) DO UPDATE SET pending=1 WHERE runs.pending=0", (run_id,))
            reactivation = prior is not None and not prior[0] and can_reactivate
            if reactivation:
                db.execute("UPDATE runs SET active=1 WHERE run_id=?", (run_id,))
            if prior is None or reactivation:
                self._record_capacity_change(db, run_id)
            if prior is None or not prior[1] or reactivation:
                db.run_creation_basis_changed = True

    # LLM: 调用方持有原 canonical guard；可复用迁移批次连接，但不接受模型提供的投影。
    # 函数用途: 规范状态发表后原子更新计数、谱系、系统展示编号及三种精确复用身份。
    def upsert(self, task, *, connection=None) -> None:
        from .service import note_subagent_created

        note_subagent_created(self.workspace)
        if connection is None:
            with self.upserting(task):
                pass
        else:
            # 显式连接沿用调用方已建立的事务，以便原子地组合其他 SQL。
            self._write_projection(connection, self._prepare_projection(task), watch=self._watch_creation_basis())

    def _watch_creation_basis(self) -> bool:
        return bool(creation_guard_held(self.workspace) or active_creation_root(self.workspace))

    @contextmanager
    def upserting(self, task):
        """先从规范快照准备列，再在同一写事务中发表投影和调用方的 SQL。"""
        from .service import note_subagent_created

        note_subagent_created(self.workspace)
        projection = self._prepare_projection(task)
        watch = self._watch_creation_basis()
        pre_changes = self._pre_stage_changes_for_active(projection.run[0], projection.run[1])
        with self._pre_stage_capacity(pre_changes), self.connect(write=True) as db:
            self._write_projection(db, projection, watch=watch)
            yield db

    @staticmethod
    def _projection_relevant_signature(projection: _RunProjection) -> tuple:
        return (
            projection.run[:3],
            projection.membership,
            projection.current_membership,
            projection.skill_digest,
            projection.lookup,
            projection.system_name,
            tuple(row[:-1] for row in projection.reusable),
            projection.stop_obligations,
        )

    @classmethod
    def projection_relevant_matches(cls, before: _RunProjection, after: _RunProjection) -> bool:
        return cls._projection_relevant_signature(before) == cls._projection_relevant_signature(after)

    def has_published_projection(self, projection: _RunProjection) -> bool:
        """Fast read-only check that the run already has a committed, non-pending projection."""
        if self.is_lazy_empty():
            return False
        run_id, active, epoch, _ = projection.run
        try:
            with self.committed() as db:
                db.execute("BEGIN")
                if getattr(db, "uses_runtime_db", False):
                    rk = db.root_key
                    row = db.execute(
                        "SELECT active, audit_epoch, pending FROM run_runs WHERE root_key=? AND run_id=?",
                        (rk, run_id),
                    ).fetchone()
                    if tuple(row) != (active, epoch, 0) if row is not None else True:
                        return False
                    if db.execute("SELECT 1 FROM run_pending_commits WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone() is not None:
                        return False
                    if db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone() is not None:
                        return False
                    lk = db.execute("SELECT parent_id, cover_open FROM run_lookup WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
                    if (tuple(lk) if lk is not None else None) != projection.lookup[1:]:
                        return False
                    if {tuple(r) for r in db.execute("SELECT scope_id, kind, run_id FROM run_membership WHERE root_key=? AND run_id=?", (rk, run_id))} != set(projection.membership):
                        return False
                    if {tuple(r) for r in db.execute("SELECT scope_id, kind, run_id, stop_open, stop_exit_at FROM run_stop_obligations WHERE root_key=? AND run_id=?", (rk, run_id))} != set(projection.stop_obligations):
                        return False
                    return True
                row = db.execute(
                    "SELECT active, audit_epoch, pending FROM runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None or tuple(row) != (active, epoch, 0):
                    return False
                if db.execute("SELECT 1 FROM pending_commits WHERE run_id=?", (run_id,)).fetchone() is not None:
                    return False
                if db.execute("SELECT 1 FROM stop_dirty_runs WHERE run_id=?", (run_id,)).fetchone() is not None:
                    return False
                if db.execute("SELECT parent_id, cover_open FROM run_lookup WHERE run_id=?", (run_id,)).fetchone() != projection.lookup[1:]:
                    return False
                if set(db.execute("SELECT scope_id, kind, run_id FROM membership WHERE run_id=?", (run_id,))) != set(projection.membership):
                    return False
                if set(db.execute("SELECT scope_id, kind, run_id, stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?", (run_id,))) != set(projection.stop_obligations):
                    return False
                return True
        except SubagentRunIndexUnavailable:
            return False

    def _prepare_projection(self, task) -> _RunProjection:
        run_id = validate_opaque_id(task.id, kind="run_id")
        attrs = task.attributes if isinstance(task.attributes, dict) else {}
        try:
            epoch = max(0, int(attrs.get("audit_run_epoch") or 0))
        except (TypeError, ValueError):
            epoch = None
        active = int(not task_status_in(task.status, SUBAGENT_ENDED_STATUSES))
        updated = task.updated_at or task.created_at or 0
        lineage = {run_id, str(task.root_id or "").strip(), str(task.parent_id or "").strip(),
                   str(attrs.get("conversation_task_id") or "").strip()}
        rows = [(key, "lineage", run_id) for key in lineage if key]
        rows.append((text_value(task.status), "status", run_id))
        rows.append((_current_thread_id(task), "thread", run_id))
        if any(capability_request_requires_parent_resolution(request.status) for request in task.capability_requests):
            rows.append(("", "capability", run_id))
        from ..runtime_closeout import pending_closeout

        if pending_closeout(task) is not None:
            rows.append(("", "closeout", run_id))
        if parent_wait_blocks_dispatch(task):
            rows.append(("", "parent_wait", run_id))
        request = str(attrs.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip()
        if request:
            rows.append((request, "request", run_id))
        skill_digest = self._skill_reference_digest(
            task.attributes, active=active,
            in_recovery=any(kind in {"closeout", "parent_wait"} for _, kind, _ in rows),
        )
        current_members = frozenset(row for row in rows if row[1] in {"status", "thread", "lineage"} and active)

        parent = text_value(task.parent_id)
        cover_open = int(not task_status_in(task.status, SUBAGENT_RECOVERY_CLOSED_STATUSES))
        match = re.fullmatch(r"agent-d(0|[1-9][0-9]*)-.+-([1-9][0-9]*)", text_value(task.agent_name))
        system_name = (run_id, parent, int(match[1]), match[2]) if match else None
        reusable = []
        if not is_retired_audit_run(task) and task_status_in(task.status, SUBAGENT_REUSABLE_STATUSES):
            identities = {"work": text_value(attrs.get("work_scope_key")),
                          "repair": repair_contract_identity_from_context_packs(task.context_packs),
                          "idempotency": idempotency_contract_identity_from_context_packs(task.context_packs)}
            roots = _write_roots_key(task.allowed_write_roots, exclude=task.task_dir)
            if any(identities.values()):
                common = (parent, text_value(task.root_id), text_value(task.role), roots,
                          _display_identity(task.agent_name), run_id, updated)
                reusable = [(kind, _identity_key(identity), *common) for kind, identity in identities.items()
                            if identity]
        stop_open, stop_exit_at = _stop_obligation_state(task)
        stop_obligations = tuple(
            (scope_id, kind, run_id, stop_open, stop_exit_at)
            for scope_id, kind, _rid in rows
            if kind in ("lineage", "request") and (stop_open == 1 or stop_exit_at > 0.0)
        )
        return _RunProjection(
            run=(run_id, active, epoch, updated), membership=tuple(rows), current_membership=current_members,
            skill_digest=skill_digest, lookup=(run_id, parent, cover_open), system_name=system_name,
            reusable=tuple(reusable), stop_obligations=stop_obligations,
        )

    def _write_projection(self, db, projection: _RunProjection, *, watch: bool) -> None:
        run_id, active, _, _ = projection.run
        before = self._creation_basis(db, run_id) if watch and not db.run_creation_basis_changed else None
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            previous_active = db.execute("SELECT active FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            runs_changed = db.execute(
                "INSERT INTO run_runs(root_key,run_id,active,audit_epoch,updated,pending) VALUES (?,?,?,?,?,0) "
                "ON CONFLICT(root_key,run_id) DO UPDATE SET "
                "active=excluded.active,audit_epoch=excluded.audit_epoch,updated=excluded.updated,pending=0 "
                "WHERE (run_runs.active,run_runs.audit_epoch,run_runs.pending) IS NOT "
                "(excluded.active,excluded.audit_epoch,0)",
                (rk, *projection.run),
            ).rowcount
            if not runs_changed:
                db.execute(
                    "UPDATE run_runs SET updated=? WHERE root_key=? AND run_id=? AND updated IS NOT ?",
                    (projection.run[3], rk, run_id, projection.run[3]),
                )
            existing_members = {tuple(r) for r in db.execute(
                "SELECT scope_id,kind,run_id FROM run_membership WHERE root_key=? AND run_id=?", (rk, run_id),
            )}
            previous_members = {row for row in existing_members if row[1] in ("status", "thread", "lineage")}
            desired_members = set(projection.membership)
            if removed_members := existing_members - desired_members:
                db.executemany(
                    "DELETE FROM run_membership WHERE root_key=? AND scope_id=? AND kind=? AND run_id=?",
                    [(rk, *m) for m in sorted(removed_members)],
                )
            if added_members := desired_members - existing_members:
                db.executemany(
                    "INSERT INTO run_membership(root_key,scope_id,kind,run_id) VALUES (?,?,?,?)",
                    [(rk, *m) for m in sorted(added_members)],
                )
            if not projection.stop_obligations:
                db.execute("DELETE FROM run_stop_obligations WHERE root_key=? AND run_id=?", (rk, run_id))
            else:
                keep_clauses = " OR ".join("(scope_id=? AND kind=?)" for _ in projection.stop_obligations)
                keep_params: list[object] = [rk, run_id]
                for scope_id, kind, _, _, _ in projection.stop_obligations:
                    keep_params.extend((scope_id, kind))
                db.execute(
                    f"DELETE FROM run_stop_obligations WHERE root_key=? AND run_id=? AND NOT ({keep_clauses})",
                    keep_params,
                )
                db.executemany(
                    "INSERT INTO run_stop_obligations(root_key,scope_id,kind,run_id,stop_open,stop_exit_at) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(root_key,scope_id,kind,run_id) DO UPDATE SET "
                    "stop_open=excluded.stop_open,stop_exit_at=excluded.stop_exit_at "
                    "WHERE (run_stop_obligations.stop_open,run_stop_obligations.stop_exit_at) IS NOT "
                    "(excluded.stop_open,excluded.stop_exit_at)",
                    [(rk, *o) for o in projection.stop_obligations],
                )
            if (
                runs_changed
                or removed_members
                or added_members
                or db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone() is not None
            ):
                self._acknowledge_stop_dirty_run(db, run_id, max_rev=self._stop_dirty_seq(db))
            self._write_skill_reference_fingerprint(db, run_id, projection.skill_digest)
            if any(row[1] == "status" and row[0] in SUBAGENT_ENDED_STATUSES for row in previous_members):
                previous_members = set()
            if projection.current_membership != previous_members:
                self._ensure_membership_revision(db)
                db.execute("UPDATE run_meta SET value=value+1 WHERE root_key=? AND key='current_membership_revision'", (rk,))
            db.execute(
                "INSERT INTO run_lookup(root_key,run_id,parent_id,cover_open) VALUES (?,?,?,?) "
                "ON CONFLICT(root_key,run_id) DO UPDATE SET "
                "parent_id=excluded.parent_id,cover_open=excluded.cover_open "
                "WHERE (run_lookup.parent_id,run_lookup.cover_open) IS NOT "
                "(excluded.parent_id,excluded.cover_open)",
                (rk, *projection.lookup),
            )
            if projection.system_name is None:
                db.execute("DELETE FROM run_system_names WHERE root_key=? AND run_id=?", (rk, run_id))
            else:
                db.execute(
                    "INSERT INTO run_system_names(root_key,run_id,parent_id,depth,ordinal) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(root_key,run_id) DO UPDATE SET "
                    "parent_id=excluded.parent_id,depth=excluded.depth,ordinal=excluded.ordinal "
                    "WHERE (run_system_names.parent_id,run_system_names.depth,run_system_names.ordinal) IS NOT "
                    "(excluded.parent_id,excluded.depth,excluded.ordinal)",
                    (rk, *projection.system_name),
                )
            removed_kinds = {"work", "repair", "idempotency"}.difference(row[0] for row in projection.reusable)
            if removed_kinds:
                placeholders = ",".join("?" for _ in removed_kinds)
                db.execute(
                    f"DELETE FROM run_reusable WHERE root_key=? AND kind IN ({placeholders}) AND run_id=?",
                    (rk, *removed_kinds, run_id),
                )
            if projection.reusable:
                db.executemany(
                    "INSERT INTO run_reusable(root_key,kind,identity,parent_id,root_id,role,write_roots,"
                    "display_identity,run_id,updated) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(root_key,kind,run_id) DO UPDATE SET "
                    "identity=excluded.identity,parent_id=excluded.parent_id,root_id=excluded.root_id,"
                    "role=excluded.role,write_roots=excluded.write_roots,display_identity=excluded.display_identity,"
                    "updated=excluded.updated "
                    "WHERE (run_reusable.identity,run_reusable.parent_id,run_reusable.root_id,run_reusable.role,"
                    "run_reusable.write_roots,run_reusable.display_identity,run_reusable.updated) IS NOT "
                    "(excluded.identity,excluded.parent_id,excluded.root_id,excluded.role,"
                    "excluded.write_roots,excluded.display_identity,excluded.updated)",
                    [(rk, *r) for r in projection.reusable],
                )
            db.execute("DELETE FROM run_pending_commits WHERE root_key=? AND run_id=?", (rk, run_id))
            prev_tuple = tuple(previous_active) if previous_active is not None else None
            if (prev_tuple == (1,) and active == 0) or (prev_tuple != (1,) and active == 1):
                self._record_capacity_change(db, run_id)
            if before is not None and before != self._creation_basis(db, run_id):
                db.run_creation_basis_changed = True
            return
        previous_active = db.execute("SELECT active FROM runs WHERE run_id=?", (run_id,)).fetchone()
        runs_changed = db.execute(
            "INSERT INTO runs VALUES (?,?,?,?,0) ON CONFLICT(run_id) DO UPDATE SET "
            "active=excluded.active,audit_epoch=excluded.audit_epoch,updated=excluded.updated,pending=0 "
            "WHERE (runs.active,runs.audit_epoch,runs.pending) IS NOT "
            "(excluded.active,excluded.audit_epoch,0)",
            projection.run,
        ).rowcount
        if not runs_changed:
            db.execute(
                "UPDATE runs SET updated=? WHERE run_id=? AND updated IS NOT ?",
                (projection.run[3], run_id, projection.run[3]),
            )
        existing_members = set(db.execute(
            "SELECT scope_id,kind,run_id FROM membership WHERE run_id=?", (run_id,),
        ))
        previous_members = {row for row in existing_members if row[1] in ("status", "thread", "lineage")}
        desired_members = set(projection.membership)
        if removed_members := existing_members - desired_members:
            db.executemany("DELETE FROM membership WHERE scope_id=? AND kind=? AND run_id=?", sorted(removed_members))
        if added_members := desired_members - existing_members:
            db.executemany("INSERT INTO membership VALUES (?,?,?)", sorted(added_members))
        if not projection.stop_obligations:
            db.execute("DELETE FROM stop_obligations WHERE run_id=?", (run_id,))
        else:
            keep_clauses = " OR ".join("(scope_id=? AND kind=?)" for _ in projection.stop_obligations)
            keep_params: list[object] = [run_id]
            for scope_id, kind, _, _, _ in projection.stop_obligations:
                keep_params.extend((scope_id, kind))
            db.execute(
                f"DELETE FROM stop_obligations WHERE run_id=? AND NOT ({keep_clauses})",
                keep_params,
            )
            db.executemany(
                "INSERT INTO stop_obligations VALUES (?,?,?,?,?) ON CONFLICT(scope_id,kind,run_id) DO UPDATE SET "
                "stop_open=excluded.stop_open,stop_exit_at=excluded.stop_exit_at "
                "WHERE (stop_obligations.stop_open,stop_obligations.stop_exit_at) IS NOT "
                "(excluded.stop_open,excluded.stop_exit_at)",
                projection.stop_obligations,
            )
        if (
            runs_changed
            or removed_members
            or added_members
            or db.execute("SELECT 1 FROM stop_dirty_runs WHERE run_id=?", (run_id,)).fetchone() is not None
        ):
            self._acknowledge_stop_dirty_run(db, run_id, max_rev=self._stop_dirty_seq(db))
        self._write_skill_reference_fingerprint(db, run_id, projection.skill_digest)
        if any(row[1] == "status" and row[0] in SUBAGENT_ENDED_STATUSES for row in previous_members):
            previous_members = set()
        if projection.current_membership != previous_members:
            self._ensure_membership_revision(db)
            db.execute("UPDATE meta SET value=value+1 WHERE key='current_membership_revision'")
        db.execute("INSERT INTO run_lookup VALUES (?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                   "parent_id=excluded.parent_id,cover_open=excluded.cover_open "
                   "WHERE (run_lookup.parent_id,run_lookup.cover_open) IS NOT "
                   "(excluded.parent_id,excluded.cover_open)", projection.lookup)
        if projection.system_name is None:
            db.execute("DELETE FROM system_names WHERE run_id=?", (run_id,))
        else:
            db.execute(
                "INSERT INTO system_names VALUES (?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "parent_id=excluded.parent_id,depth=excluded.depth,ordinal=excluded.ordinal "
                "WHERE (system_names.parent_id,system_names.depth,system_names.ordinal) IS NOT "
                "(excluded.parent_id,excluded.depth,excluded.ordinal)",
                projection.system_name,
            )
        # 主键顺序为 (kind, run_id)。只按 run_id 删除会在每次创建时扫描所有复用合同。
        removed_kinds = {"work", "repair", "idempotency"}.difference(row[0] for row in projection.reusable)
        if removed_kinds:
            placeholders = ",".join("?" for _ in removed_kinds)
            db.execute(f"DELETE FROM reusable WHERE kind IN ({placeholders}) AND run_id=?", (*removed_kinds, run_id))
        if projection.reusable:
            db.executemany(
                "INSERT INTO reusable VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,run_id) DO UPDATE SET "
                "identity=excluded.identity,parent_id=excluded.parent_id,root_id=excluded.root_id,"
                "role=excluded.role,write_roots=excluded.write_roots,display_identity=excluded.display_identity,"
                "updated=excluded.updated "
                "WHERE (reusable.identity,reusable.parent_id,reusable.root_id,reusable.role,"
                "reusable.write_roots,reusable.display_identity,reusable.updated) IS NOT "
                "(excluded.identity,excluded.parent_id,excluded.root_id,excluded.role,"
                "excluded.write_roots,excluded.display_identity,excluded.updated)",
                projection.reusable,
            )
        db.execute("DELETE FROM pending_commits WHERE run_id=?", (run_id,))
        prev_is_active = previous_active is not None and previous_active[0] == 1
        if (prev_is_active and active == 0) or (not prev_is_active and active == 1):
            self._record_capacity_change(db, run_id)
        if before is not None and before != self._creation_basis(db, run_id):
            db.run_creation_basis_changed = True

    @staticmethod
    def _record_capacity_change(db, run_id):
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            row = db.execute("SELECT active FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            row_tuple = tuple(row) if row is not None else None
            active_val = row_tuple[0] if row_tuple is not None else None
            db.execute("INSERT OR IGNORE INTO run_meta(root_key,key,value) VALUES (?,'capacity_version_seq',1)", (rk,))
            db.execute("UPDATE run_meta SET value=value+1 WHERE root_key=? AND key='capacity_version_seq'", (rk,))
            version = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='capacity_version_seq'", (rk,)).fetchone()[0]
            db.execute(
                "INSERT INTO run_capacity_outbox(root_key,run_id,version,active) VALUES (?,?,?,?) "
                "ON CONFLICT(root_key,run_id) DO UPDATE SET version=excluded.version, active=excluded.active",
                (rk, run_id, version, active_val),
            )
            db.owner_capacity_changes[run_id] = row_tuple
            versions = getattr(db, "owner_capacity_versions", None)
            if isinstance(versions, dict):
                versions[run_id] = version
            return
        row = db.execute("SELECT active FROM runs WHERE run_id=?", (run_id,)).fetchone()
        active_val = row[0] if row is not None else None
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES ('capacity_version_seq', 1)")
        db.execute("UPDATE meta SET value=value+1 WHERE key='capacity_version_seq'")
        version = db.execute("SELECT value FROM meta WHERE key='capacity_version_seq'").fetchone()[0]
        db.execute(
            "INSERT INTO capacity_outbox(run_id, version, active) VALUES (?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET version=excluded.version, active=excluded.active",
            (run_id, version, active_val),
        )
        db.owner_capacity_changes[run_id] = row
        versions = getattr(db, "owner_capacity_versions", None)
        if isinstance(versions, dict):
            versions[run_id] = version

    def has_pending_capacity_outbox(self) -> bool:
        if self.is_lazy_empty():
            return False
        try:
            with self.committed() as db:
                db.execute("BEGIN")
                if getattr(db, "uses_runtime_db", False):
                    return db.execute(
                        "SELECT 1 FROM run_capacity_outbox WHERE root_key=? LIMIT 1", (db.root_key,),
                    ).fetchone() is not None
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='capacity_outbox'",
                ).fetchone() is None:
                    return False
                return db.execute("SELECT 1 FROM capacity_outbox LIMIT 1").fetchone() is not None
        except SubagentRunIndexUnavailable:
            return False

    def _ack_capacity_outbox(self, confirmed: Mapping[str, int]) -> None:
        if not confirmed or self.read_only or type(self).filename != SubagentRunIndex.filename:
            return
        try:
            with self.connect(write=True) as db:
                if getattr(db, "uses_runtime_db", False):
                    rk = db.root_key
                    db.executemany(
                        "DELETE FROM run_capacity_outbox WHERE root_key=? AND run_id=? AND version<=?",
                        [(rk, rid, ver) for rid, ver in confirmed.items()],
                    )
                    return
                db.executemany(
                    "DELETE FROM capacity_outbox WHERE run_id=? AND version<=?",
                    confirmed.items(),
                )
        except (OSError, sqlite3.Error, BlockingIOError, RuntimeError, SubagentRunIndexUnavailable) as exc:
            logger.warning("subagent capacity outbox ack deferred: %s", type(exc).__name__)

    @staticmethod
    def _creation_basis(db, run_id):
        # 只点查影响容量、父系/护栏、编号或复用选择的标量；纯 updated 时间更新不增加容量。
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            r1 = db.execute("SELECT active,audit_epoch,pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            r2 = db.execute("SELECT parent_id,cover_open FROM run_lookup WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            r3 = db.execute("SELECT parent_id,depth,ordinal FROM run_system_names WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            return (
                tuple(r1) if r1 is not None else None,
                tuple(r2) if r2 is not None else None,
                tuple(r3) if r3 is not None else None,
                tuple(tuple(r) for r in db.execute(
                    "SELECT kind,identity,parent_id,root_id,role,write_roots,display_identity,updated "
                    "FROM run_reusable WHERE root_key=? AND kind IN ('work','repair','idempotency') "
                    "AND run_id=? ORDER BY kind", (rk, run_id),
                )),
                tuple(tuple(r) for r in db.execute(
                    "SELECT kind,scope_id FROM run_membership WHERE root_key=? AND run_id=? "
                    "AND kind IN ('lineage','request') ORDER BY kind,scope_id", (rk, run_id),
                )),
            )
        return (
            db.execute("SELECT active,audit_epoch,pending FROM runs WHERE run_id=?", (run_id,)).fetchone(),
            db.execute("SELECT parent_id,cover_open FROM run_lookup WHERE run_id=?", (run_id,)).fetchone(),
            db.execute("SELECT parent_id,depth,ordinal FROM system_names WHERE run_id=?", (run_id,)).fetchone(),
            tuple(db.execute("SELECT kind,identity,parent_id,root_id,role,write_roots,display_identity,updated "
                             "FROM reusable WHERE kind IN ('work','repair','idempotency') AND run_id=? ORDER BY kind",
                             (run_id,))),
            tuple(db.execute("SELECT kind,scope_id FROM membership WHERE run_id=? AND kind IN ('lineage','request') "
                             "ORDER BY kind,scope_id", (run_id,))),
        )

    # LLM: 生产 prepare/init 接线负责调度维护；当前读只核覆盖，不同步库存或列表回退。
    # 函数用途: 阻止部分迁移或中断提交被当作健康容量。
    def _require_coverage(self, db) -> None:
        if getattr(db, "uses_runtime_db", False):
            row = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='complete'", (db.root_key,)).fetchone()
            if (tuple(row) if row is not None else None) != (1,):
                raise SubagentRunIndexUnavailable("subagent run index coverage is partial")
            return
        comp_row = db.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
        if comp_row is None or comp_row[0] != 1:
            raise SubagentRunIndexUnavailable("subagent run index coverage is partial")

    def _require_complete(self, db) -> None:
        self._require_coverage(db)
        if getattr(db, "uses_runtime_db", False):
            if db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND pending=1 LIMIT 1", (db.root_key,)).fetchone():
                raise SubagentRunIndexUnavailable("subagent run index has pending canonical commits")
            return
        if db.execute("SELECT 1 FROM runs WHERE pending=1 LIMIT 1").fetchone():
            raise SubagentRunIndexUnavailable("subagent run index has pending canonical commits")

    # 没有宿主 scope 的旧 pending 保持未知。有证明的 pending 只阻断已提交和待提交的原作用域。
    _PENDING_SCOPE_UNKNOWN = (
        "COALESCE(json_type(p.recovery,'$.scope.parent_id'),'')!='text' OR "
        "COALESCE(json_type(p.recovery,'$.scope.lineage_ids'),'')!='array' OR "
        "COALESCE(json_type(p.recovery,'$.scope.request_key'),'')!='text'"
    )

    def _scoped_pending_ids(self, db, scope_ids, request_key, *, limit_one=False, active_only=False):
        scopes = sorted(scope_ids)
        placeholders = ",".join("?" for _ in scopes)
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            sql = (
                "SELECT r.run_id FROM run_runs r INDEXED BY idx_run_runs_pending "
                "LEFT JOIN run_pending_commits p ON p.root_key=r.root_key AND p.run_id=r.run_id "
                "WHERE r.root_key=? AND r.pending=1 AND ("
                f"{self._PENDING_SCOPE_UNKNOWN} OR EXISTS (SELECT 1 FROM run_membership m WHERE m.root_key=r.root_key AND m.run_id=r.run_id "
                f"AND ((m.kind='lineage' AND m.scope_id IN ({placeholders})) OR (m.kind='request' AND m.scope_id=?))) "
                f"OR EXISTS (SELECT 1 FROM json_each(p.recovery,'$.scope.lineage_ids') x WHERE x.value IN ({placeholders})) "
                "OR (?!='' AND json_extract(p.recovery,'$.scope.request_key')=?))"
            )
            if active_only:
                sql += " AND r.active=1"
            if limit_one:
                sql += " LIMIT 1"
            return db.execute(sql, [rk, *scopes, request_key, *scopes, request_key, request_key])
        sql = (
            "SELECT r.run_id FROM runs r INDEXED BY runs_pending "
            "LEFT JOIN pending_commits p ON p.run_id=r.run_id WHERE r.pending=1 AND ("
            f"{self._PENDING_SCOPE_UNKNOWN} OR EXISTS (SELECT 1 FROM membership m WHERE m.run_id=r.run_id "
            f"AND ((m.kind='lineage' AND m.scope_id IN ({placeholders})) OR (m.kind='request' AND m.scope_id=?))) "
            f"OR EXISTS (SELECT 1 FROM json_each(p.recovery,'$.scope.lineage_ids') x WHERE x.value IN ({placeholders})) "
            "OR (?!='' AND json_extract(p.recovery,'$.scope.request_key')=?))"
        )
        if active_only:
            sql += " AND r.active=1"
        if limit_one:
            sql += " LIMIT 1"
        return db.execute(sql, [*scopes, request_key, *scopes, request_key, request_key])

    def _require_scope_complete(self, db, scope_ids, request_key) -> None:
        self._require_coverage(db)
        if self._scoped_pending_ids(db, scope_ids, request_key, limit_one=True).fetchone():
            raise SubagentRunIndexUnavailable("subagent run index has pending canonical commits in requested scope",
                                              pending_canonical_commit=True)

    def _require_scopes_complete(self, db, normalized) -> None:
        self._require_coverage(db)
        if getattr(db, "uses_runtime_db", False):
            if db.execute("SELECT 1 FROM run_runs INDEXED BY idx_run_runs_pending WHERE root_key=? AND pending=1 LIMIT 1", (db.root_key,)).fetchone() is None:
                return
        elif db.execute("SELECT 1 FROM runs INDEXED BY runs_pending WHERE pending=1 LIMIT 1").fetchone() is None:
            return
        for _root_key, scope_ids, request_key, _epoch in normalized:
            if self._scoped_pending_ids(db, scope_ids, request_key, limit_one=True).fetchone():
                raise SubagentRunIndexUnavailable(
                    "subagent run index has pending canonical commits in requested scope",
                    pending_canonical_commit=True,
                )

    def _require_parent_complete(self, db, parent_id) -> None:
        self._require_coverage(db)
        if getattr(db, "uses_runtime_db", False):
            rk = db.root_key
            if db.execute(
                "SELECT r.run_id FROM run_runs r INDEXED BY idx_run_runs_pending "
                "LEFT JOIN run_pending_commits p ON p.root_key=r.root_key AND p.run_id=r.run_id "
                "WHERE r.root_key=? AND r.pending=1 AND ("
                f"{self._PENDING_SCOPE_UNKNOWN} OR json_extract(p.recovery,'$.scope.parent_id')=? "
                "OR EXISTS (SELECT 1 FROM run_lookup l WHERE l.root_key=r.root_key AND l.run_id=r.run_id AND l.parent_id=?)) LIMIT 1",
                (rk, parent_id, parent_id),
            ).fetchone():
                raise SubagentRunIndexUnavailable("subagent run index has pending canonical commits for requested parent",
                                                  pending_canonical_commit=True)
            return
        if db.execute(
            "SELECT r.run_id FROM runs r INDEXED BY runs_pending "
            "LEFT JOIN pending_commits p ON p.run_id=r.run_id WHERE r.pending=1 AND ("
            f"{self._PENDING_SCOPE_UNKNOWN} OR json_extract(p.recovery,'$.scope.parent_id')=? "
            "OR EXISTS (SELECT 1 FROM run_lookup l WHERE l.run_id=r.run_id AND l.parent_id=?)) LIMIT 1",
            (parent_id, parent_id),
        ).fetchone():
            raise SubagentRunIndexUnavailable("subagent run index has pending canonical commits for requested parent",
                                              pending_canonical_commit=True)

    def readiness(self) -> dict[str, object]:
        """热准入只核固定元数据和 pending 存在性，不统计历史 backfill 库存。"""
        if self.is_lazy_empty():
            return {"complete": True, "pending": False}
        with self.committed() as db:
            if getattr(db, "uses_runtime_db", False):
                rk = db.root_key
                complete = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='complete'", (rk,)).fetchone()
                pending = db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND pending=1 LIMIT 1", (rk,)).fetchone()
                return {"complete": (tuple(complete) if complete is not None else None) == (1,), "pending": bool(pending)}
            complete = db.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
            pending = db.execute("SELECT 1 FROM runs WHERE pending=1 LIMIT 1").fetchone()
            return {"complete": complete is not None and complete[0] == 1, "pending": bool(pending)}

    def stop_readiness(self) -> dict[str, bool]:
        """核对基础覆盖、未结提交与停止未结责任索引的就绪状态，不改变 readiness() 原字段集。"""
        if self.is_lazy_empty():
            return {"complete": True, "pending": False, "stop_ready": True}
        with self.committed() as db:
            db.execute("BEGIN")
            if getattr(db, "uses_runtime_db", False):
                rk = db.root_key
                complete = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='complete'", (rk,)).fetchone()
                pending = db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND pending=1 LIMIT 1", (rk,)).fetchone()
                stop_ready = self._is_stop_index_ready(db)
                return {
                    "complete": (tuple(complete) if complete is not None else None) == (1,),
                    "pending": bool(pending),
                    "stop_ready": stop_ready,
                }
            complete = db.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
            pending = db.execute("SELECT 1 FROM runs WHERE pending=1 LIMIT 1").fetchone()
            stop_ready = self._is_stop_index_ready(db)
            return {
                "complete": complete is not None and complete[0] == 1,
                "pending": bool(pending),
                "stop_ready": stop_ready,
            }

    # LLM: 同一连接读取覆盖状态，不为观察触发迁移；pending 只提供数量不打印任务正文。
    # 函数用途: 返回显式迁移覆盖及未结提交事实。
    def coverage(self) -> dict[str, object]:
        if self.is_lazy_empty():
            return {"complete": True, "offset": 0, "pending": 0, "inventory_ready": True, "remaining": 0, "skipped": 0}
        with self.committed() as db:
            if getattr(db, "uses_runtime_db", False):
                rk = db.root_key
                meta = dict(db.execute("SELECT key,value FROM run_meta WHERE root_key=?", (rk,)))
                pending = db.execute("SELECT count(*) FROM run_runs WHERE root_key=? AND pending=1", (rk,)).fetchone()[0]
                remaining = db.execute("SELECT count(*) FROM run_inventory WHERE root_key=? AND done=0", (rk,)).fetchone()[0]
                skipped = db.execute("SELECT count(*) FROM run_inventory WHERE root_key=? AND done=1 AND error_type!=''", (rk,)).fetchone()[0]
            else:
                meta = dict(db.execute("SELECT key,value FROM meta"))
                pending = db.execute("SELECT count(*) FROM runs WHERE pending=1").fetchone()[0]
                remaining = db.execute("SELECT count(*) FROM inventory WHERE done=0").fetchone()[0]
                skipped = db.execute("SELECT count(*) FROM inventory WHERE done=1 AND error_type!=''").fetchone()[0]
        return {"complete": meta["complete"] == 1, "offset": meta["offset"], "pending": pending,
                "inventory_ready": meta["inventory_ready"] == 1, "remaining": remaining, "skipped": skipped}

    # LLM: 参数全来自宿主结构化身份；UNION 消除多个谱系键命中的同一 run。
    # 函数用途: 生成同时供请求列表与容量计数使用的唯一谱系选择器。
    def _selection(self, scope_ids, request_key, epoch, columns="r.run_id", *, uses_runtime_db: bool = False):
        scopes = sorted(scope_ids)
        placeholders = ",".join("?" for _ in scopes)
        if uses_runtime_db:
            rk = self.root_key
            sql = (f"SELECT {columns} FROM run_runs r JOIN (SELECT run_id FROM run_membership WHERE root_key=? AND kind='lineage' "
                   f"AND scope_id IN ({placeholders}) UNION SELECT run_id FROM run_membership "
                   "WHERE root_key=? AND kind='request' AND scope_id=?) m ON m.run_id=r.run_id WHERE r.root_key=?")
            params = [rk, *scopes, rk, request_key, rk]
            if epoch is not None:
                sql += " AND r.audit_epoch=?"
                params.append(epoch)
            return sql, params
        sql = (f"SELECT {columns} FROM runs r JOIN (SELECT run_id FROM membership WHERE kind='lineage' "
               f"AND scope_id IN ({placeholders}) UNION SELECT run_id FROM membership "
               "WHERE kind='request' AND scope_id=?) m ON m.run_id=r.run_id")
        params = [*scopes, request_key]
        if epoch is not None:
            sql += " WHERE r.audit_epoch=?"
            params.append(epoch)
        return sql, params

    # LLM: 容量从活跃索引出发，对每个活跃 run 点查成员关系；不能先 UNION 同请求的全部终态历史。
    #   未结提交不再整库拒绝：新建占位已按 active=1 计入总数，归属未知的新 run 另计入本树，容量只会高估。
    # 函数用途: 在一个读事务中返回 owner 与当前请求树的活跃数量。
    def active_counts(self, scope_ids=(), request_key="", epoch=None) -> tuple[int, int]:
        if self.is_lazy_empty():
            return 0, 0
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_coverage(db)
            if getattr(db, "uses_runtime_db", False):
                rk = db.root_key
                total = db.execute("SELECT count(*) FROM run_runs WHERE root_key=? AND active=1", (rk,)).fetchone()[0]
                if not scope_ids:
                    return total, 0
                scopes = sorted(scope_ids)
                placeholders = ",".join("?" for _ in scopes)
                sql = ("SELECT count(*) FROM run_runs r INDEXED BY idx_run_runs_active WHERE r.root_key=? AND r.active=1 AND r.pending=0 AND EXISTS "
                       "(SELECT 1 FROM run_membership m WHERE m.root_key=r.root_key AND m.run_id=r.run_id AND "
                       f"((m.kind='lineage' AND m.scope_id IN ({placeholders})) "
                       "OR (m.kind='request' AND m.scope_id=?)))")
                params = [rk, *scopes, request_key]
                if epoch is not None:
                    sql += " AND r.audit_epoch=?"
                    params.append(epoch)
                selected = db.execute(sql, params).fetchone()[0]
                pending = sum(1 for _ in self._scoped_pending_ids(db, scope_ids, request_key, active_only=True))
                return total, selected + pending
            total = db.execute("SELECT count(*) FROM runs WHERE active=1").fetchone()[0]
            if not scope_ids:
                return total, 0
            scopes = sorted(scope_ids)
            placeholders = ",".join("?" for _ in scopes)
            sql = ("SELECT count(*) FROM runs r INDEXED BY runs_active WHERE r.active=1 AND r.pending=0 AND EXISTS "
                   "(SELECT 1 FROM membership m WHERE m.run_id=r.run_id AND "
                   f"((m.kind='lineage' AND m.scope_id IN ({placeholders})) "
                   "OR (m.kind='request' AND m.scope_id=?)))")
            params = [*scopes, request_key]
            if epoch is not None:
                sql += " AND r.audit_epoch=?"
                params.append(epoch)
            selected = db.execute(sql, params).fetchone()[0]
            pending = sum(1 for _ in self._scoped_pending_ids(db, scope_ids, request_key, active_only=True))
            return total, selected + pending

    def root_status_candidates(self, roots: tuple[str, ...], *, limit: int) -> list[tuple[str, str]]:
        """用已提交的活跃集及 BLOCKED 查找待核验成员，保留每个 root 的计数语义。"""
        if not roots:
            return []
        if limit < 1:
            raise ValueError("后台子代理状态查询的行数上限必须为正")
        if self.is_lazy_empty():
            return []
        placeholders = ",".join("?" for _ in roots)
        remaining = _STATUS_SQL_MAX_CALLBACK_COUNT

        def interrupt() -> int:
            nonlocal remaining
            remaining -= 1
            return int(remaining <= 0)

        with self.committed() as db:
            db.set_progress_handler(interrupt, _STATUS_SQL_PROGRESS_OP_COUNT)
            try:
                db.execute("BEGIN")
                self._require_coverage(db)
                pending = self._scoped_pending_ids(db, roots, "", limit_one=True).fetchone()
                if pending:
                    raise SubagentStatusCoverageUnavailable("PENDING")
                if getattr(db, "uses_runtime_db", False):
                    rk = db.root_key
                    match_lineage = (
                        " CROSS JOIN run_membership l INDEXED BY idx_run_membership_run ON l.root_key=r.root_key AND l.run_id=r.run_id "
                        f"WHERE r.root_key=? AND l.kind='lineage' AND l.scope_id IN ({placeholders}) AND r.pending=0"
                    )
                    sql = (
                        "SELECT l.scope_id,r.run_id FROM run_runs r INDEXED BY idx_run_runs_active"
                        + match_lineage + " AND r.active=1 UNION ALL "
                        "SELECT l.scope_id,r.run_id FROM run_membership s CROSS JOIN run_runs r ON r.root_key=s.root_key AND r.run_id=s.run_id"
                        + match_lineage + " AND s.root_key=? AND s.scope_id=? AND s.kind='status' AND r.active=0 LIMIT ?"
                    )
                    rows = [tuple(r) for r in db.execute(sql, (rk, *roots, rk, *roots, rk, TaskStatus.BLOCKED.value, limit + 1)).fetchall()]
                else:
                    match_lineage = (
                        " CROSS JOIN membership l INDEXED BY membership_run ON l.run_id=r.run_id "
                        f"WHERE l.kind='lineage' AND l.scope_id IN ({placeholders}) AND r.pending=0"
                    )
                    sql = (
                        "SELECT l.scope_id,r.run_id FROM runs r INDEXED BY runs_active"
                        + match_lineage + " AND r.active=1 UNION ALL "
                        "SELECT l.scope_id,r.run_id FROM membership s CROSS JOIN runs r ON r.run_id=s.run_id"
                        + match_lineage + " AND s.scope_id=? AND s.kind='status' AND r.active=0 LIMIT ?"
                    )
                    rows = db.execute(sql, (*roots, *roots, TaskStatus.BLOCKED.value, limit + 1)).fetchall()
            except OperationalError as exc:
                if remaining <= 0 and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                    raise SubagentStatusCoverageUnavailable("QUERY_BUDGET") from exc
                raise
            finally:
                db.set_progress_handler(None, 0)
        if len(rows) > limit:
            raise SubagentStatusCoverageUnavailable("PAGE_LIMIT")
        return rows

    def scoped_activity_ids(self, scope_ids, request_key: str, *, recent_limit: int) -> tuple[list[str], bool]:
        """同一读事务按谱系取活跃集，并从已确认退出索引读取有限近期样本。"""
        scopes = sorted({text_value(value) for value in scope_ids if text_value(value)})
        if not scopes:
            return [], True
        if recent_limit < 1:
            raise ValueError("recent_limit must be positive")
        if self.is_lazy_empty():
            return [], True
        placeholders = ",".join("?" for _ in scopes)
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_coverage(db)
            is_rt = getattr(db, "uses_runtime_db", False)
            if is_rt:
                rk = db.root_key
                active = [row[0] for row in db.execute(
                    "SELECT r.run_id FROM run_runs r INDEXED BY idx_run_runs_active WHERE r.root_key=? AND r.active=1 AND r.pending=0 AND EXISTS "
                    "(SELECT 1 FROM run_membership m WHERE m.root_key=r.root_key AND m.run_id=r.run_id AND "
                    f"((m.kind='lineage' AND m.scope_id IN ({placeholders})) OR (m.kind='request' AND m.scope_id=?)))",
                    [rk, *scopes, request_key],
                )]
            else:
                active = [row[0] for row in db.execute(
                    "SELECT r.run_id FROM runs r INDEXED BY runs_active WHERE r.active=1 AND r.pending=0 AND EXISTS "
                    "(SELECT 1 FROM membership m WHERE m.run_id=r.run_id AND "
                    f"((m.kind='lineage' AND m.scope_id IN ({placeholders})) OR (m.kind='request' AND m.scope_id=?)))",
                    [*scopes, request_key],
                )]
            if not self._is_stop_index_ready(db):
                return active, False
            recent: dict[str, float] = {}
            bounded = False
            keys = [(scope_id, "lineage") for scope_id in scopes]
            if request_key:
                keys.append((request_key, "request"))
            for scope_id, kind in keys:
                if is_rt:
                    rows = db.execute(
                        "SELECT s.run_id,s.stop_exit_at FROM run_stop_obligations s INDEXED BY idx_run_stop_obligations_exit "
                        "JOIN run_runs r ON r.root_key=s.root_key AND r.run_id=s.run_id WHERE s.root_key=? AND s.scope_id=? AND s.kind=? "
                        "AND s.stop_open=0 AND s.stop_exit_at>0 AND r.pending=0 "
                        "ORDER BY s.stop_exit_at DESC,s.run_id LIMIT ?", (db.root_key, scope_id, kind, recent_limit + 1),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT s.run_id,s.stop_exit_at FROM stop_obligations s INDEXED BY stop_obligations_exit "
                        "JOIN runs r ON r.run_id=s.run_id WHERE s.scope_id=? AND s.kind=? "
                        "AND s.stop_open=0 AND s.stop_exit_at>0 AND r.pending=0 "
                        "ORDER BY s.stop_exit_at DESC,s.run_id LIMIT ?", (scope_id, kind, recent_limit + 1),
                    ).fetchall()
                bounded |= len(rows) > recent_limit
                for run_id, exited in rows[:recent_limit]:
                    recent[run_id] = max(exited, recent.get(run_id, 0.0))
            pending = self._scoped_pending_ids(db, scopes, request_key, limit_one=True).fetchone() is not None
        recent_ids = sorted(recent, key=lambda run_id: (-recent[run_id], run_id))[:recent_limit]
        return list(dict.fromkeys([*active, *recent_ids])), not pending and not bounded and len(recent) <= recent_limit

    # LLM: 历史仅选精确 id；调用方仍逐 id 读 canonical 并应用原末次身份校验。
    # 函数用途: 返回指定请求或根任务的候选 id，不枚举其它树的历史。
    def request_ids(self, scope_ids, request_key, epoch, *, limit=None) -> list[str]:
        if self.is_lazy_empty():
            return []
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_scope_complete(db, scope_ids, request_key)
            is_rt = getattr(db, "uses_runtime_db", False)
            if limit is not None:
                # 停止只需有界的成员集；沿原成员主键流读，在读取规范正文之前检测超额。
                ids = set()
                keys = [(scope, "lineage") for scope in sorted(scope_ids)] + [(request_key, "request")]
                for scope, kind in keys:
                    if is_rt:
                        query = ("SELECT m.run_id FROM run_membership m JOIN run_runs r ON r.root_key=m.root_key AND r.run_id=m.run_id "
                                 "WHERE m.root_key=? AND m.scope_id=? AND m.kind=?")
                        args = [db.root_key, scope, kind]
                    else:
                        query = ("SELECT m.run_id FROM membership m JOIN runs r ON r.run_id=m.run_id "
                                 "WHERE m.scope_id=? AND m.kind=?")
                        args = [scope, kind]
                    if epoch is not None:
                        query += " AND r.audit_epoch=?"
                        args.append(epoch)
                    for (run_id,) in db.execute(query, args):
                        ids.add(run_id)
                        if len(ids) > limit:
                            raise SubagentRunIndexUnavailable("停止范围内的子代理记录超过冻结清单上限")
                return sorted(ids)
            sql, params = self._selection(scope_ids, request_key, epoch, uses_runtime_db=is_rt)
            return [row[0] for row in db.execute(sql + " ORDER BY r.updated DESC,r.run_id", params)]

    # LLM: 2.1 只读选择：覆盖不全仍拒绝；同一读事务返回本作用域已提交 id 与未结 id（含尚无成员行、归属未知的新 run），
    #   未结 id 由调用方按 pending 报告，不当作缺失或已发表，也不在读路径上等恢复。
    # 函数用途: 返回指定请求或根任务的已提交候选 id 及未结 id。
    def request_ids_with_pending(self, scope_ids, request_key, epoch) -> tuple[list[str], list[str]]:
        if self.is_lazy_empty():
            return [], []
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_coverage(db)
            is_rt = getattr(db, "uses_runtime_db", False)
            sql, params = self._selection(scope_ids, request_key, epoch, columns="r.run_id,r.pending", uses_runtime_db=is_rt)
            committed, pending = [], []
            for run_id, is_pending in db.execute(sql + " ORDER BY r.updated DESC,r.run_id", params):
                (pending if is_pending else committed).append(run_id)
            pending.extend(row[0] for row in self._scoped_pending_ids(db, scope_ids, request_key))
            return committed, sorted(set(pending))

    def stop_candidate_ids(
        self,
        selections,
        *,
        window: tuple[float, float] | None = None,
        limit: int | None = None,
        extra_run_ids: Iterable[str] = (),
        already_counted: Iterable[str] = (),
        fail_on_overflow: bool = True,
        deadline: float | None = None,
    ) -> StopCandidateSelection:
        """按未结执行责任与冻结窗相交批查全部停止根；唯一身份只计数一次，杜绝 O(根数×宿主活跃数) 重扫。"""
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("stop candidate limit must be a non-negative integer")
        normalized = _normalize_stop_selections(selections)
        if not normalized:
            return StopCandidateSelection(by_root={}, unique_run_ids=(), complete=True)
        excluded = frozenset(text_value(item) for item in already_counted if text_value(item))
        extras_set = frozenset(text_value(item) for item in extra_run_ids if text_value(item))
        window_start = None
        if window is not None:
            window_start = float(window[0])
            if not math.isfinite(window_start):
                raise ValueError("stop candidate window start must be finite")
        if self.is_lazy_empty():
            return StopCandidateSelection(
                by_root={root_key: () for root_key, _, _, _ in normalized},
                unique_run_ids=(),
                complete=True,
            )
        lineage_to_roots, request_to_roots = _stop_scope_root_maps(normalized)
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_coverage(db)
            if not self._is_stop_index_ready(db):
                raise SubagentRunIndexUnavailable(
                    "subagent stop obligation index backfill is pending",
                    stop_backfill_pending=True,
                )
            self._require_scopes_complete(db, normalized)

            unique_ids: set[str] = set()
            counted_new: set[str] = set()
            by_root: dict[str, set[str]] = {root_key: set() for root_key, _, _, _ in normalized}
            overflowed = False
            is_rt = getattr(db, "uses_runtime_db", False)

            def note(root_key: str, run_id: str) -> bool:
                by_root[root_key].add(run_id)
                unique_ids.add(run_id)
                if run_id not in excluded:
                    counted_new.add(run_id)
                    if limit is not None and len(counted_new) > limit:
                        return True
                return False

            def query_obligations(kind: str, scope_map: dict[str, list[tuple[str, int | None]]], *, exit_start: float | None) -> bool:
                if not scope_map:
                    return False
                for scope_chunk in _chunked_values(sorted(scope_map), 400):
                    marks = ",".join("?" for _ in scope_chunk)
                    if is_rt:
                        if exit_start is None:
                            sql = (
                                "SELECT s.scope_id, s.run_id, r.audit_epoch "
                                "FROM run_stop_obligations s INDEXED BY idx_run_stop_obligations_open "
                                "JOIN run_runs r ON r.root_key=s.root_key AND r.run_id=s.run_id "
                                f"WHERE s.root_key=? AND s.scope_id IN ({marks}) AND s.kind=? AND s.stop_open=1"
                            )
                            args: list[object] = [db.root_key, *scope_chunk, kind]
                        else:
                            sql = (
                                "SELECT s.scope_id, s.run_id, r.audit_epoch "
                                "FROM run_stop_obligations s INDEXED BY idx_run_stop_obligations_exit "
                                "JOIN run_runs r ON r.root_key=s.root_key AND r.run_id=s.run_id "
                                f"WHERE s.root_key=? AND s.scope_id IN ({marks}) AND s.kind=? AND s.stop_open=0 "
                                "AND s.stop_exit_at>0 AND s.stop_exit_at>=?"
                            )
                            args = [db.root_key, *scope_chunk, kind, exit_start]
                    elif exit_start is None:
                        sql = (
                            "SELECT s.scope_id, s.run_id, r.audit_epoch "
                            "FROM stop_obligations s INDEXED BY stop_obligations_open "
                            "JOIN runs r ON r.run_id=s.run_id "
                            f"WHERE s.scope_id IN ({marks}) AND s.kind=? AND s.stop_open=1"
                        )
                        args = [*scope_chunk, kind]
                    else:
                        sql = (
                            "SELECT s.scope_id, s.run_id, r.audit_epoch "
                            "FROM stop_obligations s INDEXED BY stop_obligations_exit "
                            "JOIN runs r ON r.run_id=s.run_id "
                            f"WHERE s.scope_id IN ({marks}) AND s.kind=? AND s.stop_open=0 "
                            "AND s.stop_exit_at>0 AND s.stop_exit_at>=?"
                        )
                        args = [*scope_chunk, kind, exit_start]
                    for scope_id, run_id, run_epoch in db.execute(sql, args):
                        for root_key, epoch in scope_map.get(scope_id, ()):
                            if epoch is None or run_epoch == epoch:
                                if note(root_key, run_id):
                                    return True
                return False

            overflowed = (
                query_obligations("lineage", lineage_to_roots, exit_start=None)
                or query_obligations("request", request_to_roots, exit_start=None)
            )
            if not overflowed and window_start is not None:
                overflowed = (
                    query_obligations("lineage", lineage_to_roots, exit_start=window_start)
                    or query_obligations("request", request_to_roots, exit_start=window_start)
                )

            extra_matches: dict[str, set[str]] | None = None
            if not overflowed and extras_set:
                extra_matches = _resolve_extra_run_ids_in_tx(
                    db, lineage_to_roots, request_to_roots, extras_set, deadline=deadline,
                )
                for root_key, matched_ids in extra_matches.items():
                    for run_id in sorted(matched_ids):
                        if note(root_key, run_id):
                            overflowed = True
                            break
                    if overflowed:
                        break

            if overflowed:
                if fail_on_overflow:
                    raise SubagentRunIndexUnavailable("停止范围内的未结子代理记录超过冻结清单上限")
                if extra_matches is None and extras_set:
                    extra_matches = _resolve_extra_run_ids_in_tx(
                        db, lineage_to_roots, request_to_roots, extras_set, deadline=deadline,
                    )
                return _select_sorted_root_prefix(
                    db,
                    normalized,
                    window_start=window_start,
                    limit=limit if limit is not None else 0,
                    excluded=excluded,
                    extra_matches=extra_matches or {},
                )

        return StopCandidateSelection(
            by_root={root_key: tuple(sorted(ids)) for root_key, ids in by_root.items()},
            unique_run_ids=tuple(sorted(unique_ids)),
            complete=True,
        )

    def recovery_ids(self, *, after: str = "", limit: int) -> tuple[list[str], str]:
        """只分页读取活跃集与结构化未结交付，终态历史不进入恢复热路。"""
        if type(limit) is not int or limit <= 0:
            raise ValueError("recovery page limit must be positive")
        if self.is_lazy_empty():
            return [], ""
        with self.committed() as db:
            db.execute("BEGIN")
            # 进行中的提交只跳过本轮，提交完成后下一轮恢复扫描再取；覆盖不完整仍拒绝。
            self._require_coverage(db)
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                rows = [row[0] for row in db.execute(
                    "SELECT run_id FROM (SELECT run_id FROM run_runs WHERE root_key=? AND active=1 AND run_id>? UNION "
                    "SELECT run_id FROM run_membership WHERE root_key=? AND scope_id='' AND kind='closeout' AND run_id>? UNION "
                    "SELECT run_id FROM run_membership WHERE root_key=? AND scope_id='' AND kind='parent_wait' AND run_id>?) "
                    "WHERE run_id NOT IN (SELECT run_id FROM run_runs WHERE root_key=? AND pending=1) "
                    "ORDER BY run_id LIMIT ?", (rk, after, rk, after, rk, after, rk, limit + 1))]
            else:
                rows = [row[0] for row in db.execute(
                    "SELECT run_id FROM (SELECT run_id FROM runs WHERE active=1 AND run_id>? UNION "
                    "SELECT run_id FROM membership WHERE scope_id='' AND kind='closeout' AND run_id>? UNION "
                    "SELECT run_id FROM membership WHERE scope_id='' AND kind='parent_wait' AND run_id>?) "
                    "WHERE run_id NOT IN (SELECT run_id FROM runs WHERE pending=1) "
                    "ORDER BY run_id LIMIT ?", (after, after, after, limit + 1))]
        return rows[:limit], rows[limit - 1] if len(rows) > limit else ""

    def recovery_page(self, *, after: str = "", limit: int, tolerate_pending: bool = True) -> CandidatePage:
        """同一读快照分页返回恢复候选及显式待提交 run_id，不因单条未结提交阻断同域健康兄弟。"""
        if type(limit) is not int or limit <= 0:
            raise ValueError("recovery page limit must be positive")
        if self.is_lazy_empty():
            return CandidatePage((), "", (), True, 1)
        with self.committed() as db:
            db.execute("BEGIN")
            if tolerate_pending:
                self._require_coverage(db)
            else:
                self._require_complete(db)
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                selectors = [
                    "SELECT run_id FROM run_runs WHERE root_key=? AND active=1 AND run_id>?",
                    "SELECT run_id FROM run_membership WHERE root_key=? AND scope_id='' AND kind='closeout' AND run_id>?",
                    "SELECT run_id FROM run_membership WHERE root_key=? AND scope_id='' AND kind='parent_wait' AND run_id>?",
                ]
                params: list[object] = [rk, after, rk, after, rk, after]
                if tolerate_pending:
                    selectors.append("SELECT run_id FROM run_runs WHERE root_key=? AND pending=1 AND run_id>?")
                    params.extend((rk, after))
                sql = " UNION ".join(selectors) + " ORDER BY run_id LIMIT ?"
                params.append(limit + 1)
                rows = list(db.execute(
                    f"WITH selected AS ({sql}) SELECT s.run_id,r.pending FROM selected s "
                    "LEFT JOIN run_runs r ON r.root_key=? AND r.run_id=s.run_id ORDER BY s.run_id", (*params, rk)))
            else:
                selectors = [
                    "SELECT run_id FROM runs WHERE active=1 AND run_id>?",
                    "SELECT run_id FROM membership WHERE scope_id='' AND kind='closeout' AND run_id>?",
                    "SELECT run_id FROM membership WHERE scope_id='' AND kind='parent_wait' AND run_id>?",
                ]
                params = [after, after, after]
                if tolerate_pending:
                    selectors.append("SELECT run_id FROM runs WHERE pending=1 AND run_id>?")
                    params.append(after)
                sql = " UNION ".join(selectors) + " ORDER BY run_id LIMIT ?"
                params.append(limit + 1)
                rows = list(db.execute(
                    f"WITH selected AS ({sql}) SELECT s.run_id,r.pending FROM selected s "
                    "LEFT JOIN runs r ON r.run_id=s.run_id ORDER BY s.run_id", params))
            generation = self._membership_revision(db)
        window = rows[:limit]
        return CandidatePage(
            run_ids=tuple(run_id for run_id, pending in window if pending == 0),
            after=window[-1][0] if len(rows) > limit else "",
            pending_ids=tuple(run_id for run_id, pending in window if pending == 1),
            complete=True,
            generation=generation,
        )

    def candidate_ids(self, *, statuses: tuple[str, ...] = (), thread_id: str = "",
                      include_unbound_thread: bool = False, include_open_capabilities: bool = False,
                      after: str = "", limit: int) -> tuple[list[str], str]:
        """状态/未结请求取并集，再按显式线程取交集；空选择绝不扩大为全历史。"""
        rk = self.root_key if getattr(self, "uses_runtime_db", False) else None
        sql, values = self._candidate_selection(statuses, thread_id, include_unbound_thread,
                                                include_open_capabilities, after, limit, root_key=rk)
        if self.is_lazy_empty():
            return [], ""
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_complete(db)
            rows = [row[0] for row in db.execute(sql, values)]
        return rows[:limit], rows[limit - 1] if len(rows) > limit else ""

    def candidate_page(self, *, statuses: tuple[str, ...] = (), thread_id: str = "",
                       include_unbound_thread: bool = False, include_open_capabilities: bool = False,
                       after: str = "", limit: int, tolerate_pending: bool = False) -> CandidatePage:
        """同一页的成员、未结提交与持久代次来自同一个 SQLite 快照。"""
        rk = self.root_key if getattr(self, "uses_runtime_db", False) else None
        sql, values = self._candidate_selection(statuses, thread_id, include_unbound_thread,
                                                include_open_capabilities, after, limit,
                                                include_unscoped_pending=tolerate_pending, root_key=rk)
        if self.is_lazy_empty():
            return CandidatePage((), "", (), True, 1)
        with self.committed() as db:
            db.execute("BEGIN")
            if tolerate_pending:
                self._require_coverage(db)
            else:
                self._require_complete(db)
            if rk is not None:
                rows = list(db.execute(
                    f"WITH selected AS ({sql}) SELECT s.run_id,r.pending FROM selected s "
                    "LEFT JOIN run_runs r ON r.root_key=? AND r.run_id=s.run_id ORDER BY s.run_id", (*values, rk)))
            else:
                rows = list(db.execute(
                    f"WITH selected AS ({sql}) SELECT s.run_id,r.pending FROM selected s "
                    "LEFT JOIN runs r ON r.run_id=s.run_id ORDER BY s.run_id", values))
            generation = self._membership_revision(db)
        window = rows[:limit]
        return CandidatePage(
            run_ids=tuple(run_id for run_id, pending in window if pending == 0),
            after=window[-1][0] if len(rows) > limit else "",
            pending_ids=tuple(run_id for run_id, pending in window if pending == 1),
            complete=True,
            generation=generation,
        )

    @staticmethod
    def _candidate_selection(statuses, thread_id, include_unbound_thread, include_open_capabilities, after, limit,
                             *, include_unscoped_pending=False, root_key=None):
        statuses = tuple(dict.fromkeys(text_value(status) for status in statuses))
        thread_id = text_value(thread_id)
        if (type(limit) is not int or limit <= 0 or any(not status for status in statuses)
                or not (statuses or include_open_capabilities or thread_id)):
            raise ValueError("current run selection and positive page limit required")
        members = [(status, "status") for status in statuses]
        if include_open_capabilities:
            members.append(("", "capability"))
        if not members:
            threads = (thread_id, "") if include_unbound_thread else (thread_id,)
            members.extend((thread, "thread") for thread in threads)
        selectors, values = [], []
        # 每个固定成员键按主键中的 run_id 续读；UNION 有序合并，不每页重新物化全部候选。
        for scope, kind in members:
            if root_key is not None:
                sql = "SELECT run_id FROM run_membership selected WHERE root_key=? AND scope_id=? AND kind=? AND run_id>?"
                values.extend((root_key, scope, kind, after))
                if thread_id:
                    threads = (thread_id, "") if include_unbound_thread else (thread_id,)
                    sql += (" AND EXISTS (SELECT 1 FROM run_membership m WHERE m.root_key=? AND m.run_id=selected.run_id "
                            "AND m.kind='thread' AND m.scope_id IN (" + ",".join("?" for _ in threads) + "))")
                    values.append(root_key)
                    values.extend(threads)
            else:
                sql = "SELECT run_id FROM membership selected WHERE scope_id=? AND kind=? AND run_id>?"
                values.extend((scope, kind, after))
                if thread_id:
                    threads = (thread_id, "") if include_unbound_thread else (thread_id,)
                    sql += (" AND EXISTS (SELECT 1 FROM membership m WHERE m.run_id=selected.run_id "
                            "AND m.kind='thread' AND m.scope_id IN (" + ",".join("?" for _ in threads) + "))")
                    values.extend(threads)
            selectors.append(sql)
        if include_unscoped_pending:
            # 首次提交尚无索引成员关系，只能报告该未决 ID，不能据此按线程或状态执行。
            if root_key is not None:
                selectors.append("SELECT r.run_id FROM run_runs r WHERE r.root_key=? AND r.pending=1 AND r.run_id>? "
                                 "AND NOT EXISTS (SELECT 1 FROM run_membership m WHERE m.root_key=? AND m.run_id=r.run_id)")
                values.extend((root_key, after, root_key))
            else:
                selectors.append("SELECT r.run_id FROM runs r WHERE r.pending=1 AND r.run_id>? "
                                 "AND NOT EXISTS (SELECT 1 FROM membership m WHERE m.run_id=r.run_id)")
                values.append(after)
        return " UNION ".join(selectors) + " ORDER BY run_id LIMIT ?", (*values, limit + 1)

    # LLM: 编号来自展示前缀而非 task.depth，含所有状态；按十进制长度排序避免 SQLite 整数溢出。
    # 函数用途: 查询同一父级指定展示深度的历史最大系统编号加一。
    def next_system_index(self, parent_id: str, depth: int) -> int:
        if self.is_lazy_empty():
            return 1
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_parent_complete(db, text_value(parent_id))
            if getattr(db, "uses_runtime_db", False):
                row = db.execute("SELECT ordinal FROM run_system_names WHERE root_key=? AND parent_id=? AND depth=? "
                                 "ORDER BY length(ordinal) DESC,ordinal DESC LIMIT 1",
                                 (self.root_key, text_value(parent_id), int(depth))).fetchone()
            else:
                row = db.execute("SELECT ordinal FROM system_names WHERE parent_id=? AND depth=? "
                                 "ORDER BY length(ordinal) DESC,ordinal DESC LIMIT 1",
                                 (text_value(parent_id), int(depth))).fetchone()
            return int(row[0]) + 1 if row else 1

    # pending 在 canonical 写前已耐久预留 ID；精确存在性必须保留它，不能因其它 run 正在提交而失败。
    # 只免去状态投影的 pending 门，未完成历史覆盖仍拒绝，且不为 miss 扫描文件或恢复写入。
    # 函数用途: 返回给定候选中已登记或预留的精确 run_id 集合，不代表 canonical 已发表或可执行。
    @staticmethod
    def _known_ids(db, candidate_ids):
        candidates = list(dict.fromkeys(text_value(item) for item in candidate_ids if text_value(item)))
        known = set()
        uses_rt = getattr(db, "uses_runtime_db", False)
        for start in range(0, len(candidates), 256):
            batch = candidates[start:start + 256]
            slots = ",".join("?" for _ in batch)
            if uses_rt:
                known.update(row[0] for row in db.execute(
                    f"SELECT run_id FROM run_runs WHERE root_key=? AND run_id IN ({slots})",
                    [db.root_key, *batch],
                ))
            else:
                known.update(row[0] for row in db.execute(f"SELECT run_id FROM runs WHERE run_id IN ({slots})", batch))
        return known

    def known_ids(self, candidate_ids) -> set[str]:
        if self.is_lazy_empty():
            return set()
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_coverage(db)
            return self._known_ids(db, candidate_ids)

    def defer_creation_root_retirement(self, task_id, thread_id, run_epoch, store_root) -> None:
        """仅在真实终态写入后保存可重建提示；提示本身不授予退役权。"""
        with self.connect(write=True) as db:
            if getattr(db, "uses_runtime_db", False):
                db.execute(
                    "INSERT INTO run_creation_root_retirement(root_key,task_id,thread_id,run_epoch,store_root,due) "
                    "VALUES (?,?,?,?,?,0) "
                    "ON CONFLICT(root_key,task_id) DO UPDATE SET thread_id=excluded.thread_id,run_epoch=excluded.run_epoch, "
                    "store_root=excluded.store_root,due=0 WHERE excluded.run_epoch > run_creation_root_retirement.run_epoch",
                    (self.root_key, task_id, thread_id, run_epoch, store_root),
                )
            else:
                db.execute("CREATE TABLE IF NOT EXISTS creation_root_retirement ("
                           "task_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_epoch INTEGER NOT NULL, "
                           "store_root TEXT NOT NULL, due REAL NOT NULL DEFAULT 0)")
                db.execute("CREATE INDEX IF NOT EXISTS creation_root_retirement_due ON creation_root_retirement(due,task_id)")
                db.execute("INSERT INTO creation_root_retirement VALUES (?,?,?,?,0) "
                           "ON CONFLICT(task_id) DO UPDATE SET thread_id=excluded.thread_id,run_epoch=excluded.run_epoch, "
                           "store_root=excluded.store_root,due=0 WHERE excluded.run_epoch > creation_root_retirement.run_epoch",
                           (task_id, thread_id, run_epoch, store_root))

    def due_creation_root_retirements(self, now, *, limit):
        if self.is_lazy_empty():
            return []
        with self.committed() as db:
            db.execute("BEGIN")
            if getattr(db, "uses_runtime_db", False):
                return [tuple(r) for r in db.execute(
                    "SELECT task_id,thread_id,run_epoch,store_root FROM run_creation_root_retirement "
                    "WHERE root_key=? AND due<=? ORDER BY due,task_id LIMIT ?",
                    (self.root_key, now, limit),
                ).fetchall()]
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='creation_root_retirement'").fetchone():
                return []
            return db.execute("SELECT task_id,thread_id,run_epoch,store_root FROM creation_root_retirement "
                              "WHERE due<=? ORDER BY due,task_id LIMIT ?", (now, limit)).fetchall()

    def settle_creation_root_retirement(self, candidate, *, next_attempt):
        with self.connect(write=True) as db:
            if getattr(db, "uses_runtime_db", False):
                match = " WHERE root_key=? AND task_id=? AND thread_id=? AND run_epoch=? AND store_root=?"
                if next_attempt is None:
                    db.execute("DELETE FROM run_creation_root_retirement" + match, (self.root_key, *candidate))
                else:
                    db.execute("UPDATE run_creation_root_retirement SET due=?" + match, (next_attempt, self.root_key, *candidate))
            else:
                match = " WHERE task_id=? AND thread_id=? AND run_epoch=? AND store_root=?"
                if next_attempt is None:
                    db.execute("DELETE FROM creation_root_retirement" + match, candidate)
                else:
                    db.execute("UPDATE creation_root_retirement SET due=?" + match, (next_attempt, *candidate))

    def unused_for_parent_closeout(self, root_id: str) -> bool:
        """Bounded committed point probes, not retirement authority. Never repair or schedule here."""
        if self.is_lazy_empty():
            return True
        with nonblocking_sqlite_checkout(), self.committed() as db:
            db.execute("BEGIN")
            self._require_complete(db)
            # Preserve root-level concurrency when any real subagent is active; a terminal
            # child or request association on this very root also needs the original per-root path.
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                if (not self._is_stop_index_ready(db)
                        or db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND active=1 LIMIT 1", (rk,)).fetchone()
                        or db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND run_id=?", (rk, root_id)).fetchone()):
                    return False
                return not db.execute("SELECT 1 FROM run_membership WHERE root_key=? AND scope_id=? "
                                      "AND kind IN ('lineage','request') LIMIT 1", (rk, root_id)).fetchone()
            if (not self._is_stop_index_ready(db)
                    or db.execute("SELECT 1 FROM runs WHERE active=1 LIMIT 1").fetchone()
                    or db.execute("SELECT 1 FROM runs WHERE run_id=?", (root_id,)).fetchone()):
                return False
            return not db.execute("SELECT 1 FROM membership WHERE scope_id=? "
                                  "AND kind IN ('lineage','request') LIMIT 1", (root_id,)).fetchone()

    def creation_root_has_live_references(self, root_id: str) -> bool:
        """点查根活跃身份；待提交或不完整的覆盖保持 unknown，由调用方保留。"""
        if self.is_lazy_empty():
            return False
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_scope_complete(db, {root_id}, "")
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                return db.execute(
                    "SELECT 1 FROM run_runs r INDEXED BY idx_run_runs_active WHERE r.root_key=? AND r.active=1 AND EXISTS "
                    "(SELECT 1 FROM run_membership m WHERE m.root_key=? AND m.kind='lineage' AND m.scope_id=? AND m.run_id=r.run_id) LIMIT 1",
                    (rk, rk, root_id),
                ).fetchone() is not None
            return db.execute(
                "SELECT 1 FROM runs r INDEXED BY runs_active WHERE r.active=1 AND EXISTS "
                "(SELECT 1 FROM membership m WHERE m.kind='lineage' AND m.scope_id=? AND m.run_id=r.run_id) LIMIT 1",
                (root_id,),
            ).fetchone() is not None

    # LLM: covers 的 closed 唯一集合是 DONE 与 handled terminal；FAILED/BLOCKED 等仍占原 Todo，不能套容量 ended。
    # 函数用途: 按原列表顺序挑出同一父级仍未收口的直属孩子供 canonical 复核。
    def active_child_ids(self, parent_id: str) -> list[str]:
        if self.is_lazy_empty():
            return []
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_parent_complete(db, text_value(parent_id))
            if getattr(db, "uses_runtime_db", False):
                return [row[0] for row in db.execute(
                    "SELECT l.run_id FROM run_lookup l JOIN run_runs r ON r.root_key=l.root_key AND r.run_id=l.run_id "
                    "WHERE l.root_key=? AND l.parent_id=? AND l.cover_open=1 ORDER BY r.updated DESC,l.run_id",
                    (self.root_key, text_value(parent_id)))]
            return [row[0] for row in db.execute(
                "SELECT l.run_id FROM run_lookup l JOIN runs r ON r.run_id=l.run_id "
                "WHERE l.parent_id=? AND l.cover_open=1 ORDER BY r.updated DESC,l.run_id",
                (text_value(parent_id),))]

    # LLM: 这里只比较持久化身份等值，不计算或扩大权限；合约解析复用原 helper，最终 _same_* 仍由调用方复核。
    # 函数用途: 精确检索三种复用候选，保留原 reversed(list_runs) 顺序及 root/role wildcard 语义。
    def reusable_ids(self, params, kind, identity, *, scheduled: bool = False) -> list[str]:
        if kind not in {"work", "repair", "idempotency"}:
            raise ValueError("unsupported reusable index kind")
        if self.is_lazy_empty():
            return []
        uses_rt = getattr(self, "uses_runtime_db", False)
        if uses_rt:
            sql = "SELECT run_id FROM run_reusable WHERE root_key=? AND kind=? AND identity=? AND parent_id=? AND write_roots=?"
            values = [self.root_key, kind, _identity_key(identity), text_value(params.parent_id), _write_roots_key(params.extra_write_roots)]
        else:
            sql = "SELECT run_id FROM reusable WHERE kind=? AND identity=? AND parent_id=? AND write_roots=?"
            values = [kind, _identity_key(identity), text_value(params.parent_id), _write_roots_key(params.extra_write_roots)]
        if text_value(params.root_id):
            sql += " AND root_id=?"
            values.append(text_value(params.root_id))
        # 递归调度另有角色别名与宿主自动命名来源规则，须由规范记录判断。
        if not scheduled:
            if text_value(params.role):
                sql += " AND role IN ('',?)"
                values.append(text_value(params.role))
            if kind == "idempotency":
                sql += " AND display_identity=?"
                values.append(_display_identity(params.agent_name))
            sql += " ORDER BY updated ASC,run_id DESC LIMIT 65"
        with self.committed() as db:
            db.execute("BEGIN")
            self._require_parent_complete(db, text_value(params.parent_id))
            candidates = [row[0] for row in db.execute(sql, values)]
        if not scheduled and len(candidates) > 64:
            raise RuntimeError("subagent reusable candidate budget exceeded")
        return candidates

    # LLM: 库存取旧 SQL 身份与目录发现并集；缺 locator 的已知身份不能消失。UNIQUE 保留中断前 seq。
    # 函数用途: 在后台维护车道建立耐久 SQL 库存，内存和每次 SQL 写入均为固定页。
    def _inventory(self) -> None:
        uses_rt = getattr(self, "uses_runtime_db", False)
        rk = self.root_key
        with self.committed() as db:
            if uses_rt:
                ready_row = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='inventory_ready'", (rk,)).fetchone()
            else:
                ready_row = db.execute("SELECT value FROM meta WHERE key='inventory_ready'").fetchone()
            if ready_row is not None and ready_row[0] == 1:
                return
        with self.connect(write=True) as db:
            if uses_rt:
                db.execute("UPDATE run_inventory SET done=0,error_type='' WHERE root_key=?", (rk,))
            else:
                db.execute("UPDATE inventory SET done=0,error_type=''")
        after = ""
        while True:
            with self.connect(write=True) as db:
                if uses_rt:
                    existing = db.execute("SELECT run_id FROM run_runs WHERE root_key=? AND run_id>? ORDER BY run_id LIMIT 64",
                                          (rk, after)).fetchall()
                    db.executemany("INSERT OR IGNORE INTO run_inventory(root_key,run_id) VALUES (?,?)",
                                   [(rk, r[0]) for r in existing])
                else:
                    existing = db.execute("SELECT run_id FROM runs WHERE run_id>? ORDER BY run_id LIMIT 64",
                                          (after,)).fetchall()
                    db.executemany("INSERT OR IGNORE INTO inventory(run_id) VALUES (?)", existing)
            if len(existing) < 64:
                break
            after = existing[-1][0]
        page = []
        with os.scandir(self.workspace) as entries:
            for entry in entries:
                if entry.is_symlink() or (entry.is_dir(follow_symlinks=False) and _inventory_has_locator(Path(entry.path))):
                    page.append((rk, entry.name) if uses_rt else (entry.name,))
                if len(page) == 64:
                    with self.connect(write=True) as db:
                        if uses_rt:
                            db.executemany("INSERT OR IGNORE INTO run_inventory(root_key,run_id) VALUES (?,?)", page)
                        else:
                            db.executemany("INSERT OR IGNORE INTO inventory(run_id) VALUES (?)", page)
                    page.clear()
        with self.connect(write=True) as db:
            if uses_rt:
                db.executemany("INSERT OR IGNORE INTO run_inventory(root_key,run_id) VALUES (?,?)", page)
                db.execute("UPDATE run_meta SET value=1 WHERE root_key=? AND key='inventory_ready'", (rk,))
            else:
                db.executemany("INSERT OR IGNORE INTO inventory(run_id) VALUES (?)", page)
                db.execute("UPDATE meta SET value=1 WHERE key='inventory_ready'")

    def prepare_capacity_inventory_index(self):
        """旧库的一次性索引构建，仅从维护车道进入。"""
        if getattr(self, "uses_runtime_db", False):
            return
        with self.committed() as db:
            if has_capacity_inventory_index(db):
                return
        with self.connect(write=True) as db:
            _install_capacity_inventory_index(db)

    def prepare_inventory(self):
        """旧目录枚举在项目创建门之外，页内数据库写仍独立提交。"""
        if self.is_lazy_empty():
            return
        guard = nullcontext() if getattr(self, "uses_runtime_db", False) else locked_json_path(self.workspace / ".run-index-maintenance.guard")
        with guard:
            try:
                state = self.readiness()
            except SubagentRunIndexUnavailable as error:
                if self.read_only or not self.reinstallable_after_read(error):
                    raise
                with self.connect():
                    pass
                state = self.readiness()
            if not state["complete"]:
                self._inventory()

    # LLM: 库存一次枚举与固定 canonical 批次明确分开；服务只在显式维护/后台调用，不由热 miss 同步执行。
    # 函数用途: 通过稳定 SQL seq 续迁移，逐 ID 在原 canonical guard 内读取；确定缺失的规范记录结项排除，其余坏行保留 partial。
    def backfill(self, loader, *, batch_size=64) -> dict[str, object]:
        from .service import _canonical_state_guard_path

        size = min(256, max(1, int(batch_size)))
        uses_rt = getattr(self, "uses_runtime_db", False)
        rk = self.root_key
        guard = nullcontext() if uses_rt else locked_json_path(self.workspace / ".run-index-maintenance.guard")
        with guard:
            state = self.coverage()
            if state["complete"]:
                return {**state, "loaded": 0, "errors": []}
            if not state["inventory_ready"]:
                self._inventory()
            with self.connect() as db:
                if uses_rt:
                    batch = list(db.execute("SELECT seq,run_id FROM run_inventory WHERE root_key=? AND done=0 ORDER BY seq LIMIT ?", (rk, size)))
                else:
                    batch = list(db.execute("SELECT seq,run_id FROM inventory WHERE done=0 ORDER BY seq LIMIT ?", (size,)))
            loaded, errors = 0, []
            for seq, run_id in batch:
                try:
                    validate_opaque_id(run_id, kind="run_id")
                    if not nofollow_fs._supports_dir_fd():
                        self._backfill_portable(loader, run_id, seq)
                        loaded += 1
                        continue
                    # 拒绝旧 run/locator 链接先于创建 guard；完整 loader 仍复用原 canonical reader。
                    directory_fd = open_directory_beneath(self.workspace, (run_id,), require_dir_fd=True)
                    try:
                        with locked_json_path(_canonical_state_guard_path(self.workspace, SimpleNamespace(id=run_id))):
                            os.close(open_readonly_file_beneath(self.workspace, (run_id, "task.json")))
                            task = loader(run_id)
                            directory = (self.workspace / run_id).lstat()
                            opened = os.fstat(directory_fd)
                            if (not stat.S_ISDIR(directory.st_mode)
                                    or (directory.st_dev, directory.st_ino) != (opened.st_dev, opened.st_ino)):
                                raise InventoryCanonicalMismatch("inventory canonical directory changed")
                            if task.id != run_id:
                                raise InventoryCanonicalMismatch("inventory canonical identity mismatch")
                            with self.upserting(task) as db:
                                if uses_rt:
                                    db.execute("UPDATE run_inventory SET done=1,error_type='' WHERE root_key=? AND seq=?", (rk, seq))
                                else:
                                    db.execute("UPDATE inventory SET done=1,error_type='' WHERE seq=?", (seq,))
                    finally:
                        os.close(directory_fd)
                    loaded += 1
                except Exception as exc:  # noqa: BLE001 确定的规范缺失结项排除；其余错误行保留 partial 待下一轮
                    # 同锚点 list_runs 跳过坏行：不登记 runs 行、不计容量，库存结项并保留错误类型；瞬态打开竞态、权限、I/O 与解析错误仍重试。
                    skipped = (isinstance(exc, (FileNotFoundError, NotADirectoryError, InventoryCanonicalMismatch))
                               or isinstance(exc, NoFollowPathError) and not exc.transient_open_race)
                    if not skipped:
                        errors.append({"run_id": run_id, "error_type": type(exc).__name__})
                    with self.connect(write=True) as db:
                        if uses_rt:
                            db.execute("UPDATE run_inventory SET done=?,error_type=? WHERE root_key=? AND seq=?",
                                       (int(skipped), type(exc).__name__, rk, seq))
                        else:
                            db.execute("UPDATE inventory SET done=?,error_type=? WHERE seq=?",
                                       (int(skipped), type(exc).__name__, seq))
            with self.connect(write=True) as db:
                if uses_rt:
                    first_pending = db.execute("SELECT min(seq) FROM run_inventory WHERE root_key=? AND done=0", (rk,)).fetchone()[0]
                    offset = (first_pending - 1 if first_pending is not None
                              else db.execute("SELECT coalesce(max(seq),0) FROM run_inventory WHERE root_key=?", (rk,)).fetchone()[0])
                    db.execute("UPDATE run_meta SET value=? WHERE root_key=? AND key='offset'", (offset, rk))
                    changed = db.execute("UPDATE run_meta SET value=? WHERE root_key=? AND key='complete' AND value!=?",
                                         (int(first_pending is None), rk, int(first_pending is None))).rowcount
                    if first_pending is None:
                        has_stop_backfill = db.execute("SELECT 1 FROM run_stop_index_backfill WHERE root_key=?", (rk,)).fetchone() is not None
                        has_dirty = db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
                        if not has_stop_backfill and not has_dirty:
                            seq_v = self._stop_dirty_seq(db)
                            db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',1)", (rk,))
                            db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_projection_revision',?)", (rk, seq_v))
                else:
                    first_pending = db.execute("SELECT min(seq) FROM inventory WHERE done=0").fetchone()[0]
                    offset = (first_pending - 1 if first_pending is not None
                              else db.execute("SELECT coalesce(max(seq),0) FROM inventory").fetchone()[0])
                    db.execute("UPDATE meta SET value=? WHERE key='offset'", (offset,))
                    changed = db.execute("UPDATE meta SET value=? WHERE key='complete' AND value!=?",
                                         (int(first_pending is None), int(first_pending is None))).rowcount
                    if first_pending is None:
                        has_stop_backfill = db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is not None
                        has_dirty = db.execute("SELECT 1 FROM stop_dirty_runs LIMIT 1").fetchone() is not None
                        if not has_stop_backfill and not has_dirty:
                            seq_v = self._stop_dirty_seq(db)
                            db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready',1)")
                            db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_projection_revision',?)", (seq_v,))
                if changed:
                    db.run_creation_basis_changed = True
            return {**self.coverage(), "loaded": loaded, "errors": errors}

    @staticmethod
    def _is_permanent_missing_stop_source(exc: Exception) -> bool:
        return (
            isinstance(exc, (FileNotFoundError, NotADirectoryError, InventoryCanonicalMismatch))
            or (isinstance(exc, NoFollowPathError) and not exc.transient_open_race)
        )

    @staticmethod
    def _missing_source_stop_obligations(
        db,
        run_id: str,
        active_flag: int,
        existing_rows: set[tuple[str, str, str, int, float]],
    ) -> set[tuple[str, str, str, int, float]]:
        if getattr(db, "uses_runtime_db", False):
            member_rows = db.execute(
                "SELECT scope_id, kind FROM run_membership WHERE root_key=? AND run_id=?",
                (db.root_key, run_id),
            ).fetchall()
        else:
            member_rows = db.execute(
                "SELECT scope_id, kind FROM membership WHERE run_id=?",
                (run_id,),
            ).fetchall()
        is_active = bool(active_flag) or any(
            kind == "status" and not task_status_in(scope_id, SUBAGENT_ENDED_STATUSES)
            for scope_id, kind in member_rows
        )
        preserved: dict[tuple[str, str], tuple[str, str, str, int, float]] = {}
        has_open_existing = False
        for scope_id, kind, row_run_id, stop_open, stop_exit_at in existing_rows:
            if stop_open == 1:
                has_open_existing = True
                preserved[(scope_id, kind)] = (scope_id, kind, row_run_id, 1, float(stop_exit_at or 0.0))
            elif stop_exit_at > 0.0:
                preserved[(scope_id, kind)] = (scope_id, kind, row_run_id, 0, float(stop_exit_at))
        if not is_active:
            if has_open_existing:
                for scope_id, kind in member_rows:
                    if kind in ("lineage", "request") and scope_id:
                        preserved.setdefault((scope_id, kind), (scope_id, kind, run_id, 1, 0.0))
            return set(preserved.values())
        for scope_id, kind in member_rows:
            if kind in ("lineage", "request") and scope_id:
                existing = preserved.get((scope_id, kind))
                if existing is None or existing[3] != 1:
                    preserved[(scope_id, kind)] = (scope_id, kind, run_id, 1, 0.0)
        if not preserved:
            raise FileNotFoundError(f"active subagent run missing locator and stop scopes: {run_id}")
        return set(preserved.values())

    @staticmethod
    def _load_validated_canonical_task(
        candidate_path: Path,
        expected_run_id: str,
        *,
        anchor_root: Path | None = None,
        relative_parts: tuple[str, ...] | None = None,
    ):
        """按 no-follow 边界读取并校验同一 run_id 的规范状态文件。"""
        from ..agent_run_state import is_agent_state_locator
        from .service import task_from_payload

        require_fd = nofollow_fs._supports_dir_fd()
        try:
            if anchor_root is not None and relative_parts is not None:
                raw = nofollow_fs.read_bytes_beneath(anchor_root, relative_parts, require_dir_fd=require_fd)
            else:
                raw = nofollow_fs.read_bytes_beneath(
                    candidate_path.parent,
                    (candidate_path.name,),
                    require_dir_fd=require_fd,
                )
        except (OSError, ValueError, NoFollowPathError):
            return None
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or is_agent_state_locator(payload):
            return None
        try:
            task = task_from_payload(payload)
        except (ValueError, TypeError, KeyError):
            return None
        if task.id != expected_run_id:
            return None
        expected_canonical = canonical_state_path_from_payload(payload)
        if expected_canonical is None:
            return None
        try:
            if expected_canonical.resolve(strict=False) != candidate_path.resolve(strict=False):
                return None
        except OSError:
            return None
        return task

    def _recover_missing_locator_task(self, run_id: str, exc: Exception):
        """locator (task.json) 缺失时优先经已验证的镜像定位或规范工作区路径恢复同一 run 的退出证据。"""
        if not isinstance(exc, FileNotFoundError) or getattr(exc, "canonical_path", None) is not None:
            return None
        locator_path = self.workspace / run_id / "task.json"
        try:
            locator_path.lstat()
            return None
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return None

        from ....common.path_segments import safe_path_segment
        from ..agent_run_state import CANONICAL_STATE_FILENAME, is_agent_state_locator
        from .service import task_from_payload

        require_fd = nofollow_fs._supports_dir_fd()
        try:
            raw_mirror = nofollow_fs.read_bytes_beneath(
                self.workspace,
                (run_id, "run.json"),
                max_bytes=256 * 1024,
                require_dir_fd=require_fd,
            )
        except (OSError, ValueError, NoFollowPathError):
            raw_mirror = None
        if raw_mirror is not None:
            try:
                mirror = json.loads(raw_mirror)
            except (ValueError, TypeError):
                mirror = None
            if isinstance(mirror, dict):
                if is_agent_state_locator(mirror):
                    mirror_run_id = text_value(mirror.get("run_id") or mirror.get("agent_id"))
                    if mirror_run_id == run_id:
                        canonical_path = canonical_state_path_from_payload(mirror)
                        if canonical_path is not None:
                            task = self._load_validated_canonical_task(canonical_path, run_id)
                            if task is not None:
                                return task
                elif mirror.get("id") == run_id:
                    try:
                        task = task_from_payload(mirror)
                        if task.id == run_id:
                            return task
                    except (ValueError, TypeError, KeyError):
                        pass

        with self.committed() as db:
            db.execute("BEGIN")
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                pending_row = db.execute(
                    "SELECT recovery FROM run_pending_commits WHERE root_key=? AND run_id=?",
                    (rk, run_id),
                ).fetchone()
                lineage_scopes = [
                    row[0]
                    for row in db.execute(
                        "SELECT scope_id FROM run_membership WHERE root_key=? AND run_id=? AND kind='lineage'",
                        (rk, run_id),
                    )
                ]
            else:
                pending_row = db.execute(
                    "SELECT recovery FROM pending_commits WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                lineage_scopes = [
                    row[0]
                    for row in db.execute(
                        "SELECT scope_id FROM membership WHERE run_id=? AND kind='lineage'",
                        (run_id,),
                    )
                ]

        if pending_row and pending_row[0]:
            try:
                rec = json.loads(pending_row[0])
            except (ValueError, TypeError):
                rec = None
            if isinstance(rec, dict) and rec.get("id") == run_id:
                canonical_path = canonical_state_path_from_payload(rec)
                if canonical_path is not None:
                    task = self._load_validated_canonical_task(canonical_path, run_id)
                    if task is not None:
                        return task

        run_seg = safe_path_segment(run_id, default="agent", replacement="_")
        for scope_id in dict.fromkeys([*lineage_scopes, run_id]):
            if not scope_id:
                continue
            scope_seg = safe_path_segment(scope_id, default="task", replacement="_")
            rel_parts = ("tasks", scope_seg, "work", "agents", run_seg, CANONICAL_STATE_FILENAME)
            candidate_path = self.workspace.joinpath(*rel_parts)
            task = self._load_validated_canonical_task(
                candidate_path,
                run_id,
                anchor_root=self.workspace,
                relative_parts=rel_parts,
            )
            if task is not None:
                return task
        return None

    def _repair_stop_obligation_row(self, loader, run_id: str, *, observed_dirty_rev: int | None) -> None:
        from .service import _canonical_state_guard_path

        validate_opaque_id(run_id, kind="run_id")
        with locked_json_path(_canonical_state_guard_path(self.workspace, SimpleNamespace(id=run_id))):
            missing_source = False
            projection = None
            try:
                task = loader(run_id)
                if task.id != run_id:
                    raise InventoryCanonicalMismatch("stop obligation backfill canonical identity mismatch")
                projection = self._prepare_projection(task)
            except Exception as exc:  # noqa: BLE001 缺源时优先尝试恢复已验证的规范退出证据；仍缺源则保留开放义务与有效退出水位
                if not self._is_permanent_missing_stop_source(exc):
                    raise
                recovered = self._recover_missing_locator_task(run_id, exc)
                if recovered is not None:
                    projection = self._prepare_projection(recovered)
                else:
                    missing_source = True

            loaded_rows = set(projection.stop_obligations) if projection is not None else set()
            uses_rt = getattr(self, "uses_runtime_db", False)
            rk = self.root_key
            with self.committed() as db:
                db.execute("BEGIN")
                if uses_rt:
                    run_row = db.execute("SELECT active, pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
                    if run_row is not None and run_row[1] == 1:
                        raise _PendingStopBackfillCommit("pending canonical commit")
                    existing_rows = {tuple(r) for r in db.execute(
                        "SELECT scope_id, kind, run_id, stop_open, stop_exit_at FROM run_stop_obligations WHERE root_key=? AND run_id=?",
                        (rk, run_id),
                    )}
                else:
                    run_row = db.execute("SELECT active, pending FROM runs WHERE run_id=?", (run_id,)).fetchone()
                    if run_row is not None and run_row[1] == 1:
                        raise _PendingStopBackfillCommit("pending canonical commit")
                    existing_rows = set(db.execute(
                        "SELECT scope_id, kind, run_id, stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?",
                        (run_id,),
                    ))
                if run_row is None:
                    desired_rows = set()
                elif missing_source:
                    desired_rows = self._missing_source_stop_obligations(db, run_id, run_row[0], existing_rows)
                else:
                    desired_rows = loaded_rows
                needs_obligation_write = existing_rows != desired_rows
                if uses_rt:
                    needs_dirty_ack = (
                        observed_dirty_rev is not None
                        and db.execute(
                            "SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? AND run_id=? AND dirty_rev=?",
                            (rk, run_id, observed_dirty_rev),
                        ).fetchone() is not None
                    )
                else:
                    needs_dirty_ack = (
                        observed_dirty_rev is not None
                        and db.execute(
                            "SELECT 1 FROM stop_dirty_runs WHERE run_id=? AND dirty_rev=?",
                            (run_id, observed_dirty_rev),
                        ).fetchone() is not None
                    )
            if not needs_obligation_write and not needs_dirty_ack:
                return

            with self.connect(write=True) as db:
                if uses_rt:
                    run_row = db.execute("SELECT active, pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
                    if run_row is not None and run_row[1] == 1:
                        raise _PendingStopBackfillCommit("pending canonical commit")
                    existing_rows = {tuple(r) for r in db.execute(
                        "SELECT scope_id, kind, run_id, stop_open, stop_exit_at FROM run_stop_obligations WHERE root_key=? AND run_id=?",
                        (rk, run_id),
                    )}
                else:
                    run_row = db.execute("SELECT active, pending FROM runs WHERE run_id=?", (run_id,)).fetchone()
                    if run_row is not None and run_row[1] == 1:
                        raise _PendingStopBackfillCommit("pending canonical commit")
                    existing_rows = set(db.execute(
                        "SELECT scope_id, kind, run_id, stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?",
                        (run_id,),
                    ))
                if run_row is None:
                    desired_rows = set()
                elif missing_source:
                    desired_rows = self._missing_source_stop_obligations(db, run_id, run_row[0], existing_rows)
                else:
                    desired_rows = loaded_rows
                if existing_rows != desired_rows:
                    if not desired_rows:
                        if uses_rt:
                            db.execute("DELETE FROM run_stop_obligations WHERE root_key=? AND run_id=?", (rk, run_id))
                        else:
                            db.execute("DELETE FROM stop_obligations WHERE run_id=?", (run_id,))
                    else:
                        removed_keys = (
                            {(s, k, r) for s, k, r, _, _ in existing_rows}
                            - {(s, k, r) for s, k, r, _, _ in desired_rows}
                        )
                        if removed_keys:
                            if uses_rt:
                                db.executemany(
                                    "DELETE FROM run_stop_obligations WHERE root_key=? AND scope_id=? AND kind=? AND run_id=?",
                                    [(rk, s, k, r) for s, k, r in sorted(removed_keys)],
                                )
                            else:
                                db.executemany(
                                    "DELETE FROM stop_obligations WHERE scope_id=? AND kind=? AND run_id=?",
                                    sorted(removed_keys),
                                )
                        added_rows = sorted(desired_rows - existing_rows)
                        if added_rows:
                            if uses_rt:
                                db.executemany(
                                    "INSERT INTO run_stop_obligations(root_key,scope_id,kind,run_id,stop_open,stop_exit_at) VALUES (?,?,?,?,?,?) "
                                    "ON CONFLICT(root_key,scope_id,kind,run_id) DO UPDATE SET "
                                    "stop_open=excluded.stop_open,stop_exit_at=excluded.stop_exit_at",
                                    [(rk, *row) for row in added_rows],
                                )
                            else:
                                db.executemany(
                                    "INSERT INTO stop_obligations VALUES (?,?,?,?,?) "
                                    "ON CONFLICT(scope_id,kind,run_id) DO UPDATE SET "
                                    "stop_open=excluded.stop_open,stop_exit_at=excluded.stop_exit_at",
                                    added_rows,
                                )
                if observed_dirty_rev is not None:
                    if uses_rt:
                        db.execute(
                            "DELETE FROM run_stop_dirty_runs WHERE root_key=? AND run_id=? AND dirty_rev=?",
                            (rk, run_id, observed_dirty_rev),
                        )
                    else:
                        db.execute(
                            "DELETE FROM stop_dirty_runs WHERE run_id=? AND dirty_rev=?",
                            (run_id, observed_dirty_rev),
                        )

    def backfill_stop_obligations(self, loader, *, batch_size=64) -> dict[str, object]:
        """旧 schema=4 索引库或回退脏行按有界游标/脏账本分片回填 stop_obligations，中断或冷重启后继续，有错绝不标就绪。"""
        size = min(256, max(1, int(batch_size)))
        if self.is_lazy_empty():
            return {"stop_ready": True, "cursor": "", "processed": 0, "remaining": 0, "errors": []}
        uses_rt = getattr(self, "uses_runtime_db", False)
        rk = self.root_key
        with self.committed() as db:
            db.execute("BEGIN")
            if uses_rt:
                if self._is_stop_index_ready(db):
                    return {"stop_ready": True, "cursor": "", "processed": 0, "remaining": 0, "errors": []}
            elif (
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_dirty_runs'").fetchone() is not None
                and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_obligations'").fetchone() is not None
                and self._is_stop_index_ready(db)
            ):
                return {"stop_ready": True, "cursor": "", "processed": 0, "remaining": 0, "errors": []}
        guard = nullcontext() if uses_rt else locked_json_path(self.workspace / ".run-index-maintenance.guard")
        with guard:
            with self.connect(write=True) as db:
                self._ensure_stop_obligation_projection(db)
                if self._is_stop_index_ready(db):
                    return {"stop_ready": True, "cursor": "", "processed": 0, "remaining": 0, "errors": []}
                if uses_rt:
                    row = db.execute("SELECT after_run_id, had_errors FROM run_stop_index_backfill WHERE root_key=?", (rk,)).fetchone()
                else:
                    row = db.execute("SELECT after_run_id, had_errors FROM stop_index_backfill WHERE id=1").fetchone()
                if row is not None:
                    mode = "full"
                    cursor = str(row[0])
                    had_errors = bool(row[1])
                    if uses_rt:
                        batch = list(db.execute(
                            "SELECT r.run_id, r.pending, d.dirty_rev "
                            "FROM run_runs r LEFT JOIN run_stop_dirty_runs d ON d.root_key=r.root_key AND d.run_id=r.run_id "
                            "WHERE r.root_key=? AND r.run_id>? ORDER BY r.run_id LIMIT ?",
                            (rk, cursor, size),
                        ))
                    else:
                        batch = list(db.execute(
                            "SELECT r.run_id, r.pending, d.dirty_rev "
                            "FROM runs r LEFT JOIN stop_dirty_runs d ON d.run_id=r.run_id "
                            "WHERE r.run_id>? ORDER BY r.run_id LIMIT ?",
                            (cursor, size),
                        ))
                else:
                    mode = "dirty"
                    cursor = ""
                    had_errors = False
                    if uses_rt:
                        batch = list(db.execute(
                            "SELECT d.run_id, r.pending, d.dirty_rev "
                            "FROM run_stop_dirty_runs d LEFT JOIN run_runs r ON r.root_key=d.root_key AND r.run_id=d.run_id "
                            "WHERE d.root_key=? ORDER BY d.run_id LIMIT ?",
                            (rk, size),
                        ))
                    else:
                        batch = list(db.execute(
                            "SELECT d.run_id, r.pending, d.dirty_rev "
                            "FROM stop_dirty_runs d LEFT JOIN runs r ON r.run_id=d.run_id "
                            "ORDER BY d.run_id LIMIT ?",
                            (size,),
                        ))
            processed = 0
            errors: list[dict[str, str]] = []
            for run_id, is_pending, observed_dirty_rev in batch:
                if is_pending is None:
                    # 原 runs 行已被删除（例如回退期执行过删除），清理陈旧停止责任并核销对应脏版本号。
                    with self.connect(write=True) as db:
                        if uses_rt:
                            now_row = db.execute("SELECT pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
                        else:
                            now_row = db.execute("SELECT pending FROM runs WHERE run_id=?", (run_id,)).fetchone()
                        if now_row is None:
                            if uses_rt:
                                db.execute("DELETE FROM run_stop_obligations WHERE root_key=? AND run_id=?", (rk, run_id))
                                if observed_dirty_rev is not None:
                                    db.execute(
                                        "DELETE FROM run_stop_dirty_runs WHERE root_key=? AND run_id=? AND dirty_rev=?",
                                        (rk, run_id, observed_dirty_rev),
                                    )
                            else:
                                db.execute("DELETE FROM stop_obligations WHERE run_id=?", (run_id,))
                                if observed_dirty_rev is not None:
                                    db.execute(
                                        "DELETE FROM stop_dirty_runs WHERE run_id=? AND dirty_rev=?",
                                        (run_id, observed_dirty_rev),
                                    )
                            processed += 1
                        else:
                            had_errors = True
                            errors.append({
                                "run_id": run_id,
                                "error_type": "PendingCanonicalCommit" if now_row[0] else "ConcurrentRunInsert",
                            })
                    continue
                if is_pending:
                    had_errors = True
                    errors.append({"run_id": run_id, "error_type": "PendingCanonicalCommit"})
                    continue
                try:
                    self._repair_stop_obligation_row(loader, run_id, observed_dirty_rev=observed_dirty_rev)
                    processed += 1
                except _PendingStopBackfillCommit:
                    had_errors = True
                    errors.append({"run_id": run_id, "error_type": "PendingCanonicalCommit"})
                except Exception as exc:  # noqa: BLE001 单行不可读保持未就绪并留可诊断错误
                    had_errors = True
                    errors.append({"run_id": run_id, "error_type": type(exc).__name__})

            with self.connect(write=True) as db:
                if mode == "full":
                    next_cursor = batch[-1][0] if batch else cursor
                    if uses_rt:
                        has_more = db.execute(
                            "SELECT 1 FROM run_runs WHERE root_key=? AND run_id>? LIMIT 1", (rk, next_cursor),
                        ).fetchone() is not None
                        if not has_more and not had_errors:
                            db.execute("DELETE FROM run_stop_index_backfill WHERE root_key=?", (rk,))
                            next_cursor = ""
                        elif not has_more:
                            db.execute("INSERT OR REPLACE INTO run_stop_index_backfill(root_key,after_run_id,had_errors) VALUES (?,'',0)", (rk,))
                            next_cursor = ""
                        else:
                            db.execute(
                                "INSERT OR REPLACE INTO run_stop_index_backfill(root_key,after_run_id,had_errors) VALUES (?,?,?)",
                                (rk, next_cursor, int(had_errors)),
                            )
                    else:
                        has_more = db.execute(
                            "SELECT 1 FROM runs WHERE run_id>? LIMIT 1", (next_cursor,),
                        ).fetchone() is not None
                        if not has_more and not had_errors:
                            db.execute("DELETE FROM stop_index_backfill")
                            next_cursor = ""
                        elif not has_more:
                            # 本轮扫完但有未决/坏行：保持 stop_index_ready=0，游标复位待下轮重试。
                            db.execute("INSERT OR REPLACE INTO stop_index_backfill(id,after_run_id,had_errors) VALUES (1,'',0)")
                            next_cursor = ""
                        else:
                            db.execute(
                                "INSERT OR REPLACE INTO stop_index_backfill(id,after_run_id,had_errors) VALUES (1,?,?)",
                                (next_cursor, int(had_errors)),
                            )
                else:
                    next_cursor = ""

                if uses_rt:
                    has_backfill = db.execute("SELECT 1 FROM run_stop_index_backfill WHERE root_key=?", (rk,)).fetchone() is not None
                    dirty_remaining = db.execute("SELECT count(*) FROM run_stop_dirty_runs WHERE root_key=?", (rk,)).fetchone()[0]
                    comp_row = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='complete'", (rk,)).fetchone()
                    complete_ok = comp_row is not None and comp_row[0] == 1
                    if not has_backfill and dirty_remaining == 0 and not had_errors and complete_ok:
                        seq = self._stop_dirty_seq(db)
                        db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',1)", (rk,))
                        db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_projection_revision',?)", (rk, seq))
                        ready = True
                        remaining = 0
                    else:
                        db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',0)", (rk,))
                        ready = False
                        full_remaining = (
                            db.execute("SELECT count(*) FROM run_runs WHERE root_key=? AND run_id>?", (rk, next_cursor)).fetchone()[0]
                            if has_backfill
                            else 0
                        )
                        remaining = full_remaining + dirty_remaining
                else:
                    has_backfill = db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is not None
                    dirty_remaining = db.execute("SELECT count(*) FROM stop_dirty_runs").fetchone()[0]
                    comp_row = db.execute("SELECT value FROM meta WHERE key='complete'").fetchone()
                    complete_ok = comp_row is not None and comp_row[0] == 1
                    if not has_backfill and dirty_remaining == 0 and not had_errors and complete_ok:
                        seq = self._stop_dirty_seq(db)
                        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready',1)")
                        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_projection_revision',?)", (seq,))
                        ready = True
                        remaining = 0
                    else:
                        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready',0)")
                        ready = False
                        full_remaining = (
                            db.execute("SELECT count(*) FROM runs WHERE run_id>?", (next_cursor,)).fetchone()[0]
                            if has_backfill
                            else 0
                        )
                        remaining = full_remaining + dirty_remaining
            return {
                "stop_ready": ready,
                "cursor": next_cursor,
                "processed": processed,
                "remaining": remaining,
                "errors": errors,
            }

    def backfill_prepared(self, service, *, batch_size, commit):
        """协调者只在原门内提交稳定的一条规范投影，目录及正文读取均在门外。"""
        from ....io.sqlite_pool import nonblocking_sqlite_checkout

        size = min(256, max(1, int(batch_size)))
        recovery = {'recovered': 0, 'discarded': 0, 'errors': []}
        state = self._prepared_state()
        if state['pending']:
            recovery = service.recover_pending_run_index(batch_size=size, commit=commit)
            return {**self._prepared_state(), **recovery, 'loaded': 0}
        if not state['complete'] and not state['inventory_ready']:
            from .capacity_inventory_page import advance_capacity_inventory

            progressed = advance_capacity_inventory(self, commit, batch_size=size)
            return {**self._prepared_state(), **recovery, 'loaded': 0, 'inventory_progressed': progressed}
        if state['complete']:
            return {**state, **recovery, 'loaded': 0}
        identity = service._run_index_identity()
        with self.committed() as db:
            if getattr(db, "uses_runtime_db", False):
                batch = db.execute('SELECT seq,run_id FROM run_inventory WHERE root_key=? AND done=0 ORDER BY seq LIMIT ?', (self.root_key, size)).fetchall()
            else:
                batch = db.execute('SELECT seq,run_id FROM inventory WHERE done=0 ORDER BY seq LIMIT ?', (size,)).fetchall()
        loaded, errors = 0, []
        for seq, run_id in batch:
            prepared = self._prepare_inventory_source(service, run_id)
            sources, projection, error_type, skipped = prepared
            if error_type and not skipped:
                errors.append({'run_id': run_id, 'error_type': error_type})
            # 发行来源本身的拒绝必须原样传播，不能将其变成坏运行或已执行。
            with nonblocking_sqlite_checkout():
                loaded += commit(lambda: self._commit_inventory_source(
                    service, identity, seq, (run_id, sources, projection, error_type, skipped)))
        if not batch:
            with nonblocking_sqlite_checkout():
                commit(lambda: self._commit_inventory_source(service, identity, None, None))
        return {**self._prepared_state(), **recovery, 'loaded': loaded, 'errors': errors}

    def _prepared_state(self):
        if self.is_lazy_empty():
            return {'complete': True, 'inventory_ready': True, 'pending': False, 'offset': 0}
        with self.committed() as db:
            db.execute("BEGIN")
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                meta = dict(db.execute("SELECT key,value FROM run_meta WHERE root_key=? AND key IN ('complete','inventory_ready','offset')", (rk,)))
                pending = db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND pending=1 LIMIT 1", (rk,)).fetchone()
            else:
                meta = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('complete','inventory_ready','offset')"))
                pending = db.execute("SELECT 1 FROM runs WHERE pending=1 LIMIT 1").fetchone()
        if (meta.get('complete') not in (0, 1) or meta.get('inventory_ready') not in (0, 1)
                or type(meta.get('offset')) is not int or meta['offset'] < 0):
            raise SubagentRunIndexUnavailable('subagent run index inventory coverage is invalid')
        return {'complete': meta['complete'] == 1, 'inventory_ready': meta['inventory_ready'] == 1,
                'pending': bool(pending), 'offset': meta['offset']}

    def _prepare_inventory_source(self, service, run_id):
        sources = {}
        try:
            validate_opaque_id(run_id, kind='run_id')
            locator = self.workspace / run_id / 'task.json'
            sources[locator] = self._inventory_observation(locator)
            if sources[locator][0] == 'rejected':
                raise NoFollowPathError('inventory locator is not a regular file')
            raw = nofollow_fs.read_bytes_beneath(self.workspace, (run_id, 'task.json'))
            if raw is None:
                raise FileNotFoundError(locator)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise TypeError('subagent task state must be a JSON object')
            canonical = canonical_state_path_from_payload(payload)
            if canonical is not None and canonical != locator:
                sources[canonical] = self._inventory_observation(canonical)
                if sources[canonical][0] == 'rejected':
                    raise NoFollowPathError('inventory canonical state is not a regular file')
            task = service.load(run_id)
            if task.id != run_id:
                raise InventoryCanonicalMismatch('inventory canonical identity mismatch')
            return sources, self._prepare_projection(task), '', False
        except (OSError, ValueError, TypeError, KeyError) as error:
            # 必须观察到同一根源的缺失/拒绝；即便碰巧同类，读后因替换造成的失败也不能给旧行结项。
            skipped = (isinstance(error, InventoryCanonicalMismatch)
                       or isinstance(error, (FileNotFoundError, NotADirectoryError))
                       and any(kind in ('missing', 'rejected') for kind, _ in sources.values())
                       or isinstance(error, NoFollowPathError) and not error.transient_open_race
                       and any(kind == 'rejected' for kind, _ in sources.values()))
            return sources, None, type(error).__name__, skipped

    @staticmethod
    def _inventory_source_signature(path):
        from ....common.cache_freshness import cache_stat_signature

        try:
            if not nofollow_fs._supports_dir_fd():
                parent = nofollow_fs._portable_directory(path.parent, (), create=False)
                source = (parent / path.name).lstat()
                if (not stat.S_ISREG(source.st_mode) or source.st_nlink != 1
                        or getattr(source, 'st_file_attributes', 0) & 0x400):
                    raise NoFollowPathError('inventory canonical file is not regular')
                return cache_stat_signature(source)
            descriptor = open_readonly_file_beneath(path.parent, (path.name,))
        except FileNotFoundError:
            return None
        try:
            return cache_stat_signature(os.fstat(descriptor))
        finally:
            os.close(descriptor)

    def _inventory_observation(self, path):
        from ....common.cache_freshness import cache_stat_signature

        try:
            signature = self._inventory_source_signature(path)
            return ('missing', None) if signature is None else ('regular', signature)
        except (NotADirectoryError, NoFollowPathError) as error:
            if isinstance(error, NoFollowPathError) and error.transient_open_race:
                raise
            # 保留实际被拒对象的 lstat 身份，不跟随被拒的目录或叶链接。
            parent = path.parent.lstat()
            if stat.S_ISDIR(parent.st_mode) and not getattr(parent, 'st_file_attributes', 0) & 0x400:
                source = path.lstat()
                if (stat.S_ISREG(source.st_mode) and source.st_nlink == 1
                        and not getattr(source, 'st_file_attributes', 0) & 0x400):
                    raise
                return 'rejected', cache_stat_signature(source)
            return 'rejected', cache_stat_signature(parent)

    def _commit_inventory_source(self, service, identity, seq, prepared):
        from .service import _canonical_state_guard_path

        uses_rt = getattr(self, "uses_runtime_db", False)
        rk = self.root_key
        service._require_run_index_identity(identity)
        with ExitStack() as locks:
            locks.enter_context(service.manager.creation_guard(blocking=False))
            if not uses_rt:
                locks.enter_context(locked_json_path(self.workspace / '.run-index-maintenance.guard', blocking=False))
            service._require_run_index_identity(identity)
            if prepared is not None:
                run_id, sources, projection, error_type, skipped = prepared
                if sources:
                    guard = _canonical_state_guard_path(self.workspace, SimpleNamespace(id=run_id))
                    try:
                        directory = guard.parent.lstat()
                    except FileNotFoundError:
                        directory = None
                    if (directory is not None and stat.S_ISDIR(directory.st_mode)
                            and not getattr(directory, 'st_file_attributes', 0) & 0x400):
                        locks.enter_context(locked_json_path(guard, blocking=False))
                    if any(self._inventory_observation(path) != stamp for path, stamp in sources.items()):
                        return 0
            pre_changes = (
                self._pre_stage_changes_for_active(projection.run[0], projection.run[1])
                if prepared is not None and projection is not None
                else {}
            )
            with self._pre_stage_capacity(pre_changes), self.connect(write=True) as db:
                if uses_rt:
                    ready = db.execute("SELECT value FROM run_meta WHERE root_key=? AND key='inventory_ready'", (rk,)).fetchone()
                    if ready is None or ready[0] != 1 or db.execute("SELECT 1 FROM run_runs WHERE root_key=? AND pending=1 LIMIT 1", (rk,)).fetchone():
                        return 0
                    if prepared is not None:
                        if not db.execute("UPDATE run_inventory SET done=?,error_type=? WHERE root_key=? AND seq=? AND run_id=? AND done=0",
                                          (int(skipped or projection is not None), error_type, rk, seq, run_id)).rowcount:
                            return 0
                        if projection is not None:
                            self._write_projection(db, projection, watch=True)
                    first = db.execute('SELECT min(seq) FROM run_inventory WHERE root_key=? AND done=0', (rk,)).fetchone()[0]
                    offset = first - 1 if first is not None else db.execute('SELECT coalesce(max(seq),0) FROM run_inventory WHERE root_key=?', (rk,)).fetchone()[0]
                    db.execute("UPDATE run_meta SET value=? WHERE root_key=? AND key='offset' AND value!=?", (offset, rk, offset))
                    if first is None and db.execute("UPDATE run_meta SET value=1 WHERE root_key=? AND key='complete' AND value!=1", (rk,)).rowcount:
                        has_stop_backfill = db.execute("SELECT 1 FROM run_stop_index_backfill WHERE root_key=?", (rk,)).fetchone() is not None
                        has_dirty = db.execute("SELECT 1 FROM run_stop_dirty_runs WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
                        if not has_stop_backfill and not has_dirty:
                            seq_v = self._stop_dirty_seq(db)
                            db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_index_ready',1)", (rk,))
                            db.execute("INSERT OR REPLACE INTO run_meta(root_key,key,value) VALUES (?,'stop_projection_revision',?)", (rk, seq_v))
                        db.run_creation_basis_changed = True
                else:
                    ready = db.execute("SELECT value FROM meta WHERE key='inventory_ready'").fetchone()
                    if ready is None or ready[0] != 1 or db.execute("SELECT 1 FROM runs WHERE pending=1 LIMIT 1").fetchone():
                        return 0
                    if prepared is not None:
                        if not db.execute("UPDATE inventory SET done=?,error_type=? WHERE seq=? AND run_id=? AND done=0",
                                          (int(skipped or projection is not None), error_type, seq, run_id)).rowcount:
                            return 0
                        if projection is not None:
                            self._write_projection(db, projection, watch=True)
                    first = db.execute('SELECT min(seq) FROM inventory WHERE done=0').fetchone()[0]
                    offset = first - 1 if first is not None else db.execute('SELECT coalesce(max(seq),0) FROM inventory').fetchone()[0]
                    db.execute("UPDATE meta SET value=? WHERE key='offset' AND value!=?", (offset, offset))
                    if first is None and db.execute("UPDATE meta SET value=1 WHERE key='complete' AND value!=1").rowcount:
                        has_stop_backfill = db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is not None
                        has_dirty = db.execute("SELECT 1 FROM stop_dirty_runs LIMIT 1").fetchone() is not None
                        if not has_stop_backfill and not has_dirty:
                            seq_v = self._stop_dirty_seq(db)
                            db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready',1)")
                            db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_projection_revision',?)", (seq_v,))
                        db.run_creation_basis_changed = True
            return int(prepared is not None and projection is not None)

    # LLM: 只在原canonical guard内加载指定库存行；根及run目录重检，不因缺目录FD跳过身份或类型核验。
    # 函数用途: 让便携平台以同一事务和完成标记迁移一条真实规范记录。
    def _backfill_portable(self, loader, run_id, seq):
        from .service import _canonical_state_guard_path

        directory = nofollow_fs._portable_directory(self.workspace, (run_id,), create=False)
        before = directory.lstat()
        with locked_json_path(_canonical_state_guard_path(self.workspace, SimpleNamespace(id=run_id))):
            source = (directory / "task.json").lstat()
            if (not stat.S_ISREG(source.st_mode) or source.st_nlink != 1
                    or getattr(source, "st_file_attributes", 0) & 0x400):
                raise NoFollowPathError("inventory canonical file is not regular")
            task = loader(run_id)
            current = nofollow_fs._portable_directory(self.workspace, (run_id,), create=False).lstat()
            if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
                raise InventoryCanonicalMismatch("inventory canonical directory changed")
            if task.id != run_id:
                raise InventoryCanonicalMismatch("inventory canonical identity mismatch")
            with self.upserting(task) as db:
                if getattr(db, "uses_runtime_db", False):
                    db.execute("UPDATE run_inventory SET done=1,error_type='' WHERE root_key=? AND seq=?", (self.root_key, seq))
                else:
                    db.execute("UPDATE inventory SET done=1,error_type='' WHERE seq=?", (seq,))

    # LLM: 恢复库存只按 pending 索引定位，大小恒有界；JSON 中只有宿主先写的定位字段，不是权威业务状态。
    # 函数用途: 读取一批精确 pending 记录供服务在 canonical guard 内修复。
    def pending_rows(self, *, batch_size=64):
        if self.is_lazy_empty():
            return []
        with self.committed() as db:
            if getattr(db, "uses_runtime_db", False):
                return [tuple(r) for r in db.execute(
                    "SELECT r.run_id,p.recovery,p.was_published FROM run_runs r "
                    "LEFT JOIN run_pending_commits p ON p.root_key=r.root_key AND p.run_id=r.run_id "
                    "WHERE r.root_key=? AND r.pending=1 "
                    "ORDER BY r.run_id LIMIT ?", (self.root_key, min(256, max(1, int(batch_size)))))]
            return list(db.execute("SELECT r.run_id,p.recovery,p.was_published FROM runs r "
                                   "LEFT JOIN pending_commits p ON p.run_id=r.run_id WHERE r.pending=1 "
                                   "ORDER BY r.run_id LIMIT ?", (min(256, max(1, int(batch_size))),)))

    # LLM: 批次选择后可能已有规范写者完成；canonical 锁内按同一 ID 再核当前 pending，不重放旧快照。
    # 函数用途: 精确读取一个仍未结的提交定位记录。
    def pending_record(self, run_id):
        if self.is_lazy_empty():
            return None
        with self.committed() as db:
            if getattr(db, "uses_runtime_db", False):
                row = db.execute("SELECT r.run_id,p.recovery,p.was_published FROM run_runs r "
                                 "LEFT JOIN run_pending_commits p ON p.root_key=r.root_key AND p.run_id=r.run_id "
                                 "WHERE r.root_key=? AND r.pending=1 AND r.run_id=?", (self.root_key, run_id)).fetchone()
                return tuple(row) if row is not None else None
            return db.execute("SELECT r.run_id,p.recovery,p.was_published FROM runs r "
                              "LEFT JOIN pending_commits p ON p.run_id=r.run_id "
                              "WHERE r.pending=1 AND r.run_id=?", (run_id,)).fetchone()

    # LLM: 仅服务在 canonical 锁内确认首存未发表后可调用；已有提交投影绝不因缺文件被删除。
    # 函数用途: 清除一个已证明没有发表过的 pending 首存占位。
    def discard_unpublished(self, run_id: str) -> None:
        pre_changes = self._pre_stage_changes_for_discard(run_id)
        with self._pre_stage_capacity(pre_changes), self.connect(write=True) as db:
            if getattr(db, "uses_runtime_db", False):
                rk = self.root_key
                if db.execute("SELECT 1 FROM run_lookup WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone():
                    raise ValueError("published run cannot be discarded")
                changed = db.execute("DELETE FROM run_membership WHERE root_key=? AND run_id=?", (rk, run_id)).rowcount
                if changed:
                    self._ensure_membership_revision(db)
                    db.execute("UPDATE run_meta SET value=value+1 WHERE root_key=? AND key='current_membership_revision'", (rk,))
                if db.execute("DELETE FROM run_runs WHERE root_key=? AND run_id=? AND pending=1", (rk, run_id)).rowcount:
                    db.run_creation_basis_changed = True
                    self._record_capacity_change(db, run_id)
                db.execute("DELETE FROM run_stop_obligations WHERE root_key=? AND run_id=?", (rk, run_id))
                db.execute("DELETE FROM run_pending_commits WHERE root_key=? AND run_id=?", (rk, run_id))
                self._acknowledge_stop_dirty_run(db, run_id, max_rev=self._stop_dirty_seq(db))
            else:
                if db.execute("SELECT 1 FROM run_lookup WHERE run_id=?", (run_id,)).fetchone():
                    raise ValueError("published run cannot be discarded")
                changed = db.execute("DELETE FROM membership WHERE run_id=?", (run_id,)).rowcount
                if changed:
                    self._ensure_membership_revision(db)
                    db.execute("UPDATE meta SET value=value+1 WHERE key='current_membership_revision'")
                if db.execute("DELETE FROM runs WHERE run_id=? AND pending=1", (run_id,)).rowcount:
                    db.run_creation_basis_changed = True
                    self._record_capacity_change(db, run_id)
                db.execute("DELETE FROM stop_obligations WHERE run_id=?", (run_id,))
                db.execute("DELETE FROM pending_commits WHERE run_id=?", (run_id,))
                self._acknowledge_stop_dirty_run(db, run_id, max_rev=self._stop_dirty_seq(db))


def _inventory_has_locator(directory):
    # lstat 保留坏链接及损坏 locator 作为待核证据。
    for name in ("task.json", "run.json"):
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            continue
        return True
    return False


# LLM: 仅迁移循环在 canonical guard 内确认目录或身份已不对应库存行时抛出；按类型归为确定不可用，不凭文案判断。
# 类用途: 标记一条库存行的规范记录已不属于该 run 身份。
class InventoryCanonicalMismatch(ValueError):
    pass


class _PendingStopBackfillCommit(RuntimeError):
    pass


def _current_thread_id(task) -> str:
    """保持现有 idle/current 消费者的显式线程优先级；不猜子线程或根线程。"""
    attrs = task.attributes if isinstance(task.attributes, dict) else {}
    return text_value(getattr(task, "conversation_thread_id", "") or getattr(task, "thread_id", "")
                      or attrs.get("conversation_thread_id"))


def current_run_matches(task, *, statuses=(), thread_id="", include_unbound_thread=False,
                        include_open_capabilities=False) -> bool:
    """只复核 canonical 成员条件，不根据索引授予任何执行/恢复权限。"""
    selected = not statuses and not include_open_capabilities
    selected = selected or text_value(task.status) in {text_value(status) for status in statuses}
    selected = selected or include_open_capabilities and any(
        capability_request_requires_parent_resolution(request.status) for request in task.capability_requests)
    current_thread = _current_thread_id(task)
    return bool(selected and (not thread_id or current_thread == thread_id or include_unbound_thread and not current_thread))


def _read_signature(path, info):
    # SHM read-mark 可由正常读者刷新，不是权威数据变更；身份/长度与 DB/WAL/JOURNAL 仍严格核验。
    identity = (info.st_dev, info.st_ino, info.st_size)
    return identity if path.name.endswith("-shm") else (*identity, info.st_mtime_ns, info.st_ctime_ns)


def _schema_generation(db):
    try:
        row = db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    except OperationalError as exc:
        if str(exc) != "no such table: meta":
            raise
        return None
    return row[0] if row is not None else None


def _schema_current(db) -> bool:
    return _schema_generation(db) == _RUN_INDEX_SCHEMA_GENERATION


def _reparse_point(info) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _private_sqlite_file(info) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _reparse_point(info)
            and (os.name == "nt" or not hasattr(os, "fchmod") or
                 (info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o077)))


def _tighten_sqlite_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600, follow_symlinks=False)
        return
    except NotImplementedError:
        pass
    # 平台缺少 no-follow chmod 时，仅在没有本地 SQLite 句柄时打开旧文件。
    from ....io.sqlite_probe import _require_no_local_database_handles

    _require_no_local_database_handles(path)
    descriptor = open_private_lock_beneath(path.parent, (path.name,))
    try:
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _sqlite_file_infos(path: Path, *, main=None, tighten=False) -> dict:
    files = {}
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = Path(f"{path}{suffix}") if suffix else path
        try:
            info = main if not suffix and main is not None else candidate.lstat()
            if (tighten and os.name != "nt" and hasattr(os, "fchmod") and stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1 and not _reparse_point(info) and stat.S_IMODE(info.st_mode) & 0o077):
                _tighten_sqlite_file(candidate)
                info = candidate.lstat()
        except FileNotFoundError:
            if not suffix:
                raise
            continue
        if not _private_sqlite_file(info):
            raise OSError("SQLite index must be a private regular single-link file")
        files[candidate] = info
    return files


def _sqlite_family_absent(path: Path) -> bool:
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            Path(f"{path}{suffix}").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def _require_empty_sqlite_birth(path: Path, files: dict) -> os.stat_result:
    main = files[path]
    if len(files) != 1 or main.st_size != 0:
        raise SubagentRunIndexUnavailable(
            "subagent run index birth no longer has an empty main without sidecars; "
            "effect_outcome=database_birth_published; next_action=verify the database family before retrying"
        )
    return main


def _verify_sqlite_files(workspace: Path, path: Path, root, pinned: dict) -> dict:
    current = workspace.lstat()
    if (not stat.S_ISDIR(current.st_mode) or _reparse_point(current)
            or (current.st_dev, current.st_ino) != (root.st_dev, root.st_ino)):
        raise OSError("private SQLite directory identity changed")
    files = _sqlite_file_infos(path)
    for candidate, info in files.items():
        opened = pinned.get(candidate)
        if opened is not None and (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError("private SQLite file identity changed")
    return files


# LLM: 身份序列化不计算权限，仅使共享 helper 产生的元组和路径等值可被 SQL 精确比较。
# 函数用途: 为结构化查找键生成无歧义的稳定标量。
def _identity_key(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


# LLM: 只复刻原 _same_* 的字符串等值格式，不展开路径、不推导父根、不生成或继承授权。
# 函数用途: 规范化原允许写根列表并排除任务自身内部目录，供索引比较身份。
def _write_roots_key(values, *, exclude="") -> str:
    internal = text_value(exclude)
    internal = internal if internal == "/" else internal.rstrip("/")
    roots = set()
    for value in values or []:
        text = text_value(value)
        root = text if text == "/" else text.rstrip("/")
        if root and root != internal:
            roots.add(root)
    return _identity_key(sorted(roots))


# LLM: 原幂等展示语义只把编号通用角色归同一类；用户自定义名仍按 casefold 精确等值。
# 函数用途: 为幂等查找生成不混淆自定义名的带类型展示身份。
def _display_identity(value) -> str:
    name = text_value(value).casefold()
    match = re.fullmatch(r"agent-d\d+-([a-z0-9_-]+)-\d+", name)
    generic_roles = {"worker", "general", "researcher", "writer", "tester", "bug-finder", "coordinator", "leaf-worker"}
    return _identity_key(["system"] if match and match[1] in generic_roles else ["name", name])


def _stop_obligation_state(task) -> tuple[int, float]:
    """仅当任务状态、活跃执行轮、全部 runner 会话及取消记录均有正面合法退出证明时才退休（stop_open=0），并保留最高退出水位。"""
    task_id = getattr(task, "id", None)
    if type(task_id) is not str or not task_id:
        return 1, 0.0
    if not task_status_in(getattr(task, "status", ""), SUBAGENT_ENDED_STATUSES):
        return 1, 0.0
    active_attempt = getattr(task, "runner_active_attempt_id", "")
    if type(active_attempt) is not str or active_attempt:
        return 1, 0.0
    attrs = getattr(task, "attributes", None)
    if attrs is not None and not isinstance(attrs, dict):
        return 1, 0.0
    attrs = attrs or {}
    # 缺权威的逻辑取消已发表，物理退出、工具或 PTY 仍待同代确认。
    if "orphan_stop_pending" in attrs:
        return 1, 0.0
    raw_history = attrs.get("runner_session_history")
    if raw_history is not None and not isinstance(raw_history, list):
        return 1, 0.0
    current = attrs.get("runner_session")
    sessions = [*(raw_history or []), *([current] if current is not None else [])]
    max_exit = 0.0
    for session in sessions:
        if (not isinstance(session, dict) or session.get("run_id") != task_id
                or type(session.get("session_id")) is not str or not session["session_id"]
                or type(session.get("attempt_id", "")) is not str
                or session.get("status") not in {"completed", "failed"}):
            return 1, 0.0
        start = session.get("started_at")
        ended = session.get("ended_at")
        if (type(start) not in (int, float) or not math.isfinite(start) or start <= 0
                or type(ended) not in (int, float) or not math.isfinite(ended) or ended <= 0
                or ended < start):
            return 1, 0.0
        if ended > max_exit:
            max_exit = float(ended)
    cancel = attrs.get("cancel_subagents")
    if cancel is not None and not isinstance(cancel, dict):
        return 1, 0.0
    if isinstance(cancel, dict):
        abandoned = cancel.get("abandoned_attempt_id", "")
        if type(abandoned) is not str:
            return 1, 0.0
        cancelled_at = cancel.get("cancelled_at", 0)
        if cancelled_at is not None:
            if type(cancelled_at) not in (int, float) or not math.isfinite(cancelled_at):
                return 1, 0.0
            if cancelled_at > max_exit:
                max_exit = float(cancelled_at)
    last_attempt = getattr(task, "runner_last_attempt_at", 0.0)
    task_ended = getattr(task, "ended_at", 0.0)
    if last_attempt is not None and (type(last_attempt) not in (int, float) or not math.isfinite(last_attempt)):
        return 1, 0.0
    if task_ended is not None and (type(task_ended) not in (int, float) or not math.isfinite(task_ended)):
        return 1, 0.0
    if task_ended and task_ended > max_exit:
        max_exit = float(task_ended)
    if not sessions and last_attempt and last_attempt > 0:
        if not (task_ended and task_ended > 0):
            return 1, 0.0
        if last_attempt > max_exit:
            max_exit = float(last_attempt)
    return 0, max_exit


def _normalize_stop_selections(selections) -> list[tuple[str, set[str], str, int | None]]:
    items: list[tuple[str, set[str], str, int | None]] = []
    if isinstance(selections, Mapping):
        raw_items = [
            (str(root_key), entry[0], entry[1], entry[2])
            for root_key, entry in sorted(selections.items())
        ]
    else:
        raw_items = []
        for entry in selections:
            if len(entry) == 4:
                root_key, scope_ids, request_key, epoch = entry
            elif len(entry) == 3:
                scope_ids, request_key, epoch = entry
                root_key = str(request_key or "")
            else:
                raise ValueError("invalid stop selection entry")
            raw_items.append((str(root_key), scope_ids, request_key, epoch))
    for root_key, scope_ids, request_key, epoch in raw_items:
        scopes = {text_value(item) for item in scope_ids if text_value(item)}
        req = text_value(request_key)
        if not scopes and not req:
            continue
        items.append((root_key or req, scopes, req, epoch))
    return items


def _chunked_values(values: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


def _stop_scope_root_maps(
    normalized: Sequence[tuple[str, set[str], str, int | None]],
) -> tuple[dict[str, list[tuple[str, int | None]]], dict[str, list[tuple[str, int | None]]]]:
    lineage_to_roots: dict[str, list[tuple[str, int | None]]] = {}
    request_to_roots: dict[str, list[tuple[str, int | None]]] = {}
    for root_key, scope_ids, request_key, epoch in normalized:
        entry = (root_key, epoch)
        for scope in sorted(scope_ids):
            lineage_to_roots.setdefault(scope, []).append(entry)
        if request_key:
            request_to_roots.setdefault(request_key, []).append(entry)
    return lineage_to_roots, request_to_roots


def _filter_extra_candidates_by_runs_and_epoch(
    db,
    candidates: Sequence[tuple[str, str, str]],
    lineage_to_roots: Mapping[str, Sequence[tuple[str, int | None]]],
    request_to_roots: Mapping[str, Sequence[tuple[str, int | None]]],
) -> dict[str, set[str]]:
    if not candidates:
        return {}
    unique_run_ids = sorted({run_id for _, _, run_id in candidates})
    run_epochs: dict[str, int | None] = {}
    uses_rt = getattr(db, "uses_runtime_db", False)
    for id_chunk in _chunked_values(unique_run_ids, 400):
        marks = ",".join("?" for _ in id_chunk)
        if uses_rt:
            rows = db.execute(
                f"SELECT run_id, audit_epoch FROM run_runs WHERE root_key=? AND run_id IN ({marks})",
                [db.root_key, *id_chunk],
            )
        else:
            rows = db.execute(
                f"SELECT run_id, audit_epoch FROM runs WHERE run_id IN ({marks})",
                list(id_chunk),
            )
        for run_id, audit_epoch in rows:
            run_epochs[run_id] = audit_epoch
    matched: dict[str, set[str]] = {}
    for scope_id, kind, run_id in candidates:
        if run_id not in run_epochs:
            continue
        run_epoch = run_epochs[run_id]
        scope_map = lineage_to_roots if kind == "lineage" else request_to_roots
        for root_key, epoch in scope_map.get(scope_id, ()):
            if epoch is None or run_epoch == epoch:
                matched.setdefault(root_key, set()).add(run_id)
    return matched


def _resolve_extra_run_ids_in_tx(
    db,
    lineage_to_roots: Mapping[str, Sequence[tuple[str, int | None]]],
    request_to_roots: Mapping[str, Sequence[tuple[str, int | None]]],
    extras_set: frozenset[str],
    *,
    deadline: float | None = None,
) -> dict[str, set[str]]:
    """一次批查询完成全部目标根与宿主额外 run_id 集合的双向自适应交集，避免逐根逐 ID 重扫。"""
    if not extras_set:
        return {}
    lineage_scopes = sorted(lineage_to_roots)
    request_scopes = sorted(request_to_roots)
    scope_count = len(lineage_scopes) + len(request_scopes)
    if scope_count == 0:
        return {}
    uses_rt = getattr(db, "uses_runtime_db", False)
    rk = getattr(db, "root_key", "") if uses_rt else ""

    # 快速路径：当额外 ID 远多于目标根时，先按主键有界探查目标根成员（上限 512 行）；
    # 若完整目标历史 <= 512 行，直接在内存与 extras_set 求交，仅需 1–2 条 SQL，与宿主活跃数无关。
    if len(extras_set) > scope_count:
        probed: list[tuple[str, str, str]] = []
        probe_budget = 512
        truncated = False
        for kind, scopes in (("lineage", lineage_scopes), ("request", request_scopes)):
            if not scopes or truncated:
                continue
            for scope_chunk in _chunked_values(scopes, 400):
                remaining = probe_budget - len(probed)
                if remaining < 0:
                    truncated = True
                    break
                marks = ",".join("?" for _ in scope_chunk)
                if uses_rt:
                    rows = db.execute(
                        f"SELECT m.scope_id, m.run_id FROM run_membership m "
                        f"WHERE m.root_key=? AND m.scope_id IN ({marks}) AND m.kind=? LIMIT ?",
                        [rk, *scope_chunk, kind, remaining + 1],
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"SELECT m.scope_id, m.run_id FROM membership m "
                        f"WHERE m.scope_id IN ({marks}) AND m.kind=? LIMIT ?",
                        [*scope_chunk, kind, remaining + 1],
                    ).fetchall()
                if len(rows) > remaining:
                    truncated = True
                    break
                for scope_id, run_id in rows:
                    probed.append((scope_id, kind, run_id))
        if not truncated:
            candidates = [(scope_id, kind, run_id) for scope_id, kind, run_id in probed if run_id in extras_set]
            return _filter_extra_candidates_by_runs_and_epoch(db, candidates, lineage_to_roots, request_to_roots)

    # 大目标历史或小额外集路径：强制按 run_id 覆盖索引分批（400/批）一次映射到全部目标根，
    # 避免 SQLite MULTI-INDEX OR 展开为 400×60 笛卡尔查找，且绝不逐根重扫。
    extras = sorted(extras_set)
    if uses_rt:
        index_hint = "INDEXED BY idx_run_membership_run_scope"
    else:
        has_covering = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='membership_run_scope'",
        ).fetchone() is not None
        index_hint = "INDEXED BY membership_run_scope" if has_covering else "INDEXED BY membership_run"
    lineage_chunks = list(_chunked_values(lineage_scopes, 400)) if lineage_scopes else []
    request_chunks = list(_chunked_values(request_scopes, 400)) if request_scopes else []
    scope_batches: list[tuple[Sequence[str], Sequence[str]]] = []
    pair_count = max(len(lineage_chunks), len(request_chunks))
    for idx in range(pair_count):
        scope_batches.append((
            lineage_chunks[idx] if idx < len(lineage_chunks) else (),
            request_chunks[idx] if idx < len(request_chunks) else (),
        ))
    candidates = []
    for id_chunk in _chunked_values(extras, 400):
        if deadline is not None and time.time() >= deadline:
            raise SubagentRunIndexUnavailable(
                "stop candidate extra resolution reached deadline",
                stop_backfill_pending=True,
            )
        id_marks = ",".join("?" for _ in id_chunk)
        for lin_chunk, req_chunk in scope_batches:
            clauses: list[str] = []
            params: list[object] = ([rk, *id_chunk] if uses_rt else list(id_chunk))
            if lin_chunk:
                lin_marks = ",".join("?" for _ in lin_chunk)
                clauses.append(f"(m.kind='lineage' AND m.scope_id IN ({lin_marks}))")
                params.extend(lin_chunk)
            if req_chunk:
                req_marks = ",".join("?" for _ in req_chunk)
                clauses.append(f"(m.kind='request' AND m.scope_id IN ({req_marks}))")
                params.extend(req_chunk)
            if not clauses:
                continue
            if uses_rt:
                sql = (
                    f"SELECT m.scope_id, m.kind, m.run_id FROM run_membership m {index_hint} "
                    f"WHERE m.root_key=? AND m.run_id IN ({id_marks}) AND ({' OR '.join(clauses)})"
                )
            else:
                sql = (
                    f"SELECT m.scope_id, m.kind, m.run_id FROM membership m {index_hint} "
                    f"WHERE m.run_id IN ({id_marks}) AND ({' OR '.join(clauses)})"
                )
            candidates.extend(db.execute(sql, params).fetchall())
    return _filter_extra_candidates_by_runs_and_epoch(db, candidates, lineage_to_roots, request_to_roots)


def _select_sorted_root_prefix(
    db,
    normalized: Sequence[tuple[str, set[str], str, int | None]],
    *,
    window_start: float | None,
    limit: int,
    excluded: frozenset[str],
    extra_matches: Mapping[str, set[str]],
) -> StopCandidateSelection:
    """真正超限时按有序根计算精确可容纳前缀，超额根及后续根全部标记 overflow_roots，绝不截断报完成。"""
    uses_rt = getattr(db, "uses_runtime_db", False)
    db_rk = getattr(db, "root_key", "") if uses_rt else ""
    unique_ids: set[str] = set()
    counted_new: set[str] = set()
    by_root: dict[str, tuple[str, ...]] = {}
    overflow_roots: set[str] = set()
    exceeded = False

    for root_key, scope_ids, request_key, epoch in normalized:
        if exceeded:
            overflow_roots.add(root_key)
            continue
        root_ids: set[str] = set()
        trial_new: set[str] = set(counted_new)
        root_overflow = False

        def add_candidate(run_id: str) -> bool:
            root_ids.add(run_id)
            if run_id not in excluded:
                trial_new.add(run_id)
                if len(trial_new) > limit:
                    return True
            return False

        keys = [(scope, "lineage") for scope in sorted(scope_ids)]
        if request_key:
            keys.append((request_key, "request"))
        for scope, kind in keys:
            if uses_rt:
                open_sql = (
                    "SELECT s.run_id FROM run_stop_obligations s INDEXED BY idx_run_stop_obligations_open "
                    "JOIN run_runs r ON r.root_key=s.root_key AND r.run_id=s.run_id "
                    "WHERE s.root_key=? AND s.scope_id=? AND s.kind=? AND s.stop_open=1"
                )
                open_args: list[object] = [db_rk, scope, kind]
            else:
                open_sql = (
                    "SELECT s.run_id FROM stop_obligations s INDEXED BY stop_obligations_open "
                    "JOIN runs r ON r.run_id=s.run_id "
                    "WHERE s.scope_id=? AND s.kind=? AND s.stop_open=1"
                )
                open_args = [scope, kind]
            if epoch is not None:
                open_sql += " AND r.audit_epoch=?"
                open_args.append(epoch)
            for (run_id,) in db.execute(open_sql, open_args):
                if add_candidate(run_id):
                    root_overflow = True
                    break
            if root_overflow:
                break
            if window_start is not None:
                if uses_rt:
                    exit_sql = (
                        "SELECT s.run_id FROM run_stop_obligations s INDEXED BY idx_run_stop_obligations_exit "
                        "JOIN run_runs r ON r.root_key=s.root_key AND r.run_id=s.run_id "
                        "WHERE s.root_key=? AND s.scope_id=? AND s.kind=? AND s.stop_open=0 "
                        "AND s.stop_exit_at>0 AND s.stop_exit_at>=?"
                    )
                    exit_args: list[object] = [db_rk, scope, kind, window_start]
                else:
                    exit_sql = (
                        "SELECT s.run_id FROM stop_obligations s INDEXED BY stop_obligations_exit "
                        "JOIN runs r ON r.run_id=s.run_id "
                        "WHERE s.scope_id=? AND s.kind=? AND s.stop_open=0 "
                        "AND s.stop_exit_at>0 AND s.stop_exit_at>=?"
                    )
                    exit_args = [scope, kind, window_start]
                if epoch is not None:
                    exit_sql += " AND r.audit_epoch=?"
                    exit_args.append(epoch)
                for (run_id,) in db.execute(exit_sql, exit_args):
                    if add_candidate(run_id):
                        root_overflow = True
                        break
            if root_overflow:
                break
        if not root_overflow:
            for run_id in sorted(extra_matches.get(root_key, ())):
                if add_candidate(run_id):
                    root_overflow = True
                    break
        if root_overflow:
            exceeded = True
            overflow_roots.add(root_key)
        else:
            by_root[root_key] = tuple(sorted(root_ids))
            unique_ids.update(root_ids)
            counted_new = trial_new

    return StopCandidateSelection(
        by_root=by_root,
        unique_run_ids=tuple(sorted(unique_ids)),
        complete=False,
        limit_exceeded=True,
        overflow_roots=frozenset(overflow_roots),
    )


# LLM: 唯一宿主请求范围解析器，保留原 request/task/run 关联和原 Audit 纪元读口，不复制权限逻辑。
# 函数用途: 为容量与请求谱系查询构造同一范围。
def request_selection(agent: object, request_id: str):
    from ....core import _active_audit_run_epoch

    key = str(request_id or "").strip()
    scope_ids = {key}
    current = getattr(agent, "_current_run_params", None)
    if str(getattr(current, "request_id", "") or "").strip() == key:
        attrs = getattr(current, "task_attributes", None)
        if isinstance(attrs, dict):
            scope_ids.add(str(attrs.get("conversation_task_id") or "").strip())
        scope_ids.add(str(getattr(current, "run_id", "") or "").strip())
        scope_ids.add(str(getattr(current, "task_id", "") or "").strip())
    scope_ids.discard("")
    return scope_ids, key, _active_audit_run_epoch(agent, key)


def request_scope_task_matches(task, scope_ids, request_key, epoch):
    """对索引候选核对原任务谱系与执行纪元。"""
    attrs = task.attributes if isinstance(task.attributes, dict) else {}
    lineage = {str(value or "").strip() for value in
               (task.id, task.root_id, task.parent_id, attrs.get("conversation_task_id"))}
    try:
        canonical_epoch = max(0, int(attrs.get("audit_run_epoch") or 0))
    except (TypeError, ValueError):
        canonical_epoch = None
    return (bool(lineage & scope_ids or request_key and str(attrs.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip() == request_key)
            and (epoch is None or epoch == canonical_epoch))
