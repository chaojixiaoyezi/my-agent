# LLM: schema仍是唯一建表权威；结构摘要涵盖SQL/迁移/FTS，显式同线程批次复用连接但不合并各操作事务。
# LLM: coordinator_io只选择更严格短IO，实际scope每次借用绑定且不留source；旧默认guard/迁移/连接缓存保持。
# 模块用途: 管理原SQLite结构与连接，C独立零等待并消费当前原提交门。
from __future__ import annotations

"""owns SQLite connection setup, schema creation, and transactional context helpers.

这个文件只负责 LocalStore 的数据库地基。
建表、打开连接、启用 WAL/外键、处理 FTS5 是否可用，都在这里集中处理。
"""

import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..common.global_write_commit import execute_global_write
from ..common.json_io import append_private_jsonl_records_unlocked, locked_json_path
from ..common.nofollow_fs import ensure_private_dir, tighten_private_dir
from ..io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, sqlite_error_details
from ..io.sqlite_probe import require_plain_sqlite_files
from ..io.sqlite_schema import schema_fingerprint, schema_is_current, stamp_schema
from ..io.sqlite_scope import (
    ensure_private_sqlite_birth,
    scoped_connection,
    sqlite_connection_factory,
)
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard
from .diagnostics import LocalStoreConnectionTimingStack, local_store_stage
from .events import (
    EVENTS_DB_IDENTITY_KEY,
    read_events_db_identity,
    rotate_event_jsonl_if_due_unlocked,
    write_event_segment_manifest_unlocked,
)

logger = logging.getLogger(__name__)

# LLM: ensure_private_dir 不改已存在目录，而 LocalStore 的被动只读门要求根目录 0700；存量 0755 根会让 TUI/CLI 的
#   子代理树与时间线读取永久被拒。写端每次打开只收紧本人拥有的根（no-follow、不放松），失败只记日志不阻断原写入。
# 函数用途: 把 LocalStore 根目录的存量宽权限收敛为 0700，并留下可核对的结构化日志。
def _converge_store_root_permissions(root) -> None:
    try:
        previous = tighten_private_dir(root)
    except OSError as exc:
        logger.warning("LOCAL_STORE_PERMISSION_UNCONVERGED error_type=%s next_action=以本地存储属主身份把根目录权限改为 0700",
                       type(exc).__name__)
        return
    if previous is not None:
        logger.warning("LOCAL_STORE_PERMISSION_CONVERGED old_mode=%s new_mode=0o700", oct(previous))


# 串行化本进程的新库出生，硬链接被拒时也只对尚未发表的库创建并关闭 FD。
_SQLITE_BIRTH_LOCK = threading.Lock()
# 有界维护只收紧本上下文连接的锁等待，不改变普通业务30秒合同。
_LOCAL_CONNECTION_TIMEOUT = ContextVar("local_store_connection_timeout", default=30.0)

# FTS5 records 索引的 schema 版本。中文检索失灵根因:默认 unicode61 把一整段汉字
# 当作 1 个 token(实测 sqlite 3.53 下 '记忆推送模式...' 整串=单 token),子串/词
# 永远 MATCH 不中,FTS5 对中文形同虚设(只能靠 LIKE 兜底,零排序、只扫 preview)。
# v2 改用 fts5 自带的 'trigram' 分词器(逐字三元组,子串可命中,零外部依赖)。
# 版本号变了就 DROP+重建 records_fts 并由 maintenance.rebuild_fts 回填正文。
_FTS_SCHEMA_VERSION = "2"
_FTS_SCHEMA_VERSION_KEY = "records_fts_schema_version"
_FTS_ACTIVE_COMPLETE_KEY = "records_fts_active_complete"
FTS_ROWID_ALIGNED_KEY = "records_fts_rowid_aligned"
LOCAL_DB_EPOCH_KEY = "local_db_epoch"
# trigram:子串级中文检索的关键。代价:① 查询 token 需 >=3 字符才可能命中
# (1-2 字查询由 search() 的 LIKE 兜底,已有逻辑);② 索引体积略增。
_FTS_TOKENIZE = "trigram"

_BASE_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS records (
        id TEXT PRIMARY KEY,
        source_type TEXT NOT NULL,
        source_id TEXT NOT NULL,
        title TEXT NOT NULL,
        content_path TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        content_preview TEXT NOT NULL DEFAULT '',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        visibility TEXT NOT NULL DEFAULT 'private',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_records_source
    ON records(source_type, source_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_records_updated
    ON records(updated_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_records_source_updated_id
    ON records(source_type, updated_at DESC, id DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        record_id TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    """,
)

# LLM: S2-1：本库事件身份只在缺行时生成一次随机值，之后不变；随结构摘要变化，存量库下次打开时补一次，不需要迁移。
#   任何不带走全部事件行的重建都必须换新身份，否则封存段会被"同一身份下已不在表中"误证明为可删。
_EVENTS_IDENTITY_SQL = (
    f"INSERT OR IGNORE INTO metadata(key, value) VALUES ('{LOCAL_DB_EPOCH_KEY}', '1')",
    f"INSERT OR IGNORE INTO metadata(key, value) VALUES ('{EVENTS_DB_IDENTITY_KEY}', lower(hex(randomblob(16))))",
)

_TASK_REGISTRY_SQL = (
    """
    CREATE TABLE IF NOT EXISTS task_registry (
        task_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL,
        goal TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_registry_session ON task_registry(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_registry_user ON task_registry(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_registry_status ON task_registry(status)",
    "CREATE INDEX IF NOT EXISTS idx_task_registry_updated ON task_registry(updated_at)",
    """
    INSERT INTO metadata(key, value)
    VALUES('task_registry_enabled', 'true')
    ON CONFLICT(key) DO UPDATE SET value=excluded.value
    """,
)

_CONTROL_PLANE_SQL = (
    # R1：旧 agent_runs 投影改名 legacy_agent_runs（3.txt R1 迁移顺序：新旧不得
    # 同名双权威——权威 agent_runs 现属 owner runtime.db）。新库直接建新名，
    # 旧库经 _migrate_legacy_agent_runs_rename 数据保留改名。
    """
    CREATE TABLE IF NOT EXISTS legacy_agent_runs (
        run_id TEXT PRIMARY KEY,
        root_task_id TEXT NOT NULL,
        parent_run_id TEXT NOT NULL DEFAULT '',
        depth INTEGER NOT NULL DEFAULT 0,
        role TEXT NOT NULL DEFAULT '',
        agent_name TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        progress REAL NOT NULL DEFAULT 0,
        current_step TEXT NOT NULL DEFAULT '',
        latest_summary TEXT NOT NULL DEFAULT '',
        workspace_path TEXT NOT NULL DEFAULT '',
        checkpoint_ref TEXT NOT NULL DEFAULT '',
        latest_compact_ref TEXT NOT NULL DEFAULT '',
        compact_count INTEGER NOT NULL DEFAULT 0,
        heartbeat_at REAL NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_root ON legacy_agent_runs(root_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_parent ON legacy_agent_runs(parent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON legacy_agent_runs(status)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_updated ON legacy_agent_runs(updated_at)",
    """
    CREATE TABLE IF NOT EXISTS task_rollups (
        task_id TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT '',
        progress REAL NOT NULL DEFAULT 0,
        running_agents INTEGER NOT NULL DEFAULT 0,
        blocked_agents INTEGER NOT NULL DEFAULT 0,
        completed_agents INTEGER NOT NULL DEFAULT 0,
        failed_agents INTEGER NOT NULL DEFAULT 0,
        latest_summary TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_rollups_updated ON task_rollups(updated_at)",
)

_RUNTIME_GATE_LEDGER_SQL = (
    """
    CREATE TABLE IF NOT EXISTS runtime_gate_ledger (
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        operation_id TEXT NOT NULL,
        tool TEXT NOT NULL DEFAULT '',
        parameters_json TEXT NOT NULL DEFAULT '{}',
        runtime_gate_json TEXT NOT NULL DEFAULT '{}',
        idempotency_key TEXT NOT NULL DEFAULT '',
        args_hash TEXT NOT NULL DEFAULT '',
        approval_id TEXT NOT NULL DEFAULT '',
        result_ref TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(run_id, operation_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_run ON runtime_gate_ledger(run_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_task ON runtime_gate_ledger(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_gate_ledger_idem ON runtime_gate_ledger(run_id, idempotency_key)",
)

_TOOL_OPERATIONS_SQL = (
    """
    CREATE TABLE IF NOT EXISTS tool_operations (
        owner_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        operation_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        args_hash TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        idempotency_scope TEXT NOT NULL,
        idempotency_namespace TEXT NOT NULL,
        status TEXT NOT NULL,
        holder_id TEXT NOT NULL,
        holder_host TEXT NOT NULL DEFAULT '',
        holder_pid INTEGER NOT NULL DEFAULT 0,
        holder_process_start_token TEXT NOT NULL DEFAULT '',
        generation INTEGER NOT NULL DEFAULT 1,
        lease_expires_at REAL NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}',
        error_code TEXT NOT NULL DEFAULT '',
        unknown_reason TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL NOT NULL DEFAULT 0,
        attempt_id TEXT NOT NULL DEFAULT '',
        first_dispatch_at REAL,
        component_receipts_json TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY(owner_id, run_id, operation_id)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_operations_business_key
    ON tool_operations(owner_id, idempotency_namespace, idempotency_key)
    WHERE idempotency_scope = 'business' AND idempotency_key <> ''
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_run ON tool_operations(owner_id, run_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_status ON tool_operations(owner_id, status, updated_at)",
)


_TOOL_OPERATION_COLUMN_SQL = (
    ("attempt_id", "ALTER TABLE tool_operations ADD COLUMN attempt_id TEXT NOT NULL DEFAULT ''"),
    ("first_dispatch_at", "ALTER TABLE tool_operations ADD COLUMN first_dispatch_at REAL"),
    ("component_receipts_json", "ALTER TABLE tool_operations ADD COLUMN component_receipts_json TEXT NOT NULL DEFAULT '[]'"),
)


# 围栏存在时才登记库路径；平时读取空字典，不访问磁盘或获取领域锁。
_shadow_fences: dict[Path, tuple[threading.Event, float]] = {}

# 跨进程代次锁繁忙时的有界轮询间隔。
SHADOW_FENCE_RETRY_SECONDS = 0.05


# LLM: 已租出的连接照常归还；这里只延迟新租约，避免围栏等待已持租约的调用者。
# 函数用途: 等待本进程针对该库的显式切换围栏。
def _wait_for_local_shadow_fence(db_path):
    fence = _shadow_fences.get(Path(os.path.abspath(db_path))) if _shadow_fences else None
    if fence is None:
        return
    released, deadline = fence
    if not released.wait(max(0.0, deadline - time.monotonic())):
        raise RuntimeDatabaseDeferred("local_store_shadow_fence_timeout", effect_outcome="not_started")
    return deadline


# LLM: 只重试取得连接之前的明确延期；进入业务体后原样传播错误，绝不重放事务。
# 函数用途: 将本进程等待与跨进程代次冲突后的窄重试接入原连接入口。
@contextmanager
def _shadow_aware_connection(path, open_connection):
    retry_deadline = None
    with ExitStack() as stack:
        while True:
            waited_until = _wait_for_local_shadow_fence(path)
            if waited_until is not None:
                retry_deadline = waited_until
            try:
                lease = stack.enter_context(open_connection())
            except (RuntimeDatabaseDeferred, ProjectionReadUnavailableError, FileNotFoundError) as error:
                reason = getattr(error, "reason", "")
                if isinstance(error, FileNotFoundError) or reason in {
                    "generation_busy", "local_store_shadow_switch_pending", "projection_file_missing",
                }:
                    from .shadow_rebuild import _active_fence_seconds

                    remaining = _active_fence_seconds(path)
                    if remaining <= 0:
                        raise
                    limit = time.monotonic() + remaining
                    retry_deadline = limit if retry_deadline is None else min(limit, retry_deadline)
                elif retry_deadline is None or reason not in {"projection_generation_changed", "sqlite_read_busy"}:
                    raise
                # 回到连接入口时，首批等待者可能同时创建新代 WAL；只在原围栏预算内重试。
                remaining = retry_deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(remaining, SHADOW_FENCE_RETRY_SECONDS))
            else:
                break
        yield lease


# LLM: 缺失主库在进程锁内双查并以 0600 出生；只收紧现存 sidecar，不开关活文件 FD、不改 umask、不删库。
# 函数用途: 保证本地数据库及 WAL/SHM 私有，缺失附属文件不创建。
def _private_sqlite_files(path, *, create=False):
    # Never open/close an fd on an existing db/-wal/-shm: POSIX close() drops this process's SQLite locks.
    if create and not os.path.lexists(path):
        with _SQLITE_BIRTH_LOCK:
            if not os.path.lexists(path):
                # 主库只在切换中途可能暂缺；此时不能把暂缺解释为首次建库。
                from .shadow_rebuild import _shadow_switch_unsettled

                if _shadow_switch_unsettled(path):
                    raise RuntimeDatabaseDeferred("local_store_shadow_switch_pending", effect_outcome="not_started")
                _create_private_sqlite_file(path)
    for suffix in ("", "-wal", "-shm"):
        target = path.with_name(path.name + suffix)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            if create and not suffix:
                raise
            continue
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("SQLite storage must be a regular file")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(target, 0o600)


# 函数用途: 沿共用未发表出生协议创建主库，禁用公开O_EXCL后close的权限降级分支。
def _create_private_sqlite_file(path):
    ensure_private_sqlite_birth(path)


_LOCAL_MIGRATION_SQL = ("ALTER TABLE agent_runs RENAME TO legacy_agent_runs",)
_FTS_TABLE_SQL = "CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(id UNINDEXED, title, content, tokenize='{tokenizer}')"
_FTS_DROP_SQL = "DROP TABLE IF EXISTS records_fts"
_FTS_REBUILD_PENDING_KEY = "records_fts_rebuild_pending"
_LOCAL_STATE_SQL = "INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"


# LLM: 只读取目标库的独立状态键，结构摘要不能代替 FTS 可用性或回填完成状态。
# 函数用途: 读取一个结构化初始化状态，不缓存用户正文。
def _read_local_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row is not None else None


# LLM: 状态写入必须在调用方事务中提交；SQL 文本也纳入结构指纹。
# 函数用途: 保存可恢复的 FTS 版本或回填状态。
def _write_local_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(_LOCAL_STATE_SQL, (key, value))


def _fts_active_complete(conn: sqlite3.Connection) -> bool:
    values = dict(conn.execute("SELECT key,value FROM metadata WHERE key IN (?, ?)",
        (_FTS_ACTIVE_COMPLETE_KEY, _FTS_REBUILD_PENDING_KEY)).fetchall())
    if _FTS_ACTIVE_COMPLETE_KEY in values:
        return values[_FTS_ACTIVE_COMPLETE_KEY] == 'true'
    # 旧完整active没有coverage键；旧失败回填的pending不能被当成完整。
    return values.get(_FTS_REBUILD_PENDING_KEY) != 'true'


def _remember_fts_active_coverage(conn: sqlite3.Connection) -> None:
    if _read_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY) is None:
        _write_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY, 'true' if _fts_active_complete(conn) else 'false')


# LLM: 数字版本只能向前迁移；遇到旧程序不认识的非数字版本也保留，不能为了指纹失配降级投影。
# 函数用途: 判断已有 FTS 是否超出当前程序可安全迁移的版本。
def _newer_fts_version(stored: str | None) -> bool:
    if stored is None or stored == _FTS_SCHEMA_VERSION:
        return False
    if not stored.isdecimal():
        return True
    return _FTS_SCHEMA_VERSION.isdecimal() and int(stored) > int(_FTS_SCHEMA_VERSION)


# LLM: 摘要包含全部建表、迁移及 FTS 声明，开关/分词器变化不沿用旧结构；只计算，不访问用户数据。
# 函数用途: 自动计算 LocalStore 当前结构版本，不需手工递增版本号。
def _local_schema_fingerprint(enable_fts: bool) -> str:
    return schema_fingerprint((
        _BASE_SCHEMA_SQL, _EVENTS_IDENTITY_SQL, _TASK_REGISTRY_SQL, _CONTROL_PLANE_SQL,
        _RUNTIME_GATE_LEDGER_SQL, _TOOL_OPERATIONS_SQL, _LOCAL_MIGRATION_SQL,
        _TOOL_OPERATION_COLUMN_SQL,
        enable_fts, _FTS_TABLE_SQL, _FTS_DROP_SQL, _FTS_SCHEMA_VERSION, _FTS_TOKENIZE,
        sqlite3.sqlite_version, _LOCAL_STATE_SQL, _FTS_REBUILD_PENDING_KEY, _FTS_SCHEMA_VERSION_KEY,
    ))


# LLM: 结构摘要不替代实例 FTS 状态；只读实际虚表验证本 SQLite 能使用它，无 FTS 时保持 LIKE 兜底。
# 函数用途: 跳过建表时仍恢复正确的全文索引可用性。
def _existing_fts_available(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT id FROM records_fts LIMIT 0")
        return True
    except sqlite3.OperationalError:
        return False


# LLM: 初始化按库内摘要跳过且恢复FTS实例状态；完整迁移与盖章同事务，有界批次只优化连接生命周期。
# LLM: C仅固定初始化/事务叶复用原global scope，所有source/callback只在当前借用栈，不新增上下文或状态权威。
# 类用途: 管理原schema与连接，确保旧库迁移和C每次末写来源都准确。
class LocalStoreSchemaMixin:

    # LLM: 建目录/建表会写盘，摘要命中时只读取 FTS 状态；原正文回填仍在 schema 事务外执行。
    # LLM: C分支只保存IO策略，实际出生/DDL依当前原scope；默认分支及完整schema guard不变。
    # 函数用途: 首次或变化时按原schema迁移，C的扫描回填另在事务外准备。
    def _init_schema(self) -> None:
        if self.coordinator_io:
            return self._init_coordinator_schema()
        ensure_private_dir(self.root)
        _converge_store_root_permissions(self.root)
        ensure_private_dir(self.files_dir)
        ensure_private_dir(self.events_path.parent)
        # 结构指纹只证明 DDL 完成；回填标记独立持久化，失败重开仍会重试。
        self._fts_needs_rebuild = False
        fingerprint = _local_schema_fingerprint(self.enable_fts)
        with self._connection() as conn:
            self._ensure_schema(conn, fingerprint)
            if not self.enable_fts and _read_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY) != 'false':
                _write_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY, 'false')
                conn.commit()
            # S2-1：库内身份不变，构造时读一次；轮转写 manifest 时不再为它查库。
            self._events_db_identity = read_events_db_identity(conn)
        # 正文重建仅由正式维护按持久job续作；构造不能同步遍历旧库。

    # LLM: 写锁内复查命中需结束本初始化事务；仅实际安装者返回True，避免重复迁移或报警。
    # 函数用途: 在同一事务完成需要的建表与迁移，或者只恢复 FTS 实例状态。
    def _ensure_schema(self, conn: sqlite3.Connection, fingerprint: str) -> bool:
        if schema_is_current(conn, fingerprint) and self._restore_fts_state(conn):
            return False
        conn.execute("BEGIN IMMEDIATE")
        if schema_is_current(conn, fingerprint) and self._restore_fts_state(conn):
            conn.rollback()
            return False
        self._execute_schema(conn, _BASE_SCHEMA_SQL)
        self._execute_schema(conn, _EVENTS_IDENTITY_SQL)
        self._migrate_legacy_agent_runs_rename(conn)
        self._execute_schema(conn, _TASK_REGISTRY_SQL)
        self._execute_schema(conn, _CONTROL_PLANE_SQL)
        self._execute_schema(conn, _RUNTIME_GATE_LEDGER_SQL)
        self._execute_schema(conn, _TOOL_OPERATIONS_SQL)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_operations)")}
        for name, statement in _TOOL_OPERATION_COLUMN_SQL:
            if name not in columns:
                conn.execute(statement)
        fts_initialized = not self.enable_fts
        if self.enable_fts:
            fts_initialized = self._init_fts_schema(conn)
        else:
            self._fts_available = False
            _write_local_state(conn, _FTS_REBUILD_PENDING_KEY, "true")
            _write_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY, "false")
        self._restore_fts_state(conn)
        if fts_initialized:
            stamp_schema(conn, fingerprint)
        conn.commit()
        return True

    # LLM: 即使 DDL 已完成也独立读取虚表及待回填键，避免吞掉上次初始化后的回填失败。
    # 函数用途: 恢复三个独立事实：配置开启、索引可读、正文待回填。
    def _restore_fts_state(self, conn: sqlite3.Connection) -> bool:
        self._fts_available = self.enable_fts and _existing_fts_available(conn)
        states = dict(conn.execute("SELECT key,value FROM metadata WHERE key IN (?, ?)",
                                   (_FTS_REBUILD_PENDING_KEY, FTS_ROWID_ALIGNED_KEY)).fetchall())
        self._fts_needs_rebuild = states.get(_FTS_REBUILD_PENDING_KEY) == "true"
        if self._fts_available and (self._fts_needs_rebuild or states.get(FTS_ROWID_ALIGNED_KEY) != "true"):
            try:
                from .fts_upgrade import note_active_store
                note_active_store(self.db_path)
            except Exception:  # noqa: BLE001 可丢提示不影响原构造和业务写入。
                pass
        return not self.enable_fts or self._fts_available

    # LLM: 只能与实际回填在同一事务内清标记，失败/中断 rollback 后重开仍待回填。
    # 函数用途: 由维护器在成功回填提交前记下完成状态。
    def _record_fts_rebuild_complete(self, conn: sqlite3.Connection) -> None:
        _write_local_state(conn, _FTS_REBUILD_PENDING_KEY, "false")
        _write_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY, "true")

    # LLM: 本迁移仅保留数据改名，SQL 属结构摘要；调用方持写事务，不能同时建立新旧同名权威。
    # 函数用途: 把旧投影表改名，与 runtime.db 的真实运行表区分。
    def _migrate_legacy_agent_runs_rename(self, conn: sqlite3.Connection) -> None:
        """数据保留迁移：旧投影表 agent_runs → legacy_agent_runs。

        权威 agent_runs 现属 owner runtime.db，投影库不得再用同名表（R1 新旧
        不得同名双权威）。已有库执行一次 ALTER TABLE RENAME（索引随表保留），
        新库无旧表则跳过，随后 _CONTROL_PLANE_SQL 的 IF NOT EXISTS 建新名。
        """
        has_old = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_runs'"
        ).fetchone()
        has_new = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_agent_runs'"
        ).fetchone()
        if has_old and not has_new:
            self._execute_schema(conn, _LOCAL_MIGRATION_SQL)

    # LLM: 仅执行传入的声明 SQL，调用方持写事务；指纹必须包含这份清单。
    # 函数用途: 按顺序建表和迁移，不自行提交。
    def _execute_schema(self, conn: sqlite3.Connection, statements: tuple[str, ...]) -> None:
        for statement in statements:
            conn.execute(statement)

    # LLM: FTS SQL/分词器/版本都进入结构摘要；失败保留 LIKE 兜底，DDL 与版本写入在原初始化事务内。
    # 函数用途: 创建或升级可重建的全文索引，返回语句是否成功以决定能否盖完成指纹。
    def _init_fts_schema(self, conn: sqlite3.Connection) -> bool:
        try:
            current = self._migrate_fts_schema(conn)
            conn.execute(_FTS_TABLE_SQL.format(tokenizer=_FTS_TOKENIZE))
            self._fts_available = True
            if current:
                self._record_fts_schema_version(conn)
            return True
        except sqlite3.OperationalError:
            self._fts_available = False
            return False

    # LLM: 旧active保持可读；目标分词器只在影子原子发表后盖版本，不在启动清空索引。
    def _migrate_fts_schema(self, conn: sqlite3.Connection) -> bool:
        has_fts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records_fts'"
        ).fetchone()
        if not has_fts:
            needs_rebuild = conn.execute("SELECT 1 FROM records LIMIT 1").fetchone() is not None
            _write_local_state(conn, _FTS_REBUILD_PENDING_KEY, "true" if needs_rebuild else "false")
            _write_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY, 'false' if needs_rebuild else 'true')
            if _read_local_state(conn, FTS_ROWID_ALIGNED_KEY) is not None:
                _write_local_state(conn, FTS_ROWID_ALIGNED_KEY, 'false')
            return True
        stored_version = _read_local_state(conn, _FTS_SCHEMA_VERSION_KEY)
        if _newer_fts_version(stored_version):
            return True
        _remember_fts_active_coverage(conn)
        if stored_version == _FTS_SCHEMA_VERSION:
            return True
        _write_local_state(conn, _FTS_REBUILD_PENDING_KEY, "true")
        return False

    # LLM: 新程序可记录已建好的版本，旧程序不能覆盖新库的版本事实。
    # 函数用途: 保存 FTS 声明版本但不执行降级。
    def _record_fts_schema_version(self, conn: sqlite3.Connection) -> None:
        if not _newer_fts_version(_read_local_state(conn, _FTS_SCHEMA_VERSION_KEY)):
            _write_local_state(conn, _FTS_SCHEMA_VERSION_KEY, _FTS_SCHEMA_VERSION)

    # LLM: 新连接才设PRAGMA；缺records表同空库重装，仅实际安装者报警；作用域外仍为标准短连接。
    # LLM: 默认仍30秒/原缓存工厂；C只用当前scope内独立timeout0短连接，不混入F1连接池。
    # 函数用途: 按实例IO策略打开原库，C出生与WAL均经实际末门。
    def _connect(self) -> sqlite3.Connection:
        if self.coordinator_io:
            return self._local_write(self._connect_coordinator)
        # 只修复缺失的存储根；协调器分支及仍存活的正文/事件文件不变。
        if not self.root.is_dir():
            ensure_private_dir(self.root)
            ensure_private_dir(self.files_dir)
            ensure_private_dir(self.events_path.parent)
        _private_sqlite_files(self.db_path, create=True)
        fresh = os.stat(self.db_path).st_size == 0
        conn = sqlite3.connect(self.db_path, timeout=_LOCAL_CONNECTION_TIMEOUT.get(), factory=sqlite_connection_factory())
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={int(_LOCAL_CONNECTION_TIMEOUT.get() * 1000)}")
            # LLM: 只在尚未建表的空文件启用增量回收；现存数据库绝不在连接时转换。
            if fresh:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as exc:
                if sqlite_error_details(exc).get("category") not in {"busy", "locked"}:
                    raise
            # S2-8：归还不再 checkpoint，WAL 回绕时截到上限。
            conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
            conn.execute("PRAGMA foreign_keys=ON")
            if fresh or not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
            ).fetchone():
                if self._ensure_schema(conn, _local_schema_fingerprint(self.enable_fts)):
                    logger.warning("SQLITE_SCHEMA_REINSTALLED store=local_store path=%s", self.db_path)
            _private_sqlite_files(self.db_path)
            return conn
        except BaseException as exc:
            _retire_coordinator_connection(conn, exc)
            raise

    # LLM: 显式批次只复用同store、同线程连接；嵌套不关闭外层，各写API原有commit/rollback边界不变，异常也释放。
    # LLM: C分支仅保上下文形状、不登记或复用连接，各操作维持独立短事务，默认batch不变。
    # 函数用途: 默认复用原线程批次连接，C不借默认30秒连接。
    @contextmanager
    def connection_batch(self):
        if self.coordinator_io:
            yield
            return
        state = self._connection_local
        if getattr(state, 'connection', None) is not None:
            yield
            return
        with self._connection() as conn:
            state.connection = conn
            try:
                yield
            finally:
                del state.connection

    # LLM: 批次借用连接仍丢弃未提交事务；非批次操作复用当前显式SQLite作用域，否则保持默认短连接。
    # LLM: C仅在活scope内出生短读取连接，门外读取后精确原FD rollback/close不因撤权泄漏；不授权其它mixin新DML。
    # 函数用途: 取得原操作连接，C读取与固定写事务使用不同明确入口。
    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self.coordinator_io:
            with self._coordinator_read_connection() as conn:
                yield conn
            return
        state = getattr(self, '_connection_local', None)
        existing = getattr(state, 'connection', None)
        if existing is not None:
            try:
                yield existing
            finally:
                existing.rollback()
            return
        with LocalStoreConnectionTimingStack() as resources:
            with local_store_stage("local_store_connection_acquire_ms"):
                conn = resources.enter_context(_shadow_aware_connection(self.db_path, lambda: scoped_connection(
                    self.db_path, False, self._connect, admission_wait_seconds=_LOCAL_CONNECTION_TIMEOUT.get())))
            yield conn


    @contextmanager
    def _passive_connection(self) -> Iterator[sqlite3.Connection]:
        """只读现存投影，冷 WAL 不创建侧车，活跃 WAL 固定同一提交视图。"""
        try:
            with _shadow_aware_connection(self.db_path, self._open_passive_connection) as conn:
                # OPT-O4：readonly_sqlite_connection 交出连接前刚做完 verify_read（整条父链、主库与三个侧车的单链接
                #   普通文件、属主、代次锁），到这里的 BEGIN 之间没有 I/O，不再重复 require_plain_sqlite_files。
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                yield conn
        except ProjectionReadUnavailableError as exc:
            original = exc.__cause__
            if not isinstance(original, PermissionError):
                raise
        else:
            return
        # 在处理包装异常的作用域外恢复原权限错误，避免形成循环的异常链。
        raise original


    # 函数用途: 保留被动连接的原路径核验并把等待放在首次打开之前。
    @contextmanager
    def _open_passive_connection(self):
        require_plain_sqlite_files(self.db_path, beneath=self.root)
        with readonly_sqlite_connection(self.db_path, blocking=False, stable_wal_snapshot=True) as conn:
            yield conn

    # 函数用途: 为协调器的非作用域物理连接持有共享代次门，等待发生在原全局写门之外。
    def _coordinator_shadow_guard(self):
        return _shadow_aware_connection(self.db_path, lambda: runtime_db_generation_guard(self.db_path))

    # LLM: 只消费原global scope/window；不保存callback，不给普通W/Count0无条件增加global guard。
    # 函数用途: 将C的固定本地末writer交给当次真实来源，缺源沿原typed拒绝。
    def _local_write(self, operation):
        return execute_global_write(operation, require_scope=True)

    # LLM: 原目录及完整schema算法照用；指纹纯计算在门外，回填仍独立事务且失败保原pending。
    # 函数用途: 为C实例逐固定出生/DDL门初始化原库，不缓存来源或跳过旧库迁移。
    def _init_coordinator_schema(self):
        self._local_write(self._prepare_coordinator_directories)
        self._fts_needs_rebuild = False
        fingerprint = _local_schema_fingerprint(self.enable_fts)
        with self._coordinator_shadow_guard():
            self._local_write(lambda: self._initialize_coordinator_schema(fingerprint))
        # 与普通构造一致：这里只恢复结构事实，不同步回填历史正文。

    # LLM: 只准备原root/files/events父目录，路径来自同Store；不接任意目录或做扫描。
    # 函数用途: 在固定初始化末门内执行原三处目录确保。
    def _prepare_coordinator_directories(self):
        ensure_private_dir(self.root)
        _converge_store_root_permissions(self.root)
        ensure_private_dir(self.files_dir)
        ensure_private_dir(self.events_path.parent)

    # LLM: 此叶只由原短window调用；完整_ensure_schema及原guard/迁移/stamp不复制，清理不覆盖主异常。
    # 函数用途: 用独立零等待连接执行原schema事务并回收原FD。
    def _initialize_coordinator_schema(self, fingerprint):
        conn = self._connect_coordinator()
        primary = None
        try:
            self._ensure_schema(conn, fingerprint)
            if not self.enable_fts and _read_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY) != 'false':
                _write_local_state(conn, _FTS_ACTIVE_COMPLETE_KEY, 'false')
                conn.commit()
            self._events_db_identity = read_events_db_identity(conn)
        except BaseException as exc:
            primary = exc
            raise
        finally:
            _retire_coordinator_connection(conn, primary)

    # LLM: 调用方已在原末window；无F1 factory/cache/batch，只有原WAL/foreign_keys和零等待参数。
    # 函数用途: 创建C的一条独立短连接，设置失败也关闭本次已打开FD。
    def _connect_coordinator(self):
        from ..io.sqlite_pool import open_budgeted_sqlite
        _private_sqlite_files(self.db_path, create=True)
        fresh = os.stat(self.db_path).st_size == 0
        conn = open_budgeted_sqlite(self.db_path, timeout=0.0)
        primary = None
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=0")
            # LLM: 只在尚未建表的空文件启用增量回收；现存数据库绝不在连接时转换。
            if fresh:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as exc:
                if sqlite_error_details(exc).get("category") not in {"busy", "locked"}:
                    raise
            conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
            conn.execute("PRAGMA foreign_keys=ON")
            _private_sqlite_files(self.db_path)
            return conn
        except BaseException as exc:
            primary = exc
            _retire_coordinator_connection(conn, primary)
            raise

    # LLM: 出生由当前源核，读取在门外；退出只回收已打开同一FD，不新连/补账，撤权仍cleanup且保主异常。
    # 函数用途: 为C门外查询或快照准备取得短读取连接。
    @contextmanager
    def _coordinator_read_connection(self):
        with self._coordinator_shadow_guard():
            conn = self._connect()
            primary = None
            try:
                yield conn
            except BaseException as exc:
                primary = exc
                raise
            finally:
                _retire_coordinator_connection(conn, primary)

    # LLM: operation是固定原SQL算法，所有参数/正文已准备；BEGIN/DML/event/commit/cleanup同末门，不能提交门外DML。
    # 函数用途: 对C执行完整原单库本地事务，SQLite锁忙零等待并保真实partial。
    def _coordinator_transaction(self, operation, *, secure_delete=False):
        # LLM: 仅原短window执行本库固定事务，不运输连接到门外；异常先保存再原FD清理。
        # 函数用途: 完成一次BEGIN到commit的本地事务及同连接关闭。
        def commit():
            conn = self._connect_coordinator()
            primary = None
            try:
                if secure_delete:
                    conn.execute("PRAGMA secure_delete=ON")
                conn.execute("BEGIN IMMEDIATE")
                result = operation(conn)
                conn.commit()
                return result
            except BaseException as exc:
                primary = exc
                raise
            finally:
                _retire_coordinator_connection(conn, primary)
        with self._coordinator_shadow_guard():
            return self._local_write(commit)

    # LLM: 原events锁先在门外取得；仅其FD准确出生入末门，flock/身份重试/close仍门外。
    # 函数用途: 为原SQL事件追加预先持有相同JSONL双层锁。
    def _coordinator_events_lock(self):
        return locked_json_path(self.events_path, birth_commit=self._local_write)

    # LLM: 只接受本Store固定events_path且调用方已持原锁；嵌套复用原canonical window，不重取锁或另选来源。
    # 函数用途: 在原SQL INSERT之后按同一事件编码追加已持锁JSONL。
    def _append_coordinator_event_records(self, path, records, *, sort_keys=True):
        if path != self.events_path:
            raise ValueError("local_store_event_path_changed")

        def append():
            # 调用方已持原事件锁，rename 与追加必须同在当次原写门内。
            sealed = rotate_event_jsonl_if_due_unlocked(self.events_path)
            if sealed is not None:
                # S2-1：manifest 同在原写门与原锁内、追加之前写出。
                write_event_segment_manifest_unlocked(sealed, getattr(self, "_events_db_identity", ""))
            return append_private_jsonl_records_unlocked(self.events_path, records, sort_keys=sort_keys)

        return self._local_write(append)


# LLM: 只清理原已打开连接，不新连接、不新增业务DML；rollback/close全部尝试，有主异常时不覆盖其对象。
# 函数用途: 正常或撤权退出时精确归还本次短连接，避免清理中断泄漏FD。
def _retire_coordinator_connection(conn, primary=None):
    cleanup_error = None
    try:
        if conn.in_transaction:
            conn.rollback()
    except BaseException as exc:
        cleanup_error = exc
    try:
        conn.close()
    except BaseException as exc:
        cleanup_error = cleanup_error if cleanup_error is not None else exc
    if primary is None and cleanup_error is not None:
        raise cleanup_error
