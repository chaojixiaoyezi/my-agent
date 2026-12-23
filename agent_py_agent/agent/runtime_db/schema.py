# LLM: C existing_only不切WAL、不建库且独立零等待连接；普通/read_only/F1连接预算和schema唯一实现保持。
# 模块用途: 在原SQLite连接入口区分现存库短提交，不增加schema或迁移分支。
"""Owner runtime.db 权威 schema（3.txt A 节主链）。

表关系（A.4 主链 Task→TaskRun→AgentRun tree→AgentAttempt）：
    tasks 1─N task_runs 1─N agent_runs（parent_agent_run_id 成树，''=root）
                              │  1─N agent_attempts（current pointer 在 agent_runs）
                              ├─1 delegations（child→parent 的 immutable 委托链，A.7）
                              └─1 workspace_bindings（D 节，可读写根集合）
    root_claims：同一 owner 库内唯一物理写根声明（D.5）
    runtime_events：append-only 权威事件流（A.3），agent_events 投影由其重建

与 local_storage（records/agent_runs 投影库）物理隔离：本库是权威，
投影库任何字段不得反向决定权威状态（A.2）。
"""

# LLM: schema 只为 Task 身份和真实执行/工具/投递状态建表；只读连接不得初始化或切 WAL，退役表列不再创建或读取。
#   持久结构摘要由 SQL 与迁移清单自动生成，只跳过相同结构的初始化；显式请求作用域不改变 transaction 的独立提交。
# 模块用途: 创建并幂等迁移 owner 的运行事实表，为只读查询提供禁止写入的连接。

from __future__ import annotations

import itertools
import json
import logging
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from types import EllipsisType

from ..common.strict_json import load_strict_json
from ..contracts.optimization_contracts import require_schema_generation
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, TrackedSQLiteConnection
from ..io.sqlite_schema import schema_fingerprint, schema_is_current, stamp_schema
from ..io.sqlite_scope import (
    current_commit_durability,
    current_connection_scope,
    owns_connection_scope,
    scoped_guarded_connection,
    shareable_open_requested,
    sqlite_connection_factory,
    sqlite_connection_reuse,
    sqlite_connection_scope,
)
from ..observability import health_metrics
from .current_obligations import CURRENT_OBLIGATION_INDEX_SQL
from .identity import runtime_db_identity
from .maintenance import execute_runtime_statement
from .operation_index_contract import TOOL_OPERATION_CREATED_INDEX_SQL
from .recovery_guard import (
    RUNTIME_PARKED_TAG,
    RuntimeDatabaseDeferred,
    _runtime_sqlite_error_details,
    classify_sqlite_operational_error,
    close_runtime_connection,
    guarded_runtime_connect,
    mark_runtime_connection_idle,
    model_read_timeout_ms,
    parked_runtime_facts,
    retire_local_idle_runtime_connections,
    runtime_db_exclusive_owned,
    runtime_db_recovery_error,
    runtime_db_recovery_pending,
    sqlite_attempt_busy_timeout,
)

logger = logging.getLogger(__name__)

SALVAGE_REQUEST_SUFFIX = ".salvage-request"
# 这份账从哪一刻开始有记录（metadata，Unix 秒）。更早开始的事在这里查不到，是结果未知，不是没有开始。旧库没有这一条。
RECORDS_SINCE_KEY = "records_since"
# 坏库抢救不全、丢过记录：值是另存的坏库文件名。告诉本人一次后删掉。
RECORDS_LOST_KEY = "records_lost"
CORRUPTION_RESULT_CODES = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def runtime_db_corruption_details(error: BaseException) -> dict[str, object]:
    details = _runtime_sqlite_error_details(error)
    if details.get("sqlite_primary_code") in CORRUPTION_RESULT_CODES:
        return details
    cleanup = details.get("cleanup_error", {})
    return cleanup if cleanup.get("sqlite_primary_code") in CORRUPTION_RESULT_CODES else {}


def note_runtime_db_corruption(db_path: Path, error: BaseException, *, expected_identity=None) -> None:
    """数值主码触发请求；落盘失败只附诊断，不能掩盖最早的业务/清理异常。"""
    details = runtime_db_corruption_details(error)
    if not details:
        return
    from ..common import json_io
    from ..common.nofollow_fs import read_bytes_beneath

    marker = Path(f"{db_path}{SALVAGE_REQUEST_SUFFIX}")
    try:
        identity = expected_identity or runtime_db_identity(db_path)
        with json_io.locked_json_path(Path(f"{db_path}.recovery-state"), blocking=False):
            if marker.exists():
                raw = read_bytes_beneath(marker.parent, (marker.name,))
                previous = json.loads(raw) if raw and raw.strip() else {}
                if not isinstance(previous, dict):
                    raise ValueError("runtime_db_salvage_marker_invalid")
                if previous.get("identity") == list(identity or ()):
                    return
            json_io.write_private_json_file_atomic_unlocked(marker, {
                "schema": "runtime_db_salvage.v1", "phase": "requested",
                "identity": list(identity or ()), "error": details,
            })
    except (OSError, ValueError) as failure:
        error.sqlite_recovery_error = failure


class _RuntimeReadConnection(TrackedSQLiteConnection):
    def record_lease_error(self, error):
        self._ensure_cursor_tracking()
        if self._lease_error is None:
            self._lease_error = error


def _close_runtime_after_error(conn, original=None):
    mark_runtime_connection_idle(conn, True)
    try:
        close_runtime_connection(conn)
    except BaseException as cleanup:
        if original is None:
            raise
        original.sqlite_cleanup_error = cleanup

# 本段借用用完后把连接停放在哪个标签下；None 时只借别人停放的，没有就新开一条、用完即关，不给冷用户留连接。
_RUNTIME_PARKING_OPENER: ContextVar[object | None] = ContextVar("runtime_db_parking_opener", default=None)


# LLM: 每次新开一条 runtime.db 要核代次、读完整张表清单、设 PRAGMA，约六十次系统调用；停放的连接换线程接着用，借出时复核身份。
#   每库至多停放 SQLITE_PARKED_PER_DB_COUNT 条，闲置到期即关，额度紧时最先被回收。事务、代次核对与错误分型都不变。
# 函数用途: 正在跟这个人打交道的一段（一句话、一次网页请求、一条心跳）用完把连接留下，给下一次借用。
@contextmanager
def park_runtime_connections(opener: object = RUNTIME_PARKED_TAG) -> Iterator[None]:
    token = _RUNTIME_PARKING_OPENER.set(opener)
    try:
        yield
    finally:
        _RUNTIME_PARKING_OPENER.reset(token)


# LLM: 本线程已有自有作用域时不声明停放：借用并入原作用域的那一条，不多占。
# 函数用途: 同上，并让这一段里的借用共用一条物理连接。
@contextmanager
def parked_runtime_connection_reuse(opener: object = RUNTIME_PARKED_TAG) -> Iterator[None]:
    with nullcontext() if owns_connection_scope() else park_runtime_connections(opener), sqlite_connection_reuse():
        yield


#: 每个 owner 的权威库文件名，位于 owner home 根（A.1 唯一 runtime.db）。
RUNTIME_DB_FILENAME = "runtime.db"


# LLM: RuntimeDB 路径唯一落点由 owner home 与固定库名构成，本函数不建库、不迁移；修改须同步 repository 与连接入口。
# 函数用途: 得到本人运行数据库的规范路径。
def runtime_db_path(home_root: Path) -> Path:
    """owner home 根 → 权威库路径。"""
    return Path(home_root) / RUNTIME_DB_FILENAME


def runtime_evidence_paths(home: Path):
    """只跳过从未初始化的存量空库；有日志、换代、读错和空规范库均不能证明无债。"""
    primary = runtime_db_path(home)
    for db in (primary, home / "data/runtime.db"):
        try:
            parent = db.parent.lstat()
            if not stat.S_ISDIR(parent.st_mode):
                raise ValueError("runtime evidence parent is not a directory")
            info = db.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("runtime evidence is not a single regular file")
        if db != primary and info.st_size == 0:
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    Path(f"{db}{suffix}").lstat()
                except FileNotFoundError:
                    continue
                raise ValueError("empty legacy runtime database has a sidecar")
            # 不另开、关闭 SQLite 的 fd，避免释放本进程持有的 POSIX 文件锁。
            if not os.access(db, os.R_OK) or db.lstat() != info or db.parent.lstat() != parent:
                raise ValueError("legacy runtime database unavailable or changed during inspection")
            continue
        yield db


# 表达式索引和原操作查找共用 SQLite 表达式，存量坏记录依旧按无匹配处理。
TOOL_OPERATION_EQUIVALENT_KEYS = (
    "CASE WHEN json_valid(outcome_json) THEN json_extract(outcome_json, '$.args_hash') END",
    "CASE WHEN json_valid(outcome_json) THEN json_extract(outcome_json, '$.idempotency_scope') END",
    "CASE WHEN json_valid(outcome_json) THEN json_extract(outcome_json, '$.idempotency_namespace') END",
)
TOOL_OPERATION_EQUIVALENT_UNKNOWN = (
    "(status='UNKNOWN' OR (status='FAILED' AND CASE WHEN json_valid(outcome_json) "
    "THEN json_extract(outcome_json, '$.result.effect_outcome') END='unknown'))"
)

TOOL_OPERATION_EQUIVALENT_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_equiv_unknown ON tool_operations"
    f"(agent_run_id, operation_type, {', '.join(TOOL_OPERATION_EQUIVALENT_KEYS)}, created_at, operation_id) "
    f"WHERE {TOOL_OPERATION_EQUIVALENT_UNKNOWN}"
)


_AGENT_RUNS_ACTIVE_TREE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_active_tree ON agent_runs(task_run_id, current_attempt_id) "
    "WHERE status IN ('', 'created')"
)


# 投递排期的定位行：网关自己的投递在 gateway_state.sqlite3，个人主动投递在本人 runtime.db，两处同一份建表语句。
CH_DELIVERY_SQL = (
    """CREATE TABLE IF NOT EXISTS ch_delivery_pending (
        key TEXT PRIMARY KEY,
        stable_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        due_at REAL NOT NULL,
        watch_kind TEXT NOT NULL,
        request_id TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_ch_delivery_pending_order
        ON ch_delivery_pending(created_at, stable_id)""",
    """CREATE INDEX IF NOT EXISTS idx_ch_delivery_pending_request
        ON ch_delivery_pending(request_id, created_at, stable_id)""",
    """CREATE INDEX IF NOT EXISTS idx_ch_delivery_pending_due
        ON ch_delivery_pending(due_at, created_at, stable_id)
        WHERE watch_kind != 'host_delivery'""",
    """CREATE INDEX IF NOT EXISTS idx_ch_delivery_pending_cleanup_due
        ON ch_delivery_pending(due_at, created_at, stable_id)
        WHERE watch_kind = 'interrupted_cleanup'""",
    """CREATE INDEX IF NOT EXISTS idx_ch_delivery_pending_delivery_due
        ON ch_delivery_pending(due_at, created_at, stable_id)
        WHERE watch_kind != 'host_delivery' AND watch_kind != 'interrupted_cleanup'""",
    """CREATE TABLE IF NOT EXISTS ch_delivery_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
)

_BASE_RUNTIME_SQL = (
    """
    CREATE TABLE IF NOT EXISTS metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        thread_id TEXT NOT NULL DEFAULT '',
        conversation_task_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        goal TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_runs (
        task_run_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        closed_at REAL NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_runs_task ON task_runs(task_id)",
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        agent_run_id TEXT PRIMARY KEY,
        task_run_id TEXT NOT NULL,
        parent_agent_run_id TEXT NOT NULL DEFAULT '',
        delegation_id TEXT NOT NULL DEFAULT '',
        run_id TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        current_attempt_id TEXT NOT NULL DEFAULT '',
        current_attempt_generation INTEGER NOT NULL DEFAULT 0,
        workspace_epoch INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_task_run ON agent_runs(task_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_parent ON agent_runs(parent_agent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_parent_task_status ON agent_runs(parent_agent_run_id, task_run_id, status, agent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_run_id ON agent_runs(run_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS agent_attempts (
        attempt_id TEXT PRIMARY KEY,
        agent_run_id TEXT NOT NULL,
        attempt_generation INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT '',
        started_at REAL NOT NULL,
        ended_at REAL NOT NULL DEFAULT 0,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(agent_run_id, attempt_generation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_attempts_run ON agent_attempts(agent_run_id)",
    # 停止代次随原 attempt 保留与回收，续跑的新 attempt 不继承旧门。
    "CREATE TABLE IF NOT EXISTS thread_stop_fences ("
    "attempt_id TEXT PRIMARY KEY REFERENCES agent_attempts(attempt_id) ON DELETE CASCADE, "
    "thread_id TEXT NOT NULL, stop_id TEXT NOT NULL)",
    _AGENT_RUNS_ACTIVE_TREE_INDEX_SQL,
    """
    CREATE TABLE IF NOT EXISTS delegations (
        delegation_id TEXT PRIMARY KEY,
        parent_agent_run_id TEXT NOT NULL,
        child_agent_run_id TEXT NOT NULL,
        child_attempt_id TEXT NOT NULL,
        granted_scope_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        UNIQUE(parent_agent_run_id, child_agent_run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_delegations_parent ON delegations(parent_agent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_delegations_child ON delegations(child_agent_run_id)",
    """
    CREATE TABLE IF NOT EXISTS workspace_bindings (
        binding_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        workspace_epoch INTEGER NOT NULL DEFAULT 1,
        root_path TEXT NOT NULL,
        readable_roots_json TEXT NOT NULL DEFAULT '[]',
        writable_roots_json TEXT NOT NULL DEFAULT '[]',
        extra_write_roots_json TEXT NOT NULL DEFAULT '[]',
        roots_digest TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'ACTIVE',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workspace_bindings_run ON workspace_bindings(agent_run_id, status)",
    """
    CREATE TABLE IF NOT EXISTS root_claims (
        claim_id TEXT PRIMARY KEY,
        binding_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        root_path TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(root_path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_root_claims_binding ON root_claims(binding_id)",
    """
    CREATE TABLE IF NOT EXISTS runtime_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL,
        task_run_id TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_attempt ON runtime_events(attempt_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_type ON runtime_events(event_type, created_at)",
    # 恢复页按序号前进；消费与重复事实按精确执行身份查找，不反复扫描全历史。
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_type_seq ON runtime_events(event_type, seq)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_type_identity ON runtime_events(event_type, agent_run_id, attempt_id, seq)",
    # 单个 AgentRun 的最近事件窗口按 agent_run_id 定位后沿 seq 倒序取，不再整表扫描；存量库随结构摘要变化补建。
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_agent_run_seq ON runtime_events(agent_run_id, seq)",
    # ---------------------------------------------------------------- R2（G/H 节）
    # ToolOperation 状态机（G.1）：CLAIMED→EXECUTING(CAS handler_started_at)→
    # SUCCEEDED/FAILED/CANCELLED；EXECUTING 后无法证明零副作用一律 UNKNOWN（G.4）。
    """
    CREATE TABLE IF NOT EXISTS tool_operations (
        operation_id TEXT PRIMARY KEY,
        agent_run_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        attempt_generation INTEGER NOT NULL,
        tool_operation_generation INTEGER NOT NULL,
        operation_type TEXT NOT NULL,
        canonical_scope TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'CLAIMED',
        handler_started_at REAL NOT NULL DEFAULT 0,
        settled_at REAL NOT NULL DEFAULT 0,
        outcome_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_attempt ON tool_operations(attempt_id)",
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_run ON tool_operations(agent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_status ON tool_operations(status)",
    # S2-6 前置：每个 attempt 的工具操作代数高水位，只增不减；终态行删除后代数也不复用。
    # 单独成表而不给 agent_attempts 加列：存量库靠 CREATE IF NOT EXISTS 补表，不改写既有表结构。
    """
    CREATE TABLE IF NOT EXISTS attempt_tool_generations (
        attempt_id TEXT PRIMARY KEY,
        high_water INTEGER NOT NULL
    )
    """,
    # S2-6：终态工具操作过保留期删除后留下的最小墓碑；同 operation_id 再领取时按它判重，绝不重跑 handler。
    """
    CREATE TABLE IF NOT EXISTS tool_operation_tombstones (
        operation_id TEXT PRIMARY KEY,
        agent_run_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        tool_operation_generation INTEGER NOT NULL,
        status TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        settled_at REAL NOT NULL,
        retired_at REAL NOT NULL
    )
    """,
    # S2-5：外置工具结果的引用行，与 outcome_json 的回执同事务写入/删除；清扫只删没有引用行的过期 blob。
    """
    CREATE TABLE IF NOT EXISTS tool_operation_result_blobs (
        operation_id TEXT PRIMARY KEY,
        blob_ref TEXT NOT NULL,
        bytes INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_operation_result_blobs_ref ON tool_operation_result_blobs(blob_ref)",
    # S2-5：引用被撤掉（瘦身、删除、人工核对替换结果）的 blob 进待回收队列，清扫按成为孤儿的先后回收。
    """
    CREATE TABLE IF NOT EXISTS tool_operation_result_blob_orphans (
        blob_ref TEXT PRIMARY KEY,
        orphaned_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_operation_result_blob_orphans_time "
    "ON tool_operation_result_blob_orphans(orphaned_at, blob_ref)",
    # 资源锁（G.6）：holder instance + PID/start token + attempt generation +
    # workspace_epoch + lease。UNIQUE(canonical_scope) = 同一资源至多一个持有者。
    """
    CREATE TABLE IF NOT EXISTS resource_locks (
        lock_id TEXT PRIMARY KEY,
        canonical_scope TEXT NOT NULL UNIQUE,
        holder_instance TEXT NOT NULL,
        pid INTEGER NOT NULL DEFAULT 0,
        start_token TEXT NOT NULL DEFAULT '',
        attempt_id TEXT NOT NULL,
        attempt_generation INTEGER NOT NULL,
        workspace_epoch INTEGER NOT NULL,
        tool_operation_generation INTEGER NOT NULL DEFAULT 0,
        lease_expires_at REAL NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_resource_locks_lease ON resource_locks(lease_expires_at)",
    # 资源 mutation 账（G.12）：canonical scope + version + MUTATING/STABLE/DIRTY。
    # unknown/unscoped 写置 DIRTY → reconcile 前阻止发布等不可逆动作（G.14）。
    """
    CREATE TABLE IF NOT EXISTS resource_mutations (
        mutation_id TEXT PRIMARY KEY,
        canonical_scope TEXT NOT NULL UNIQUE,
        version INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'STABLE',
        dirty_reason TEXT NOT NULL DEFAULT '',
        attempt_id TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL
    )
    """,
    # 按 attempt 收口资源变更时只看这一 attempt 的行，不随历史增长整表扫描。
    "CREATE INDEX IF NOT EXISTS idx_resource_mutations_attempt ON resource_mutations(attempt_id, state)",
    # 工具调用认领只看本 run 仍在 CLAIMED/EXECUTING 的少数行，不逐行检查本 run 的全部历史操作。
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_run_status ON tool_operations(agent_run_id, status)",
    # PublishOperation（H.2/H.7）：staging→共享唯一通道；崩溃只允许落
    # COMMITTED 或 DIRTY/UNKNOWN，不能谎称原子成功。
    """
    CREATE TABLE IF NOT EXISTS publish_operations (
        publish_id TEXT PRIMARY KEY,
        binding_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        workspace_epoch INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'STAGING',
        manifest_json TEXT NOT NULL DEFAULT '[]',
        preimage_digests_json TEXT NOT NULL DEFAULT '{}',
        postimage_digests_json TEXT NOT NULL DEFAULT '{}',
        committed_at REAL NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_publish_ops_attempt ON publish_operations(attempt_id)",
    # ArtifactRecord（H.8/H.9）：内容寻址 immutable artifact snapshot，发布完成
    # 后才写；validator 只验证这里引用的 digest。主键必须是独立
    # artifact_record_id（G2 补，3.txt:303）：content_digest 只是内容 hash，
    # 两个不同路径即使内容相同也各有一条记录；content_path 指向内容寻址
    # store（publish 时冻结，validator 只读该对象，不读 live workspace）。
    """
    CREATE TABLE IF NOT EXISTS artifact_records (
        artifact_record_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL,
        agent_run_id TEXT NOT NULL,
        publish_id TEXT NOT NULL DEFAULT '',
        rel_path TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        size INTEGER NOT NULL DEFAULT 0,
        content_path TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_artifact_records_attempt ON artifact_records(attempt_id)",
    # ---------------------------------------------------------------- G1 补（3.txt B.3）
    # opaque ID → 框架目录 ID 权威映射：ID 不直接成为物理路径权威（B.3）。
    # 任何把 run_id/task_id/session_id/attempt_id/delegation_id 拼进路径的
    # 公开入口先过 validate_opaque_id（拒绝式），再把映射登记进本表；
    # directory_id 由框架生成（首次登记即固定，重复登记幂等）。目录名
    # 轮换/迁移只改本表，不碰调用方拼接点。
    """
    CREATE TABLE IF NOT EXISTS id_path_mapping (
        opaque_id TEXT PRIMARY KEY,
        id_kind TEXT NOT NULL,
        directory_id TEXT NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_id_path_mapping_kind ON id_path_mapping(id_kind)",
    # ---------------------------------------------------------------- wake_queue
    # 调度唤醒字条(2026-08-17 扫描治理, owner 拍板): "任务自己留的闹钟"。
    # 模型 sleep/任务收口等待/goal tick/子代理等待时写一行"几点醒"; 调度器
    # hot tick 只查 next_due_at<=now 的到期行(索引查询, 不翻任务目录)。
    # 每任务一行待醒字条(upsert 幂等); 事件(用户消息/子代理完成)可提前置醒。
    # woke 后由消费者核任务档案(link/state.json/runtime.db)再拉起——
    # 档案证明已终结 → 清行(僵尸即清, 不累积)。
    """
    CREATE TABLE IF NOT EXISTS wake_queue (
        wake_id TEXT PRIMARY KEY,
        root_task_id TEXT NOT NULL,
        root_run_id TEXT NOT NULL DEFAULT '',
        root_thread_id TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT 'sleep',
        next_due_at REAL NOT NULL,
        woke_at REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        -- WK-INT(2026-08-20): wake 持久化状态机升级——一次性闹钟 → 可恢复待办。
        -- claimed 期间带 lease；失败回 pending 并按 retry_after 退避重试；
        -- 429 限流把 retry_after 推到恢复点；进程崩溃后 lease 过期由 reclaim 回收。
        lease_until REAL NOT NULL DEFAULT 0,
        retry_after REAL NOT NULL DEFAULT 0,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wake_queue_due ON wake_queue(status, next_due_at)",
    "CREATE INDEX IF NOT EXISTS idx_wake_queue_task ON wake_queue(root_task_id)",
    # idx_wake_queue_lease 在迁移末尾确保（新列可能由迁移 ALTER 补上，此处建会失败）
    # ---------------------------------------------------------------- R4（K 节）
    # Outbox（K.3/K.4/K.6）：同库状态用本地事务；跨进程/外部副作用走
    # at-least-once 投递 + effect_key 去重，不宣称 exactly-once（K.2）。
    # status：PENDING/IN_FLIGHT/ACKED/FAILED/DEAD_LETTER。attempts 超限
    # 进 DEAD_LETTER（可查询、可人工重放、evidence 保留完整证据）。
    """
    CREATE TABLE IF NOT EXISTS outbox_entries (
        outbox_id TEXT PRIMARY KEY,
        effect_key TEXT NOT NULL UNIQUE,
        owner_id TEXT NOT NULL DEFAULT '',
        task_run_id TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'PENDING',
        attempts INTEGER NOT NULL DEFAULT 0,
        claimed_at REAL NOT NULL DEFAULT 0,
        claimed_by TEXT NOT NULL DEFAULT '',
        next_retry_at REAL NOT NULL DEFAULT 0,
        provider_evidence_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        settled_at REAL NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_outbox_status_retry ON outbox_entries(status, next_retry_at)",
    "CREATE INDEX IF NOT EXISTS idx_outbox_task_run ON outbox_entries(task_run_id)",
    # Inbox（K.4）：跨边界到达消息，effect_key UNIQUE 去重（at-least-once
    # 语义下重复投递只处理一次）。
    """
    CREATE TABLE IF NOT EXISTS inbox_entries (
        inbox_id TEXT PRIMARY KEY,
        effect_key TEXT NOT NULL UNIQUE,
        sender TEXT NOT NULL DEFAULT '',
        task_run_id TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'RECEIVED',
        received_at REAL NOT NULL,
        processed_at REAL NOT NULL DEFAULT 0
    )
    """,
    # 只新增终态模型调用记录及有界查询索引；不改写旧表，仍由原schema事务逐条安装。
    "CREATE TABLE IF NOT EXISTS llm_call_records ("
    "record_id TEXT PRIMARY KEY, call_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL, "
    "request_id TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '', "
    "role TEXT NOT NULL DEFAULT '', thread_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', "
    "backend TEXT NOT NULL DEFAULT '', profile_id TEXT NOT NULL DEFAULT '', purpose TEXT NOT NULL DEFAULT '', "
    "status TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, "
    "cached_tokens INTEGER NOT NULL DEFAULT 0, latency_ms INTEGER NOT NULL DEFAULT 0, "
    "error_code TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}', "
    "started_at REAL NOT NULL, finished_at REAL, created_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_llm_records_owner_created ON llm_call_records(owner_id, created_at DESC, record_id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_llm_records_owner_task ON llm_call_records(owner_id, task_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_llm_records_owner_model ON llm_call_records(owner_id, model, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_outbox_scope_owner ON outbox_entries(scope, owner_id, created_at, outbox_id)",
    # 纠正回执是权威事实，schema 升级和派生记忆索引重建均保留原行。
    """
    CREATE TABLE IF NOT EXISTS memory_feedback_receipts (
        receipt_id TEXT PRIMARY KEY,
        entry_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        verdict TEXT NOT NULL,
        task_identity TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(entry_id, version, task_identity)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_feedback_latest "
    "ON memory_feedback_receipts(entry_id, version, created_at DESC, receipt_id DESC)",
    """
    CREATE TABLE IF NOT EXISTS kept_files (
        family TEXT NOT NULL,
        key TEXT NOT NULL,
        body BLOB NOT NULL,
        mtime_ns INTEGER NOT NULL,
        revision INTEGER NOT NULL CHECK(revision > 0),
        PRIMARY KEY(family, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS kept_families (
        family TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL,
        changes INTEGER NOT NULL,
        switched_ns INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_guidance_entries (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        conv_scope TEXT NOT NULL,
        guidance_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        dedupe_key TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        entry_json TEXT NOT NULL,
        created_at REAL NOT NULL DEFAULT 0,
        UNIQUE(conv_scope, guidance_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conv_guidance_recent "
    "ON conversation_guidance_entries(conv_scope, target_type, target_id, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conv_guidance_pending "
    "ON conversation_guidance_entries(conv_scope, status, target_type, target_id, seq DESC) "
    "WHERE status IN ('pending', 'unknown')",
    """
    CREATE TABLE IF NOT EXISTS conversation_guidance_delivered (
        conv_scope TEXT NOT NULL,
        guidance_id TEXT NOT NULL,
        delivered_at REAL NOT NULL,
        PRIMARY KEY(conv_scope, guidance_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_guidance_errors (
        conv_scope TEXT NOT NULL,
        queue_name TEXT NOT NULL,
        byte_offset INTEGER NOT NULL,
        error_text TEXT NOT NULL,
        raw_bytes BLOB NOT NULL DEFAULT X'',
        PRIMARY KEY(conv_scope, queue_name, byte_offset)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_guidance_replies (
        conv_scope TEXT NOT NULL,
        input_id TEXT NOT NULL CHECK(length(input_id) > 0),
        thread_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        dedupe_key TEXT NOT NULL,
        delivery_committed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(conv_scope, input_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conv_guidance_replies_scope "
    "ON conversation_guidance_replies(conv_scope, thread_id, task_id, delivery_committed)",
    """
    CREATE TABLE IF NOT EXISTS conversation_observations (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        conv_scope TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        needs_main INTEGER NOT NULL DEFAULT 0,
        observed_at REAL NOT NULL DEFAULT 0,
        handled_at REAL NOT NULL DEFAULT 0,
        wake_signal_id TEXT NOT NULL DEFAULT '',
        is_corrupt INTEGER NOT NULL DEFAULT 0,
        event_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conv_obs_id "
    "ON conversation_observations(conv_scope, observation_id)",
    "CREATE INDEX IF NOT EXISTS idx_conv_obs_thread_seq "
    "ON conversation_observations(conv_scope, thread_id, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conv_obs_unhandled "
    "ON conversation_observations(conv_scope, seq) "
    "WHERE handled_at <= 0 AND is_corrupt = 0",
    "CREATE INDEX IF NOT EXISTS idx_conv_obs_pending_all "
    "ON conversation_observations(conv_scope, observed_at, observation_id) "
    "WHERE handled_at <= 0 AND is_corrupt = 0 AND needs_main = 1",
    "CREATE INDEX IF NOT EXISTS idx_conv_obs_pending_thread "
    "ON conversation_observations(conv_scope, thread_id, observed_at, observation_id) "
    "WHERE handled_at <= 0 AND is_corrupt = 0 AND needs_main = 1",
    "CREATE INDEX IF NOT EXISTS idx_conv_obs_pending_wake "
    "ON conversation_observations(conv_scope, wake_signal_id, observed_at, observation_id) "
    "WHERE handled_at <= 0 AND is_corrupt = 0 AND wake_signal_id != ''",
    """
    CREATE TABLE IF NOT EXISTS conversation_observation_acks (
        conv_scope TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        handled_at REAL NOT NULL,
        PRIMARY KEY(conv_scope, observation_id)
    )
    """,
    *CH_DELIVERY_SQL,
    """
    CREATE TABLE IF NOT EXISTS runtime_fact_locators (
        directory TEXT PRIMARY KEY,
        request_id TEXT NOT NULL DEFAULT '',
        run_id TEXT NOT NULL DEFAULT '',
        updated_at_ns INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_fact_locators_updated ON runtime_fact_locators(updated_at_ns DESC)",
    """
    CREATE TABLE IF NOT EXISTS telemetry_segments (
        name TEXT PRIMARY KEY,
        bucket TEXT NOT NULL,
        serial INTEGER NOT NULL UNIQUE,
        size INTEGER NOT NULL,
        packed_at REAL NOT NULL,
        mtime_ns INTEGER NOT NULL,
        last_offset INTEGER NOT NULL,
        tail_sha TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_telemetry_segment_bucket ON telemetry_segments(bucket, serial)",
    """
    CREATE TABLE IF NOT EXISTS telemetry_task_calls (
        task_id TEXT PRIMARY KEY,
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        length INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        original_relpath TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        packed_at REAL NOT NULL,
        owner_id TEXT,
        status TEXT,
        trigger_kind TEXT,
        started_at REAL,
        ended_at REAL,
        partial INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_telemetry_partial_tasks ON telemetry_task_calls(task_id) WHERE partial=1",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_task_order ON telemetry_task_calls(started_at, task_id)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_task_owner ON telemetry_task_calls(owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_task_status ON telemetry_task_calls(status, started_at, task_id)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_task_trigger ON telemetry_task_calls(trigger_kind, started_at, task_id)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_task_segment ON telemetry_task_calls(segment, task_id)",
    """
    CREATE TABLE IF NOT EXISTS telemetry_rounds (
        task_id TEXT NOT NULL,
        generation TEXT NOT NULL,
        pos INTEGER NOT NULL,
        first_seq INTEGER NOT NULL,
        last_seq INTEGER NOT NULL,
        raw_size INTEGER NOT NULL,
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        length INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        original_relpath TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        packed_at REAL NOT NULL,
        PRIMARY KEY(task_id, generation, pos)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_telemetry_round_page ON telemetry_rounds(task_id, generation, last_seq)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_round_segment ON telemetry_rounds(segment, task_id)",
    """
    CREATE TABLE IF NOT EXISTS telemetry_legacy (
        name TEXT PRIMARY KEY,
        stamp TEXT NOT NULL,
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        length INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        original_relpath TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        packed_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_telemetry_legacy_segment ON telemetry_legacy(segment)",
    """
    CREATE TABLE IF NOT EXISTS telemetry_pieces (
        name TEXT NOT NULL,
        pos INTEGER NOT NULL,
        raw_size INTEGER NOT NULL,
        generation TEXT NOT NULL,
        first_seq INTEGER NOT NULL,
        last_seq INTEGER NOT NULL,
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        length INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        original_relpath TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        packed_at REAL NOT NULL,
        PRIMARY KEY(name, pos)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_telemetry_piece_segment ON telemetry_pieces(segment)",
    """
    CREATE TABLE IF NOT EXISTS telemetry_verified (
        name TEXT NOT NULL,
        segment TEXT NOT NULL,
        stamp TEXT NOT NULL,
        PRIMARY KEY(name, segment)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_progress (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_usage_events (
        space TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        byte_offset INTEGER NOT NULL CHECK(byte_offset >= 0),
        event_id TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        created_at REAL NOT NULL,
        row_kind INTEGER NOT NULL DEFAULT 0,
        raw_line BLOB NOT NULL,
        PRIMARY KEY(space, thread_id, byte_offset),
        UNIQUE(space, thread_id, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_model_usage_events_scope "
    "ON model_usage_events(space, thread_id, scope_key, byte_offset) WHERE row_kind = 0",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_events_thread_time "
    "ON model_usage_events(space, thread_id, created_at, event_id) WHERE row_kind = 0",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_events_space_time "
    "ON model_usage_events(space, created_at, thread_id) WHERE row_kind = 0",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_events_corrupt "
    "ON model_usage_events(space, thread_id) WHERE row_kind > 0",
    """
    CREATE TABLE IF NOT EXISTS model_usage_legacy_retirements (
        space TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        legacy_name TEXT NOT NULL,
        status TEXT NOT NULL,
        event_count INTEGER NOT NULL,
        verified_at REAL NOT NULL,
        files TEXT NOT NULL,
        PRIMARY KEY(space, thread_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_dedupe (
        transcript_key TEXT NOT NULL,
        slot INTEGER NOT NULL,
        key_digest BLOB NOT NULL,
        start_offset INTEGER NOT NULL,
        byte_size INTEGER NOT NULL,
        row_digest BLOB NOT NULL,
        PRIMARY KEY(transcript_key, slot, key_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_dedupe_state (
        transcript_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        slot INTEGER NOT NULL DEFAULT 0,
        source_json TEXT NOT NULL DEFAULT '',
        offset_bytes INTEGER NOT NULL DEFAULT 0,
        lines INTEGER NOT NULL DEFAULT 0,
        token TEXT NOT NULL DEFAULT '',
        origin_json TEXT NOT NULL DEFAULT '',
        layout TEXT NOT NULL DEFAULT '',
        chain BLOB NOT NULL DEFAULT X'',
        PRIMARY KEY(transcript_key, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_dedupe_rotations (
        transcript_key TEXT NOT NULL,
        new_identity TEXT NOT NULL,
        old_identity TEXT NOT NULL,
        old_source TEXT NOT NULL,
        new_source TEXT NOT NULL,
        old_token TEXT,
        old_origin TEXT,
        new_token TEXT NOT NULL,
        old_layout TEXT,
        new_layout TEXT NOT NULL,
        PRIMARY KEY(transcript_key, new_identity)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gateway_history_coverage (
        conv_scope TEXT NOT NULL,
        thread TEXT NOT NULL,
        identity TEXT,
        cursor INTEGER,
        stamp TEXT,
        PRIMARY KEY(conv_scope, thread)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gateway_history_coverage_revision (
        conv_scope TEXT NOT NULL,
        thread TEXT NOT NULL,
        revision TEXT NOT NULL,
        PRIMARY KEY(conv_scope, thread)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gateway_history_facts (
        conv_scope TEXT NOT NULL,
        thread TEXT NOT NULL,
        request TEXT NOT NULL,
        role TEXT NOT NULL,
        part TEXT NOT NULL,
        attempt TEXT NOT NULL,
        reason TEXT NOT NULL,
        channel_message TEXT NOT NULL,
        PRIMARY KEY(conv_scope, thread, request, role, part, attempt, reason, channel_message)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gateway_history_completed "
    "ON gateway_history_facts(conv_scope, thread, request, role, part, reason, attempt)",
    "CREATE INDEX IF NOT EXISTS idx_gateway_history_channel "
    "ON gateway_history_facts(conv_scope, thread, role, channel_message)",
    """
    CREATE TABLE IF NOT EXISTS gateway_history_repairs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conv_scope TEXT NOT NULL,
        source TEXT NOT NULL,
        thread TEXT NOT NULL,
        request TEXT NOT NULL,
        final INTEGER NOT NULL,
        queued INTEGER NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE(conv_scope, source)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gateway_history_repair_order "
    "ON gateway_history_repairs(conv_scope, thread, queued, id)",
    """
    CREATE TABLE IF NOT EXISTS col_agents (
        root_key TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'legacy',
        PRIMARY KEY(root_key, agent_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_active_agents (
        root_key TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        load REAL NOT NULL,
        PRIMARY KEY(root_key, agent_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_active_agents_order ON col_active_agents(root_key, load, agent_id)",
    """
    CREATE TABLE IF NOT EXISTS col_agent_features (
        root_key TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        feature TEXT NOT NULL,
        PRIMARY KEY(root_key, agent_id, feature)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_agent_features_feature ON col_agent_features(root_key, feature, agent_id)",
    """
    CREATE TABLE IF NOT EXISTS col_cases (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        created REAL NOT NULL,
        PRIMARY KEY(root_key, case_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_cases_status ON col_cases(root_key, status, case_id)",
    "CREATE INDEX IF NOT EXISTS idx_col_cases_open_order ON col_cases(root_key, created, case_id) WHERE status='open'",
    """
    CREATE TABLE IF NOT EXISTS col_case_tick_checks (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        next_due REAL,
        urgent_min INTEGER NOT NULL,
        normal_min INTEGER NOT NULL,
        PRIMARY KEY(root_key, case_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_requests (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        eligible INTEGER NOT NULL,
        priority TEXT NOT NULL,
        created REAL NOT NULL,
        UNIQUE(root_key, case_id, request_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_targets (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        identity TEXT NOT NULL,
        PRIMARY KEY(root_key, case_id, request_id, identity)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_responses (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        identity TEXT NOT NULL,
        PRIMARY KEY(root_key, case_id, request_id, identity)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_pending (
        root_key TEXT NOT NULL,
        identity TEXT NOT NULL,
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        priority TEXT NOT NULL,
        created REAL NOT NULL,
        case_created REAL NOT NULL,
        request_seq INTEGER NOT NULL,
        PRIMARY KEY(root_key, identity, case_id, request_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_pending_order ON col_pending(root_key, identity, priority, created, case_created, case_id, request_seq)",
    "CREATE INDEX IF NOT EXISTS idx_col_pending_case ON col_pending(root_key, case_id, request_id)",
    """
    CREATE TABLE IF NOT EXISTS col_dirty (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        published INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(root_key, case_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_case_files (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        signature TEXT NOT NULL,
        PRIMARY KEY(root_key, case_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_case_errors (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY(root_key, case_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_inventory (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0,
        UNIQUE(root_key, case_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_inventory_open ON col_inventory(root_key, done, seq)",
    """
    CREATE TABLE IF NOT EXISTS col_meta (
        root_key TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY(root_key, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_roster_seen (
        root_key TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        PRIMARY KEY(root_key, agent_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_handoff_rows (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        state TEXT NOT NULL,
        actor TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE(root_key, case_id, item_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_handoff_rows_case ON col_handoff_rows(root_key, case_id, seq)",
    """
    CREATE TABLE IF NOT EXISTS col_handoff_routes (
        root_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        case_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        PRIMARY KEY(root_key, scope, case_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_handoff_counts (
        root_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        n INTEGER NOT NULL,
        PRIMARY KEY(root_key, scope)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS col_handoff_sources (
        root_key TEXT NOT NULL,
        case_id TEXT NOT NULL,
        signature TEXT,
        PRIMARY KEY(root_key, case_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_col_handoff_sources_pending ON col_handoff_sources(root_key, case_id) WHERE signature IS NULL",
    """
    CREATE TABLE IF NOT EXISTS run_runs (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        active INTEGER NOT NULL,
        audit_epoch INTEGER,
        updated REAL NOT NULL,
        pending INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_runs_active ON run_runs(root_key, active, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_run_runs_pending ON run_runs(root_key, pending, run_id)",
    """
    CREATE TABLE IF NOT EXISTS run_membership (
        root_key TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        run_id TEXT NOT NULL,
        PRIMARY KEY(root_key, scope_id, kind, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_membership_run ON run_membership(root_key, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_run_membership_run_scope ON run_membership(root_key, run_id, kind, scope_id)",
    """
    CREATE TABLE IF NOT EXISTS run_meta (
        root_key TEXT NOT NULL,
        key TEXT NOT NULL,
        value INTEGER NOT NULL,
        PRIMARY KEY(root_key, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_lookup (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        parent_id TEXT NOT NULL,
        cover_open INTEGER NOT NULL,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_lookup_parent_cover ON run_lookup(root_key, parent_id, cover_open, run_id)",
    """
    CREATE TABLE IF NOT EXISTS run_system_names (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        parent_id TEXT NOT NULL,
        depth INTEGER NOT NULL,
        ordinal TEXT NOT NULL,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_system_names_parent ON run_system_names(root_key, parent_id, depth, length(ordinal) DESC, ordinal DESC)",
    """
    CREATE TABLE IF NOT EXISTS run_reusable (
        root_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        identity TEXT NOT NULL,
        parent_id TEXT NOT NULL,
        root_id TEXT NOT NULL,
        role TEXT NOT NULL,
        write_roots TEXT NOT NULL,
        display_identity TEXT NOT NULL,
        run_id TEXT NOT NULL,
        updated REAL NOT NULL,
        PRIMARY KEY(root_key, kind, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_reuse_exact ON run_reusable(root_key, kind, identity, parent_id, write_roots, root_id, role, display_identity, updated, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_run_reuse_order ON run_reusable(root_key, kind, identity, parent_id, write_roots, updated ASC, run_id DESC)",
    """
    CREATE TABLE IF NOT EXISTS run_inventory (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0,
        error_type TEXT NOT NULL DEFAULT '',
        UNIQUE(root_key, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_inventory_remaining ON run_inventory(root_key, done, seq)",
    "CREATE INDEX IF NOT EXISTS idx_run_inventory_skipped ON run_inventory(root_key, seq) WHERE done=1 AND error_type!=''",
    "CREATE INDEX IF NOT EXISTS idx_run_inventory_capacity_contributors ON run_inventory(root_key, seq) "
    "WHERE done=1 AND error_type!='' AND error_type NOT IN ('FileNotFoundError','NotADirectoryError','NoFollowPathError')",
    """
    CREATE TABLE IF NOT EXISTS run_pending_commits (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        recovery TEXT,
        was_published INTEGER NOT NULL,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_skill_reference_fingerprints (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_capacity_outbox (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        active INTEGER,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_stop_obligations (
        root_key TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        run_id TEXT NOT NULL,
        stop_open INTEGER NOT NULL,
        stop_exit_at REAL NOT NULL,
        PRIMARY KEY(root_key, scope_id, kind, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_stop_obligations_run ON run_stop_obligations(root_key, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_run_stop_obligations_open ON run_stop_obligations(root_key, scope_id, kind, run_id) WHERE stop_open=1",
    "CREATE INDEX IF NOT EXISTS idx_run_stop_obligations_exit ON run_stop_obligations(root_key, scope_id, kind, stop_exit_at DESC, run_id) WHERE stop_open=0 AND stop_exit_at>0",
    """
    CREATE TABLE IF NOT EXISTS run_stop_index_backfill (
        root_key TEXT PRIMARY KEY,
        after_run_id TEXT NOT NULL DEFAULT '',
        had_errors INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_stop_dirty_runs (
        root_key TEXT NOT NULL,
        run_id TEXT NOT NULL,
        dirty_rev INTEGER NOT NULL,
        PRIMARY KEY(root_key, run_id)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_run_stop_dirty_insert AFTER INSERT ON run_runs
    WHEN NEW.pending = 0
    BEGIN
        UPDATE run_meta SET value = value + 1 WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq';
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (NEW.root_key, NEW.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_run_stop_dirty_update AFTER UPDATE OF active, audit_epoch, pending ON run_runs
    WHEN NEW.pending = 0
    BEGIN
        UPDATE run_meta SET value = value + 1 WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq';
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (NEW.root_key, NEW.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_run_stop_dirty_delete AFTER DELETE ON run_runs
    BEGIN
        UPDATE run_meta SET value = value + 1 WHERE root_key = OLD.root_key AND key = 'stop_dirty_seq';
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (OLD.root_key, OLD.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = OLD.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_run_stop_dirty_membership_insert AFTER INSERT ON run_membership
    WHEN NEW.kind IN ('lineage', 'request', 'status')
    BEGIN
        UPDATE run_meta SET value = value + 1 WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq';
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (NEW.root_key, NEW.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_run_stop_dirty_membership_update AFTER UPDATE ON run_membership
    WHEN NEW.kind IN ('lineage', 'request', 'status') OR OLD.kind IN ('lineage', 'request', 'status')
    BEGIN
        UPDATE run_meta SET value = value + 1 WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq';
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (OLD.root_key, OLD.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = OLD.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (NEW.root_key, NEW.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = NEW.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_run_stop_dirty_membership_delete AFTER DELETE ON run_membership
    WHEN OLD.kind IN ('lineage', 'request', 'status')
    BEGIN
        UPDATE run_meta SET value = value + 1 WHERE root_key = OLD.root_key AND key = 'stop_dirty_seq';
        INSERT INTO run_stop_dirty_runs(root_key, run_id, dirty_rev)
        VALUES (OLD.root_key, OLD.run_id, COALESCE((SELECT value FROM run_meta WHERE root_key = OLD.root_key AND key = 'stop_dirty_seq'), 1))
        ON CONFLICT(root_key, run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS run_owner_capacity_binding (
        root_key TEXT PRIMARY KEY,
        directory TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_creation_root_retirement (
        root_key TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        run_epoch INTEGER NOT NULL,
        store_root TEXT NOT NULL,
        due REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(root_key, task_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_creation_root_retirement_due ON run_creation_root_retirement(root_key, due, task_id)",
    """
    CREATE TABLE IF NOT EXISTS cap_projects (
        path TEXT PRIMARY KEY,
        generation TEXT NOT NULL DEFAULT '',
        complete INTEGER NOT NULL DEFAULT 0,
        after_run TEXT NOT NULL DEFAULT '',
        retirement_registered INTEGER NOT NULL DEFAULT 0,
        issue TEXT NOT NULL DEFAULT '',
        capacity_slots INTEGER,
        capacity_seeded INTEGER NOT NULL DEFAULT 0,
        inventory_after INTEGER NOT NULL DEFAULT 0,
        inventory_slots INTEGER NOT NULL DEFAULT 0,
        inventory_complete_basis INTEGER NOT NULL DEFAULT 0,
        prune_epoch INTEGER NOT NULL DEFAULT 0,
        pruned_version_floor INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cap_projects_incomplete ON cap_projects(complete, path)",
    "CREATE INDEX IF NOT EXISTS idx_cap_projects_retirement ON cap_projects(path) WHERE retirement_registered=1",
    "CREATE INDEX IF NOT EXISTS idx_cap_projects_unproven ON cap_projects(path) WHERE complete=0 AND capacity_slots IS NULL",
    """
    CREATE TABLE IF NOT EXISTS cap_occupancy (
        project TEXT NOT NULL,
        run_id TEXT NOT NULL,
        active INTEGER NOT NULL,
        generation TEXT NOT NULL,
        intent TEXT,
        version INTEGER NOT NULL DEFAULT 0,
        intent_pid INTEGER NOT NULL DEFAULT 0,
        intent_at REAL NOT NULL DEFAULT 0,
        deleted INTEGER NOT NULL DEFAULT 0,
        tombstone_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(project, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cap_occupancy_active ON cap_occupancy(active, project) WHERE active=1",
    "CREATE INDEX IF NOT EXISTS idx_cap_occupancy_intents ON cap_occupancy(project, run_id) WHERE intent IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_cap_occupancy_active_key ON cap_occupancy(project, run_id) WHERE active=1",
    "CREATE INDEX IF NOT EXISTS idx_cap_occupancy_tombstones ON cap_occupancy(project, tombstone_at, run_id) WHERE deleted=1 AND active=0 AND intent IS NULL",
    """
    CREATE TABLE IF NOT EXISTS cap_active_total (
        only_row INTEGER PRIMARY KEY CHECK(only_row=1),
        value INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_residual_total (
        only_row INTEGER PRIMARY KEY CHECK(only_row=1),
        value INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_coverage (
        only_row INTEGER PRIMARY KEY CHECK(only_row=1),
        complete INTEGER NOT NULL,
        verified_after TEXT NOT NULL DEFAULT '',
        discovery_generation TEXT NOT NULL DEFAULT '',
        discovery_cursor TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_maintenance_progress (
        only_row INTEGER PRIMARY KEY CHECK(only_row=1),
        after_project TEXT NOT NULL DEFAULT '',
        retry_pass INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_ledger (
        only_row INTEGER PRIMARY KEY CHECK(only_row=1),
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cap_occupancy_active_ins AFTER INSERT ON cap_occupancy
    WHEN NEW.active=1
    BEGIN
        UPDATE cap_active_total SET value = value + 1 WHERE only_row=1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cap_occupancy_active_del AFTER DELETE ON cap_occupancy
    WHEN OLD.active=1
    BEGIN
        UPDATE cap_active_total SET value = value - 1 WHERE only_row=1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cap_occupancy_active_upd AFTER UPDATE OF active ON cap_occupancy
    WHEN OLD.active!=NEW.active
    BEGIN
        UPDATE cap_active_total SET value = value + NEW.active - OLD.active WHERE only_row=1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cap_projects_residual_ins AFTER INSERT ON cap_projects
    WHEN NEW.capacity_slots>0
    BEGIN
        UPDATE cap_residual_total SET value = value + NEW.capacity_slots WHERE only_row=1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cap_projects_residual_del AFTER DELETE ON cap_projects
    WHEN OLD.capacity_slots>0
    BEGIN
        UPDATE cap_residual_total SET value = value - OLD.capacity_slots WHERE only_row=1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cap_projects_residual_upd AFTER UPDATE OF capacity_slots ON cap_projects
    WHEN coalesce(NEW.capacity_slots,0)!=coalesce(OLD.capacity_slots,0)
    BEGIN
        UPDATE cap_residual_total SET value = value + coalesce(NEW.capacity_slots,0) - coalesce(OLD.capacity_slots,0) WHERE only_row=1;
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS conv_list_meta (
        index_kind TEXT NOT NULL,
        conv_scope TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY(index_kind, conv_scope, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS threadlist_entries (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        sort_at REAL NOT NULL,
        filter_key TEXT NOT NULL,
        stamp TEXT NOT NULL,
        generation INTEGER NOT NULL,
        PRIMARY KEY(conv_scope, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_threadlist_order ON threadlist_entries(conv_scope, filter_key, sort_at DESC, path DESC)",
    "CREATE INDEX IF NOT EXISTS idx_threadlist_order_all ON threadlist_entries(conv_scope, sort_at DESC, path DESC)",
    "CREATE INDEX IF NOT EXISTS idx_threadlist_generation ON threadlist_entries(conv_scope, generation, path)",
    """
    CREATE TABLE IF NOT EXISTS sessiontasklist_entries (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        sort_at REAL NOT NULL,
        filter_key TEXT NOT NULL,
        stamp TEXT NOT NULL,
        generation INTEGER NOT NULL,
        PRIMARY KEY(conv_scope, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessiontasklist_order ON sessiontasklist_entries(conv_scope, filter_key, sort_at DESC, path DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sessiontasklist_order_all ON sessiontasklist_entries(conv_scope, sort_at DESC, path DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sessiontasklist_generation ON sessiontasklist_entries(conv_scope, generation, path)",
    """
    CREATE TABLE IF NOT EXISTS sessiontasklist_artifact_refs (
        conv_scope TEXT NOT NULL,
        artifact_id TEXT NOT NULL,
        task_path TEXT NOT NULL,
        PRIMARY KEY(conv_scope, artifact_id, task_path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessiontasklist_artifact_task ON sessiontasklist_artifact_refs(conv_scope, task_path)",
    """
    CREATE TABLE IF NOT EXISTS sessiontasklist_artifact_errors (
        conv_scope TEXT NOT NULL,
        task_path TEXT NOT NULL,
        PRIMARY KEY(conv_scope, task_path)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessiontasklist_changes (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY(conv_scope, path),
        UNIQUE(conv_scope, position)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessiontasklist_publications (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        position INTEGER NOT NULL,
        birth INTEGER NOT NULL,
        deleted INTEGER NOT NULL,
        published_at REAL NOT NULL,
        PRIMARY KEY(conv_scope, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessiontasklist_tombstones ON sessiontasklist_publications(conv_scope, published_at, path) WHERE deleted=1",
    """
    CREATE TABLE IF NOT EXISTS sessiontasklist_sent_sources (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        stamp TEXT NOT NULL,
        sender TEXT,
        PRIMARY KEY(conv_scope, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessiontasklist_sent_sender ON sessiontasklist_sent_sources(conv_scope, sender, path) WHERE sender <> '' OR sender IS NULL",
    """
    CREATE TABLE IF NOT EXISTS learningpending_entries (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        sort_at REAL NOT NULL,
        filter_key TEXT NOT NULL,
        stamp TEXT NOT NULL,
        generation INTEGER NOT NULL,
        PRIMARY KEY(conv_scope, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_learningpending_order ON learningpending_entries(conv_scope, filter_key, sort_at DESC, path DESC)",
    "CREATE INDEX IF NOT EXISTS idx_learningpending_order_all ON learningpending_entries(conv_scope, sort_at DESC, path DESC)",
    "CREATE INDEX IF NOT EXISTS idx_learningpending_generation ON learningpending_entries(conv_scope, generation, path)",
    """
    CREATE TABLE IF NOT EXISTS learningpending_references (
        conv_scope TEXT NOT NULL,
        path TEXT NOT NULL,
        stamp TEXT NOT NULL,
        generation INTEGER NOT NULL,
        PRIMARY KEY(conv_scope, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_learningpending_ref_gen ON learningpending_references(conv_scope, generation, path)",
    """
    CREATE TABLE IF NOT EXISTS wake_locators (
        root_key TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        wake_id TEXT NOT NULL,
        dedupe_key TEXT NOT NULL,
        urgency TEXT NOT NULL,
        receipt_required INTEGER NOT NULL,
        PRIMARY KEY(root_key, thread_id, task_id, wake_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS wake_root_locators (
        root_key TEXT NOT NULL,
        root TEXT NOT NULL,
        wake_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        dedupe_key TEXT NOT NULL,
        PRIMARY KEY(root_key, root, wake_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS wake_meta (
        root_key TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY(root_key, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tok_turns (
        root_key TEXT NOT NULL,
        session_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        turn_id TEXT NOT NULL,
        turn_total TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY(root_key, session_id, ordinal)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tok_turns_by_id ON tok_turns(root_key, session_id, turn_id, ordinal)",
    """
    CREATE TABLE IF NOT EXISTS tok_summary (
        root_key TEXT NOT NULL,
        session_id TEXT NOT NULL,
        turn_count INTEGER NOT NULL,
        cumulative_tokens TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(root_key, session_id)
    )
    """,
)


#: 存量库幂等迁移（CREATE TABLE IF NOT EXISTS 不更新既有表结构）。
#: 每项为 (检查列, 表, ALTER SQL)；列已存在则跳过，多次启动安全。
#: 并发安全见 _apply_runtime_migrations（duplicate column 视为已达成）。
_RUNTIME_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    # WK-INT(2026-08-20): wake_queue 持久化状态机迁移——旧表(一次性闹钟)
    # 无新列, 升级后必须 ALTER 补齐, 否则新代码读写崩溃。
    (
        "lease_until",
        "wake_queue",
        (
            "ALTER TABLE wake_queue ADD COLUMN lease_until REAL NOT NULL DEFAULT 0",
            "ALTER TABLE wake_queue ADD COLUMN retry_after REAL NOT NULL DEFAULT 0",
            "ALTER TABLE wake_queue ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE wake_queue ADD COLUMN last_error TEXT NOT NULL DEFAULT ''",
        ),
    ),
    (
        "closed_at",
        "task_runs",
        "ALTER TABLE task_runs ADD COLUMN closed_at REAL NOT NULL DEFAULT 0",
    ),
    # G2 补：artifact_records 主键独立化迁移（3.txt:303）。顺序敏感：
    # 1) 加 content_digest 列 + 同项回填旧行（旧 artifact_id 值即原 digest；
    #    回填绑定在 ADD 的条件上——列刚加的这次启动才执行，之后跳过；
    #    此时列名仍叫 artifact_id，回填引用旧名）→ 2) 加 content_path →
    #    3) 主键列改名 artifact_id→artifact_record_id（RENAME 保留主键
    #    约束，sqlite ≥ 3.25）。全新建库已用新 schema，三项全部跳过。
    (
        "content_digest",
        "artifact_records",
        (
            "ALTER TABLE artifact_records ADD COLUMN content_digest TEXT NOT NULL DEFAULT ''",
            "UPDATE artifact_records SET content_digest = artifact_id "
            "WHERE content_digest = ''",
        ),
    ),
    (
        "content_path",
        "artifact_records",
        "ALTER TABLE artifact_records ADD COLUMN content_path TEXT NOT NULL DEFAULT ''",
    ),
    (
        "artifact_record_id",
        "artifact_records",
        "ALTER TABLE artifact_records RENAME COLUMN artifact_id TO artifact_record_id",
    ),
)


_RUNTIME_MIGRATION_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_wake_queue_lease ON wake_queue(status, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_task_runs_closed_at ON task_runs(closed_at)",
    "CREATE INDEX IF NOT EXISTS idx_task_runs_open_page ON task_runs(closed_at, created_at, task_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_run_id ON agent_runs(run_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_current_attempt ON agent_runs(current_attempt_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_attempts_status_ended ON agent_attempts(status, ended_at)",
    # 候选只遍历非终态attempt与created运行，历史done行不参与维护页及排序。
    "CREATE INDEX IF NOT EXISTS idx_agent_attempts_stale_time ON agent_attempts(started_at, agent_run_id, attempt_id) "
    "WHERE status IN ('running','created','unknown')",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_created_time ON agent_runs(created_at, agent_run_id) WHERE status='created'",
    "CREATE INDEX IF NOT EXISTS idx_tool_operations_status ON tool_operations(status)",
    "CREATE INDEX IF NOT EXISTS idx_resource_locks_attempt ON resource_locks(attempt_id)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_task_run ON runtime_events(task_run_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_resource_mutations_state ON resource_mutations(state)",
    *CURRENT_OBLIGATION_INDEX_SQL,
)


# LLM: RuntimeDB 迁移仅对内部固定表名查询 PRAGMA 元数据，操作失败返回 False；不接受外部表名，不在此执行 DDL 或提交。
# 函数用途: 检查旧数据库是否已经包含某列，供幂等迁移决定是否补列。
def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        return any(
            row["name"] == column
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        )
    except sqlite3.OperationalError:
        return False


# 协议代际常数：1=全内联旧格式；2=外置 tool_result_blob.v1；3=已切换存储布局。仅域激活时显式升代。
RUNTIME_DB_SCHEMA_GENERATION_INLINE = 1
RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS = 2
RUNTIME_DB_SCHEMA_GENERATION_STORAGE = 3
RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION = RUNTIME_DB_SCHEMA_GENERATION_STORAGE

TOOL_RESULT_BLOB_GENERATION_OWNER_KEY = "tool_result_blob_generation_owner"
TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY = "tool_result_blob_prior_schema_generation"
TOOL_RESULT_BLOB_GENERATION_OWNER = "tool_result_blob.v1"


def read_runtime_schema_generation(
    conn: sqlite3.Connection,
    *,
    metadata_present: bool | None = None,
) -> tuple[bool, int, str | None]:
    """读取 runtime.db metadata 中的当前代际；未知高代际抛出 StoreSchemaNewerError。"""
    if metadata_present is None:
        metadata_present = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone() is not None
        )
    if not metadata_present:
        return False, 0, None
    row = conn.execute("SELECT value FROM metadata WHERE key='schema_generation'").fetchone()
    if row is None:
        return True, 0, None
    value = row[0]
    if not isinstance(value, str) or not value.isdecimal():
        raise ValueError('STORE_SCHEMA_INVALID')
    generation = require_schema_generation(
        {'schema_generation': int(value)},
        supported=RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION,
    )
    return True, generation, value


_read_runtime_schema_generation = read_runtime_schema_generation


STORAGE_LAYOUT_PRIOR_KEY = "storage_layout_prior_headers.v1"
STORAGE_LAYOUT_EXPORT_TOKEN_KEY = "storage_layout_export.v1"
_STORAGE_HEADER_KEYS = ("schema_generation", TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY)
_STORAGE_GENERATION = str(RUNTIME_DB_SCHEMA_GENERATION_STORAGE)
_BLOB_GENERATION = str(RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS)


def storage_header_state(conn):
    """只读四个确定的键；不存在与文本值（包括 blob 的 absent 标记）分开保存。"""
    rows = dict(conn.execute(
        "SELECT key, value FROM metadata WHERE key IN (?, ?, ?, ?)",
        (*_STORAGE_HEADER_KEYS, STORAGE_LAYOUT_PRIOR_KEY),
    ))
    return {key: rows.get(key) for key in _STORAGE_HEADER_KEYS}, rows.get(STORAGE_LAYOUT_PRIOR_KEY)


def checked_storage_prior(headers):
    if (not isinstance(headers, dict) or headers.keys() != set(_STORAGE_HEADER_KEYS)
            or any(value is not None and not isinstance(value, str) for value in headers.values())
            or headers["schema_generation"] not in (None, "0", "1", "2")):
        raise ValueError("STORAGE_FENCE_INVALID_PRIOR: 原代际记录不完整，保留当前布局，等待恢复。")
    return headers


def recorded_storage_prior(record):
    if not isinstance(record, str):
        raise ValueError("STORAGE_FENCE_MISSING_PRIOR: 缺少原代际记录，不能回退。")
    return checked_storage_prior(load_strict_json(record))


def storage_headers(conn):
    """当前旧代头，或第三代保存的交还头；不接受推测值。"""
    headers, record = storage_header_state(conn)
    if headers["schema_generation"] == _STORAGE_GENERATION:
        return recorded_storage_prior(record), True
    if record is not None:
        raise ValueError("STORAGE_FENCE_STALE_PRIOR")
    return checked_storage_prior(headers), False


def published_blob_headers(prior):
    """按旧版 INSERT OR IGNORE 推导首写后像；空字符串也算已有值，不改冻结清单。"""
    published = checked_storage_prior(prior).copy()
    origin = published["schema_generation"]
    if origin != _BLOB_GENERATION:
        published["schema_generation"] = _BLOB_GENERATION
        if published[TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY] is None:
            published[TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY] = "absent" if origin is None else origin
        if published[TOOL_RESULT_BLOB_GENERATION_OWNER_KEY] is None:
            published[TOOL_RESULT_BLOB_GENERATION_OWNER_KEY] = TOOL_RESULT_BLOB_GENERATION_OWNER
    return published


def save_storage_blob_prior(conn, record, prior):
    published = published_blob_headers(prior)
    result = conn.execute("UPDATE metadata SET value=? WHERE key=? AND value=?",
                          (json.dumps(published, sort_keys=True), STORAGE_LAYOUT_PRIOR_KEY, record))
    if result.rowcount != 1 or storage_headers(conn) != (published, True):
        raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 交还头已变化，撤销本次操作，待稳定后重试。")
    return published


def _publish_switched_blob(conn):
    headers, record = storage_header_state(conn)
    if headers["schema_generation"] != _STORAGE_GENERATION:
        raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 代际已变化，撤销本次操作，待稳定后重试。")
    if record is None:  # 裸三代没有切换记录，不创建、不猜测；恢复时仍会拒绝。
        return
    prior = recorded_storage_prior(record)
    if prior["schema_generation"] == _BLOB_GENERATION:
        return
    # 正常结算已持有写事务。独立首写才启动既有写栅栏，重新核实读到的前像。
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        if storage_header_state(conn) != (headers, record):
            raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 代际已变化，撤销本次操作，待稳定后重试。")
    if conn.execute("SELECT 1 FROM metadata WHERE key=?", (STORAGE_LAYOUT_EXPORT_TOKEN_KEY,)).fetchone() is not None:
        # 已冻结的原头由持票交还修补；遗留票不应阻塞日常结算。
        return
    save_storage_blob_prior(conn, record, prior)


def ensure_tool_result_blob_schema_generation(conn: sqlite3.Connection) -> bool:
    """在当前写事务内原子发布 tool_result_blob.v1 代际围栏，返回本次是否首次升代。"""
    return _publish_blob_generation(conn, _read_runtime_schema_generation(conn))


def _publish_blob_generation(conn, header):
    metadata_present, generation, raw_value = header
    if not metadata_present:
        raise ValueError('STORE_SCHEMA_INVALID')
    if generation == RUNTIME_DB_SCHEMA_GENERATION_STORAGE:
        # 只推进将来要交还的头；线上仍是第三代，没有对当前代际作升代。
        _publish_switched_blob(conn)
        return False
    if generation >= RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS:
        return False
    prior = "absent" if raw_value is None else str(generation)
    conn.execute(
        "INSERT OR IGNORE INTO metadata(key, value) VALUES (?, ?)",
        (TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY, prior),
    )
    conn.execute(
        "INSERT OR IGNORE INTO metadata(key, value) VALUES (?, ?)",
        (TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, TOOL_RESULT_BLOB_GENERATION_OWNER),
    )
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES ('schema_generation', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS),),
    )
    return True


def has_live_tool_result_blobs(conn: sqlite3.Connection) -> bool:
    """按主键索引存在性检查是否存在 tool_operation_result_blobs 外置引用行。"""
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_operation_result_blobs'"
    ).fetchone()
    if present is None:
        return False
    return conn.execute("SELECT 1 FROM tool_operation_result_blobs LIMIT 1").fetchone() is not None


_has_live_tool_result_blobs = has_live_tool_result_blobs


def adopt_tool_result_blob_generation_in_tx(conn: sqlite3.Connection) -> bool:
    """在当前写事务内为已有未打标外置引用的库原子写入代际 2 与 prior/owner 元数据。"""
    return _adopt_verified_blob_generation(conn, _read_runtime_schema_generation(conn))


def _adopt_verified_blob_generation(conn, header):
    metadata_present, generation, _ = header
    if not metadata_present or generation >= RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS:
        return False
    if not _has_live_tool_result_blobs(conn):
        return False
    return _publish_blob_generation(conn, header)


_adopt_tool_result_blob_generation_in_tx = adopt_tool_result_blob_generation_in_tx


# LLM: metadata是原runtime.db唯一header；只查询，不建表，不将忙或坏库当代际0。先发R1到所有写者后才允许提升代际。
# 函数用途: 每次借用读写或只读连接前拒绝较新存储，旧库缺header按0处理。
def require_runtime_schema_generation(
    conn: sqlite3.Connection, *, metadata_present: bool | None = None,
) -> tuple[bool, int, str | None]:
    return _read_runtime_schema_generation(conn, metadata_present=metadata_present)


def _verify_runtime_borrow(conn, identity, *, metadata_present=None):
    # data_version 只能在同一物理连接内比较。先取版本再读 header，避免把旧结论盖到并发提交的新版本。
    physical = getattr(conn, "_target", conn)
    if identity is None or not isinstance(physical, TrackedSQLiteConnection) or conn.in_transaction:
        require_runtime_schema_generation(conn, metadata_present=metadata_present)
        return
    stamp = identity, conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0]
    if getattr(physical, "_verified_runtime_schema", None) == stamp:
        return
    present, _, _ = require_runtime_schema_generation(conn, metadata_present=metadata_present)
    physical._verified_runtime_schema = stamp if present else None


_ROLLBACK_TO = re.compile(r'ROLLBACK\s+(?:TRANSACTION\s+)?TO\b', re.I)


# LLM: 只包一次领域借用，不改变物理连接类型/缓存所有权；写锁与header核验同事务，拒绝隐式提交脚本绕过栅栏。
# 类用途: 让所有原Runtime写者在首写前原子核验代际，纯查询不占写锁。
class RuntimeWriteFence:
    # LLM: 生命周期由原connection上下文负责，不在构造阶段抢写锁。db_path 只作 S5-10 每库写等待的键，不参与任何判定。
    # 函数用途: 为当前借用绑定原始连接与库路径。
    def __init__(self, connection, db_path=None):
        self._connection = connection
        self._write_key = None if db_path is None else str(db_path)
        # 等这笔事务提交后才做的事；回滚就不做了。
        self.after_commits: list[Callable[[], None]] = []

    # LLM: SQL分类只放行明确只读入口，其余保守获取写锁；不支持任意脚本拆分或迁移重解释。
    #   S5-10：BEGIN IMMEDIATE 的耗时（SQLite 忙等写锁，含失败）按库记入写等待窗口。
    # 函数用途: 在任何可能写入的SQL之前，用同一写事务重核代际。
    def _prepare(self, sql):
        statement = re.sub(r'\A(?:\s+|;+|--[^\n]*(?:\n|$)|/\*.*?\*/)*', '', sql, flags=re.S)
        command = statement.split(None, 1)[0].rstrip(';').upper() if statement.strip() else ''
        if command in {'COMMIT', 'END', 'ROLLBACK'}:
            return self._finish_by_statement(command, statement)
        if command in {'', 'SELECT', 'EXPLAIN', 'VALUES'}:
            return None
        if command == 'PRAGMA' and re.match(r'PRAGMA\s+(?:\w+\.)?(?:table_info|table_xinfo|index_list|index_info|foreign_key_list)\s*\(', statement, re.I):
            return None
        if re.fullmatch(r'PRAGMA\s+(?:auto_vacuum|data_version|freelist_count|page_count|page_size)\s*;?\s*', statement, re.I):
            return None
        # 忙等是本连接的设置，不写库；维护片的 TRUNCATE 前后要临时改它（S2-8）。
        if re.fullmatch(r'PRAGMA\s+busy_timeout\s*(?:=\s*\d+\s*)?;?\s*', statement, re.I):
            return None
        # 页维护不改业务行，且 SQLite 要求在事务外执行；仍复核原连接代际。
        if re.fullmatch(r'(?:VACUUM|PRAGMA\s+wal_checkpoint\((?:PASSIVE|TRUNCATE)\))\s*;?\s*', statement, re.I):
            require_runtime_schema_generation(self._connection)
            return None
        return self._begin_write(command)

    # 函数用途: 本连接自己的提交、回滚语句原样交给 SQLite 执行；整笔回滚时丢掉等提交后才做的事。
    def _finish_by_statement(self, command, statement):
        if command == 'ROLLBACK' and not _ROLLBACK_TO.match(statement):
            self.after_commits.clear()
        return None

    # 函数用途: 整笔回滚，等提交后才做的事一起丢掉。
    def rollback(self):
        self.after_commits.clear()
        self._connection.rollback()

    # 函数用途: 还没有写事务时先拿写锁并在锁内重核代际；语句本身就是 BEGIN 时返回它的游标。
    def _begin_write(self, command):
        if not self._connection.in_transaction:
            self._apply_commit_durability()
            asked = health_metrics.monotonic()
            try:
                cursor = self._connection.execute('BEGIN IMMEDIATE')
            finally:
                if self._write_key is not None:
                    health_metrics.SQLITE_DB_WRITE_WAIT.observe(health_metrics.monotonic() - asked, self._write_key)
            try:
                # 首写总在写锁内重读。DDL 不一定增加 total_changes，回滚也不沿用写前凭据。
                physical = getattr(self._connection, "_target", self._connection)
                if isinstance(physical, TrackedSQLiteConnection):
                    physical._verified_runtime_schema = None
                header = require_runtime_schema_generation(self._connection)
                _adopt_verified_blob_generation(self._connection, header)
            except BaseException:
                self._connection.rollback()
                raise
            if command == 'BEGIN':
                return cursor
        return None

    # LLM: synchronous 只能在事务外切换；按物理连接记忆原等级，未声明的事务恢复原等级，复用连接不把上一事务等级带入下一事务。
    # 函数用途: 在开始写事务前把物理连接切到本事务声明的落盘等级（从未切换且未声明时不发语句）。
    def _apply_commit_durability(self):
        durability = current_commit_durability()
        physical = getattr(self._connection, '_target', self._connection)
        # 标准库连接无属性字典且从不跨借用复用，由本次栅栏记忆；可复用的跟踪连接记在物理对象上。
        holder = physical if hasattr(physical, '__dict__') else self
        state = holder.__dict__.get('_runtime_synchronous')
        if durability is None and state is None:
            return
        if state is None:
            level = int(self._connection.execute('PRAGMA synchronous').fetchone()[0])
            original = ('OFF', 'NORMAL', 'FULL', 'EXTRA')[level]
            state = holder.__dict__['_runtime_synchronous'] = [original, original]
        wanted = durability.value if durability is not None else state[0]
        if state[1] != wanted:
            self._connection.execute(f'PRAGMA synchronous={wanted}')
            state[1] = wanted

    # LLM: 每次提交/回滚后下一首写重新走栅栏；业务参数原样传给SQLite。
    # 函数用途: 在原execute入口保护事务开头。
    def execute(self, sql, parameters=()):
        cursor = self._prepare(sql)
        return _RuntimeFenceCursor(self, cursor if cursor is not None
                                   else execute_runtime_statement(self._connection, sql, parameters))

    # LLM: 批写与单写共享同一个写锁和header，不能按行重借库。
    # 函数用途: 保护原executemany入口。
    def executemany(self, sql, parameters):
        self._prepare(sql)
        return _RuntimeFenceCursor(self, self._connection.executemany(sql, parameters))

    # LLM: sqlite executescript会先隐式提交，不能保留同事务核验；原Runtime调用方没有该入口。
    # 函数用途: 明确拒绝能够绕开事务边界的脚本执行。
    def executescript(self, script):
        raise ValueError('runtime executescript bypasses generation transaction fence')

    # LLM: 手工游标仍走同一栅栏，不暴露游标connection作为旁路。
    # 函数用途: 返回保护后的原游标。
    def cursor(
        self, factory: Callable[[sqlite3.Connection], sqlite3.Cursor] | None | EllipsisType = ...,
    ) -> _RuntimeFenceCursor:
        # 不给factory须沿底层默认入口；显式None保留普通连接与跟踪连接各自的原合同。
        cursor = self._connection.cursor() if factory is ... else self._connection.cursor(factory)
        return _RuntimeFenceCursor(self, cursor)

    # LLM: 保持原提交/回滚/trace等接口和lease有效性检查，不接管物理关闭。
    # 函数用途: 透传非SQL连接接口。
    def __getattr__(self, name):
        return getattr(self._connection, name)

    # LLM: row_factory设置仍由原lease记录恢复，不扩大缓存寿命。
    # 函数用途: 透传原行工厂读取。
    @property
    def row_factory(self):
        return _unwrap_fence_row_factory(self._connection.row_factory)

    # LLM: 设置委托原连接/lease，归还仍按既有协议恢复；自定义回调拿栅栏游标，不经回调参数取到lease或物理连接。
    # 函数用途: 保留原行工厂设置接口。
    @row_factory.setter
    def row_factory(self, value):
        self._connection.row_factory = _FenceRowFactory.bind(self, value)


_JOINED_SERIAL = itertools.count(1)


# LLM: 同一线程对同一个库只能有一笔写事务，另开连接去写就是自己等自己。读直接用外层那条连接，看得到外层还没提交的改动；
#   写先立一个保存点，commit 只释放保存点，rollback 只撤到保存点，真正的提交与落盘等级归最外层。
# 类用途: 本线程已在这个库里开着写事务时，再借到的连接。
class JoinedRuntimeTransaction(RuntimeWriteFence):
    def __init__(self, outer):
        super().__init__(outer._connection)
        self._outer = outer
        self.after_commits = outer.after_commits
        self._savepoint = ''
        self._callbacks_before = 0

    # 函数用途: 外层还没拿写锁就先拿，读到的内容从此刻起固定。
    def begin_outer(self):
        if not self._connection.in_transaction:
            self._outer.execute('BEGIN IMMEDIATE')

    def _begin_write(self, command):
        cursor = None
        if not self._savepoint:
            self.begin_outer()
            self._savepoint = f'joined_{next(_JOINED_SERIAL)}'
            self._callbacks_before = len(self.after_commits)
            cursor = self._connection.execute(f'SAVEPOINT {self._savepoint}')
        return (cursor or self._connection.execute('SELECT 1 WHERE 0')) if command == 'BEGIN' else None

    def _finish_by_statement(self, command, statement):
        if _ROLLBACK_TO.match(statement):
            return None
        self.rollback() if command == 'ROLLBACK' else self.commit()
        return self._connection.execute('SELECT 1 WHERE 0')

    def commit(self):
        if self._savepoint and self._connection.in_transaction:
            self._connection.execute(f'RELEASE {self._savepoint}')
        self._savepoint = ''

    def rollback(self):
        if self._savepoint and self._connection.in_transaction:
            self._connection.execute(f'ROLLBACK TO {self._savepoint}')
            self._connection.execute(f'RELEASE {self._savepoint}')
            del self.after_commits[self._callbacks_before:]
        self._savepoint = ''


# 函数用途: 并进本线程已经开着的写事务；离开时没提交的改动只撤自己的，行工厂还给外层。
@contextmanager
def joined_runtime_transaction(outer) -> Iterator[JoinedRuntimeTransaction]:
    conn, row_factory = JoinedRuntimeTransaction(outer), outer.row_factory
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.rollback()
        outer.row_factory = row_factory


# LLM: sqlite3.Row与非callable原样交SQLite；回调参数再包同一栅栏，读取时还原调用方原工厂身份。
# 类用途: 让行工厂回调拿到的游标与手工游标同样受租期和首写栅栏约束。
class _FenceRowFactory:
    # LLM: 只记录栅栏与原回调，不执行回调也不缓存行。
    # 函数用途: 绑定行转换回调和所属栅栏。
    def __init__(self, fence, factory):
        self.fence = fence
        self.factory = factory

    # LLM: 标准行工厂不改形状，避免改变C接口的sqlite3.Row语义。
    # 函数用途: 按需为自定义回调包栅栏。
    @classmethod
    def bind(cls, fence, factory):
        if factory is sqlite3.Row or not callable(factory):
            return factory
        return cls(fence, factory)

    # LLM: 行数据与回调结果原样返回；游标访问仍由底层lease核租期。
    # 函数用途: 以栅栏游标调用原行工厂。
    def __call__(self, cursor, row):
        return self.factory(_RuntimeFenceCursor(self.fence, cursor), row)


# 函数用途: 读取行工厂时还原调用方设置的原回调。
def _unwrap_fence_row_factory(value):
    return value.factory if isinstance(value, _FenceRowFactory) else value


# LLM: 只封装SQL执行与connection属性，其余游标事实来自原SQLite/lease。
# 类用途: 防手工游标绕过首写核验。
class _RuntimeFenceCursor:
    # LLM: 物理游标仍由原连接所有者负责回收。
    # 函数用途: 记录游标及所属代际栅栏。
    def __init__(self, connection, cursor):
        self._fence = connection
        self._cursor = cursor

    # LLM: 反查连接只返回栅栏本身；先读底层游标connection以核lease租期，过期游标不能借此重新取到连接。
    # 函数用途: 保留游标反查连接接口而不放大寿命。
    @property
    def connection(self):
        _ = self._cursor.connection
        return self._fence

    # LLM: 获取写锁后才交给原游标执行；BEGIN已由栅栏执行时不重复嵌套。
    # 函数用途: 保护手工游标单条SQL。
    def execute(self, sql, parameters=()):
        cursor = self._fence._prepare(sql)
        if cursor is None:
            execute_runtime_statement(self._fence._connection, sql, parameters, cursor=self._cursor)
        else:
            cursor.close()
        return self

    # LLM: 同一事务保护整批写入，参数迭代器不提前消耗。
    # 函数用途: 保护手工游标批量SQL。
    def executemany(self, sql, parameters):
        self._fence._prepare(sql)
        self._cursor.executemany(sql, parameters)
        return self

    # LLM: 与连接脚本入口同样拒绝隐式提交，不模拟SQL解析器。
    # 函数用途: 禁止手工游标脚本绕过栅栏。
    def executescript(self, script):
        return self._fence.executescript(script)

    # LLM: fetch/描述/close沿原游标生命周期执行。
    # 函数用途: 透传原游标读取接口。
    def __getattr__(self, name):
        value = getattr(self._cursor, name)
        return _unwrap_fence_row_factory(value) if name == 'row_factory' else value

    # LLM: 公开属性写入交原游标/lease核租期，不能只落在包装对象上；行工厂回调同样包栅栏。
    # 函数用途: 保留arraysize/row_factory等游标属性设置接口。
    def __setattr__(self, name, value):
        if name.startswith('_'):
            object.__setattr__(self, name, value)
            return
        if name == 'row_factory':
            value = _FenceRowFactory.bind(self._fence, value)
        setattr(self._cursor, name, value)

    # LLM: 不复制结果集，不延长原游标寿命；开始遍历前由原游标核租期。
    # 函数用途: 保留游标逐行遍历接口。
    def __iter__(self):
        iter(self._cursor)
        return self

    # LLM: 行内容与异常均由原游标返回。
    # 函数用途: 读取原游标下一行。
    def __next__(self):
        return next(self._cursor)


# LLM: RuntimeSchemaMixin 只向前补当前仍被消费的列；禁止为了清理旧库而
# 自动 DROP，避免升级时破坏用户历史，旧 acceptance 表仅作为惰性遗留数据。
#   完成摘要与初始化同事务，连接工厂只在显式作用域跟踪语句，不改变独立 transaction 调用方。
# 类用途: 初始化 runtime.db、执行安全的幂等迁移并提供 SQLite 连接。
class RuntimeSchemaMixin:
    """连接与建表。模式对齐 local_storage.schema（WAL+外键+busy_timeout）。"""

    def _heal_runtime_db_before_open(self) -> None:
        if self.read_only or self.existing_only or runtime_db_exclusive_owned(self.db_path):
            return
        scope = current_connection_scope() if owns_connection_scope() else None
        salvage_key = ("runtime_salvage_clear", Path(os.path.abspath(self.db_path))) if scope is not None else None
        if scope is not None and salvage_key in scope.directories and not runtime_db_recovery_pending(self.db_path):
            return
        if not (os.path.lexists(f"{self.db_path}{SALVAGE_REQUEST_SUFFIX}") or runtime_db_recovery_pending(self.db_path)):
            if scope is not None:
                scope.remember_directory(salvage_key, True)
            return
        from .salvage import recover_runtime_database

        report = recover_runtime_database(self.db_path, expected_identity=runtime_db_identity(self.db_path))
        if report["status"] not in {"healthy", "recovered", "already_recovered", "superseded"}:
            raise runtime_db_recovery_error(report)

    def _observe_runtime_db_error(self, error: BaseException, identity) -> None:
        if owns_connection_scope():
            scope = current_connection_scope()
            abs_path = Path(os.path.abspath(self.db_path))
            scope.directories.pop(("runtime_salvage_clear", abs_path), None)
            scope.directories.pop(("kept_verified", abs_path), None)
        classification = classify_sqlite_operational_error(error)
        if classification != "integrity_review":
            if isinstance(error, sqlite3.Error):
                error.sqlite_operational_classification = classification
            return
        details = runtime_db_corruption_details(error)
        if not details:
            return
        error.sqlite_operational_classification = classification
        report = {"status": "requires_recovery", "path": str(self.db_path),
                  "identity": identity, "error": details}
        if not self.read_only and not self.existing_only and not runtime_db_exclusive_owned(self.db_path):
            from .salvage import recover_runtime_database

            note_runtime_db_corruption(self.db_path, error, expected_identity=identity)
            try:
                report = recover_runtime_database(self.db_path, expected_identity=identity)
            except Exception as failure:
                report.update(reason="recovery_failed", recovery_error=type(failure).__name__)
        error.runtime_db_recovery = report

    # LLM: 先读持久摘要，未命中时用写事务再次核对；迁移和盖章同提交，不引入进程内 owner 缓存。
    # 函数用途: 新库或旧副本才建表迁移，正常重复构造只查询一次结构摘要。
    def _init_runtime_schema(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._runtime_connection() as conn:
            self._install_runtime_schema(conn)

    # LLM: 调用者持有同一物理连接；既有指纹和写事务双查只让真正安装者盖章，绝不删除存量表。
    # 函数用途: 在新建或丢失的库上原子安装原schema，返回本次是否实际安装。
    def _install_runtime_schema(self, conn) -> bool:
        fingerprint = schema_fingerprint((_BASE_RUNTIME_SQL, _RUNTIME_MIGRATIONS, _RUNTIME_MIGRATION_SQL))
        if schema_is_current(conn, fingerprint):
            metadata_present, generation, _ = _read_runtime_schema_generation(conn)
            if (not metadata_present or generation >= RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS
                    or not _has_live_tool_result_blobs(conn)):
                return False
            before_changes = conn.total_changes
            owns_tx = not getattr(conn, "in_transaction", False)
            if owns_tx:
                conn.execute("BEGIN IMMEDIATE")
            try:
                adopted = _adopt_tool_result_blob_generation_in_tx(conn)
                if owns_tx:
                    conn.commit()
                return adopted or conn.total_changes > before_changes
            except BaseException:
                if owns_tx and getattr(conn, "in_transaction", False):
                    conn.rollback()
                raise
        # LLM: 只在尚未建任何表的新库启用增量回收；存量库绝不在连接时转换（与 local.db 同口径）。
        if conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        before_changes = conn.total_changes
        conn.execute("BEGIN IMMEDIATE")
        try:
            if schema_is_current(conn, fingerprint):
                adopted = _adopt_tool_result_blob_generation_in_tx(conn)
                if adopted or conn.total_changes > before_changes:
                    conn.commit()
                    return True
                conn.rollback()
                return False
            new_database = conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None
            # 同名旧索引若已存在，继续由 SQLite 维护。存量库沿既有 current-run partial
            # 索引做退役核验，无须同步扫描历史 agent_runs 补建此索引。
            schema_sql = _BASE_RUNTIME_SQL if new_database else tuple(
                statement for statement in _BASE_RUNTIME_SQL if statement != _AGENT_RUNS_ACTIVE_TREE_INDEX_SQL
            )
            self._execute_runtime_schema(conn, schema_sql)
            self._apply_runtime_migrations(conn)
            # 存量库只在明确维护窗口扫旧历史，新建空库可在原事务内直接建索引。
            if new_database:
                conn.execute(TOOL_OPERATION_EQUIVALENT_INDEX_SQL)
                conn.execute(TOOL_OPERATION_CREATED_INDEX_SQL)
                conn.execute("INSERT INTO metadata(key,value) VALUES(?,?)", (RECORDS_SINCE_KEY, repr(time.time())))
            stamp_schema(conn, fingerprint)
            if not new_database:
                _adopt_tool_result_blob_generation_in_tx(conn)
            conn.commit()
            return True
        except BaseException:
            if getattr(conn, "in_transaction", False):
                conn.rollback()
            raise

    # LLM: 迁移只补当前代码仍消费的列；旧功能残表保留为惰性历史，不能在
    # 启动时做破坏性清库；迁移后索引也由声明 SQL 执行并进入完成摘要。
    # 函数用途: 幂等升级存量 runtime.db，并处理并发初始化竞态。
    @staticmethod
    def _apply_runtime_migrations(conn: sqlite3.Connection) -> None:
        """幂等迁移存量库，只补当前运行时仍需要的列。

        并发安全：多个连接可能同时初始化同一库（Gateway/后台 worker 共用
        owner 权威库）。目标态是「列存在」：
        - 检测到列 → 跳过；
        - 未检测到 → ALTER；并发窗口内另一连接已 ALTER（duplicate）→
          视为迁移已达成，不抛错。
        """
        for column, table, alter_sql in _RUNTIME_MIGRATIONS:
            if _table_has_column(conn, table, column):
                continue
            # 迁移项支持单条 SQL 或同条件多语句元组（G2 回填绑定 ADD 条件）。
            statements = alter_sql if isinstance(alter_sql, tuple) else (alter_sql,)
            for statement in statements:
                try:
                    conn.execute(statement)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
                    # 并发连接已先完成本列迁移，目标态已达成。
        # WK-INT: 状态机索引在迁移后统一确保（列可能由 ALTER 补上，基础
        # schema 阶段建索引会因列缺失失败；CREATE IF NOT EXISTS 幂等）。
        RuntimeSchemaMixin._execute_runtime_schema(conn, _RUNTIME_MIGRATION_SQL)

    # LLM: RuntimeDB 在调用方同一 schema 事务逐条执行固定 SQL，不使用会隐式提交的 executescript；失败必须由原事务回滚。
    # 函数用途: 执行建表及迁移语句，保持 schema 初始化的原子提交边界。
    @staticmethod
    def _execute_runtime_schema(conn: sqlite3.Connection, statements: tuple[str, ...]) -> None:
        for statement in statements:
            conn.execute(statement)

    # LLM: ro 和 existing_only 都禁初始化和 WAL 切换；控制面短写默认零等待，显式结清可等待 SQLite 写锁。
    #   每次真实 connect 才设 PRAGMA；显式请求作用域内工厂跟踪游标，其余保持标准库连接。
    # 函数用途: 打开对应访问模式的物理连接，写模式沿既有 WAL 与外键设置。
    def _runtime_connect(self) -> sqlite3.Connection:
        read_only = getattr(self, "read_only", False)
        existing_only = getattr(self, "existing_only", False)
        mode = "ro" if read_only else "rw"
        address = self.db_path.resolve().as_uri() + "?mode=" + mode if read_only or existing_only else str(self.db_path)
        busy_timeout_ms = 30000
        if existing_only:
            busy_timeout_ms = 0 if read_only else getattr(self, "_existing_write_busy_timeout_ms", 0)
        # 读写连接都经租期借出，归还时要能关掉没读完的游标。
        factory = sqlite_connection_factory() if read_only or existing_only else TrackedSQLiteConnection
        if (read_only or existing_only) and factory is TrackedSQLiteConnection:
            factory = _RuntimeReadConnection
        # 60TUI-W1：停放打开（只在 _shared_connector 为本库调用工厂期间）用可跟踪游标并允许异线程独占借用；原生打开之前
        #   （代次门已持 SH）取库与代次锁身份，标记可停放时比对（与 connect_projection_sqlite 的 S3-11a/T4-10 同口径）。
        shareable = not (read_only or existing_only) and shareable_open_requested(self.db_path)
        if shareable:
            factory = TrackedSQLiteConnection
        # 停放的连接不留语句缓存，原因同 connect_projection_sqlite：语句可能要由建它的线程释放，换线程后会互等。
        options = {"check_same_thread": False, "cached_statements": 0} if shareable else {}
        birth = []
        if (read_only or existing_only) and not os.path.lexists(self.db_path):
            # ro/existing_only 的 URI 打开本就不建库；缺库时不进代次门，免得为不存在的库建目录与锁侧车。
            raise sqlite3.OperationalError("unable to open database file")

        # 函数用途: 在代次门内原生打开运行库；可停放打开时先记下打开前的库与代次锁身份。
        def open_native():
            remaining = model_read_timeout_ms()
            initial_ms = busy_timeout_ms if remaining is None else min(busy_timeout_ms, remaining)
            if shareable:
                from ..io.sqlite_probe import lowest_free_descriptor

                # 只记新开前的候选号，不持有 FD；首次停放借回仍需按 inode 复核并重读文件头。
                birth.append((parked_runtime_facts(self.db_path), lowest_free_descriptor()))
            return sqlite3.connect(address, timeout=initial_ms / 1000, uri=read_only or existing_only, factory=factory, **options)

        remaining = model_read_timeout_ms()
        wait = None if remaining is None else remaining / 1000
        # 普通读写在原连接预算内等同库归还。现存库控制面和模型短读沿用各自的短期限。
        deadline = None if existing_only or read_only or remaining is not None else time.monotonic() + busy_timeout_ms / 1000
        conn = guarded_runtime_connect(
            self.db_path, open_native, admission_wait_seconds=0.0 if existing_only else wait,
            database_deadline=deadline,
        )
        conn.row_factory = sqlite3.Row
        try:
            if read_only or existing_only:
                # transaction() 也可只读直开，不一定经过 _runtime_connection 的只读门。
                require_runtime_schema_generation(conn)
            else:
                present = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone() is not None
                if not present and self._install_runtime_schema(conn):
                    logger.warning("SQLITE_SCHEMA_REINSTALLED store=runtime_db path=%s", self.db_path)
                identity = runtime_db_identity(self.db_path) if isinstance(conn, TrackedSQLiteConnection) else None
                _verify_runtime_borrow(conn, identity, metadata_present=True)
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.OperationalError:
                    pass
            if not read_only:
                # S2-8：归还不再 checkpoint，WAL 回绕时截到上限，防止一次突发后长期占着高水位。上限是连接级设置，
                #   existing_only 的维护连接（runtime_history 通道的批量删除与检查点）同样要设；它只改句柄字段、不取锁。
                conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        except BaseException as error:
            _close_runtime_after_error(conn, error)
            raise
        if shareable:
            # 固定设置都已在这次打开里做完；_shared_connector 据此把连接标为可停放（身份不符时照旧归还即关闭）。
            conn._cross_thread_shareable = True
            conn._shareable_facts, conn._header_fd_near = birth[0] if birth else (None, None)
        return conn

    @contextmanager
    def _runtime_read_snapshot(self, *, deadline=None, busy_wait=False):
        """同一只读页的查询共享快照，普通连接也不为读取申请写锁。"""
        connection = (self._runtime_connection() if deadline is None
                      else self._runtime_connection(deadline=deadline, busy_wait=busy_wait))
        with connection as conn:
            if isinstance(conn, JoinedRuntimeTransaction):
                conn.begin_outer()
            if conn.in_transaction:
                yield conn
                return
            native = conn._connection if isinstance(conn, RuntimeWriteFence) else conn
            native.execute("BEGIN")
            try:
                yield conn
            finally:
                native.rollback()

    # 函数用途: 返回本线程正在这个库上开着的写事务连接；只读借用不并入，仍读已提交的内容。
    def _open_thread_transaction(self) -> RuntimeWriteFence | None:
        from ..user_space import kept_files

        return None if self.read_only else kept_files.open_transaction(self.db_path)

    @contextmanager
    def _short_parked_runtime_connection(self, opener: object = RUNTIME_PARKED_TAG) -> Iterator[sqlite3.Connection]:
        """独立短租，退出即归还停放栈；不能并入调用者可能跨网络等待的连接缓存。"""
        with (sqlite_connection_scope(enabled=False), parked_runtime_connection_reuse(opener),
              self._runtime_connection() as conn):
            yield conn

    # LLM: 原F1只按path/read_only缓存；新增C existing_only须独立短连接，不能继承或污染原30秒rw预算。
    #   Count0/read_only及transaction原生命周期保持，不flush旧缓存，不自动提交。
    # 函数用途: 借用原库连接，C现存库写入结束即关闭，正常请求仍用原F1作用域。
    @contextmanager
    def _runtime_connection(
        self, *, deadline: float | None = None, prepare_read_facilities: bool = False, busy_wait: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        outer = self._open_thread_transaction()
        if outer is not None:
            with joined_runtime_transaction(outer) as conn:
                yield conn
            return
        if not self.read_only:
            self._heal_runtime_db_before_open()
        identity = runtime_db_identity(self.db_path)
        try:
            if self.read_only:
                from ..io.readonly_sqlite import readonly_sqlite_connection

                # 普通预览保留30秒读取预算；显式existing_only控制面读写均零等待，不创建应用锁。
                if runtime_db_recovery_pending(self.db_path):
                    retire_local_idle_runtime_connections(self.db_path)
                    raise RuntimeDatabaseDeferred('recovery_intent')
                timeout = 0.0 if self.existing_only else 30.0
                if busy_wait:
                    # 实测别处关掉本库最后一条连接时约独占 2 毫秒，首读零等待会报 SQLITE_BUSY；调用方用自己的时限等。
                    timeout = max(0.0, deadline - time.monotonic())
                remaining = model_read_timeout_ms()
                if remaining is not None and not self.existing_only:
                    timeout = min(timeout, remaining / 1000)
                    cutoff = time.monotonic() + timeout
                    deadline = min(cutoff, deadline) if deadline is not None else cutoff
                with readonly_sqlite_connection(
                    self.db_path, blocking=not self.existing_only, deadline=deadline,
                    timeout=timeout, require_private_directory=False, busy_wait=busy_wait,
                    # 只有原进程停机交接显式要求 SQLite 准备读设施；普通发现与收口不创建冷 WAL/SHM。
                    stable_wal_snapshot=self.existing_only and not prepare_read_facilities,
                ) as conn:
                    conn.row_factory = sqlite3.Row
                    # 统一只读门安装、归因并清除本租期的进度回调；覆盖它会丢失截止证据。
                    require_runtime_schema_generation(conn)
                    if runtime_db_recovery_pending(self.db_path):
                        retire_local_idle_runtime_connections(self.db_path)
                        raise RuntimeDatabaseDeferred('recovery_intent')
                    yield conn
                return
            with self._runtime_connection_scope(identity) as conn:
                yield conn
        except BaseException as error:
            self._observe_runtime_db_error(error, identity)
            raise

    @contextmanager
    def _kept_read_connection(self) -> Iterator[sqlite3.Connection]:
        """同一回合连接作用域内复用已核验身份的运行库读借用，重复读不再重复核对路径。"""
        if (self.read_only or self.existing_only or not owns_connection_scope()
                or self._open_thread_transaction() is not None):
            with self._runtime_connection() as conn:
                yield conn
            return
        scope = current_connection_scope()
        abs_path = Path(os.path.abspath(self.db_path))
        verified_key = ("kept_verified", abs_path)
        cached_identity = scope.directories.get(verified_key)
        if cached_identity is not None and not runtime_db_recovery_pending(abs_path):
            identity = cached_identity
        else:
            self._heal_runtime_db_before_open()
            identity = runtime_db_identity(self.db_path)
            if identity is not None:
                scope.remember_directory(verified_key, identity)
        try:
            with self._runtime_connection_scope(identity) as conn:
                yield conn
        except BaseException as error:
            self._observe_runtime_db_error(error, identity)
            raise

    @contextmanager
    def _runtime_connection_scope(self, identity=None) -> Iterator[sqlite3.Connection]:
        # 只读借用由 _runtime_connection 直接打开，不经过可触发恢复写入的通用作用域。
        if self.existing_only:
            conn = self._runtime_connect()
            original = None
            try:
                remaining = model_read_timeout_ms()
                with sqlite_attempt_busy_timeout(conn, remaining) if remaining is not None else nullcontext():
                    yield RuntimeWriteFence(conn, self.db_path)
            except BaseException as error:
                original = error
                raise
            finally:
                _close_runtime_after_error(conn, original)
            return
        opener = _RUNTIME_PARKING_OPENER.get()
        # 本次借用若刚新开物理连接，_runtime_connect 已在同一连接核过代际；复用时核对物理连接上的已验证版本。
        fresh = []

        def connect():
            conn = self._runtime_connect()
            fresh.append(conn)
            return conn

        with scoped_guarded_connection(
            self.db_path, False, connect, shared=opener or RUNTIME_PARKED_TAG, park_new=opener is not None,
            verified_identity=identity,
        ) as conn:
            remaining = model_read_timeout_ms()
            with sqlite_attempt_busy_timeout(conn, remaining) if remaining is not None else nullcontext():
                if not fresh:
                    _verify_runtime_borrow(conn, identity)
                yield RuntimeWriteFence(conn, self.db_path)
