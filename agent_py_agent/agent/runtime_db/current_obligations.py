"""按主键和当前义务partial索引证明终态，不枚举同实体全部历史运行。"""
from __future__ import annotations

import math
import stat
from dataclasses import dataclass
from pathlib import Path

from .operations import (
    AGENT_RUN_TERMINAL_STATUSES,
    ATTEMPT_STATUS_PENDING,
    ATTEMPT_STATUS_RECOVERED,
    OP_CLAIMED,
    OP_EXECUTING,
    OP_UNKNOWN,
    RUN_STATUS_LEGACY_CREATED,
    exec_lock_scope,
)

_RUN_OPEN = ' AND '.join("status IS NOT '" + value + "'" for value in sorted(AGENT_RUN_TERMINAL_STATUSES))
_WAKE_OPEN = "status IS NOT 'consumed' AND status IS NOT 'cancelled' AND status IS NOT 'done'"

# 声明由RuntimeSchemaMixin统一安装并进入原schema指纹；读侧INDEXED BY缺失时只能未知保留。
CURRENT_OBLIGATION_INDEX_SQL = (
    f'CREATE INDEX IF NOT EXISTS idx_task_runs_current_task ON task_runs(task_id,task_run_id) WHERE {_RUN_OPEN}',
    f'CREATE INDEX IF NOT EXISTS idx_agent_runs_current_run ON agent_runs(run_id,task_run_id) WHERE {_RUN_OPEN}',
    f'CREATE INDEX IF NOT EXISTS idx_wake_queue_current_task ON wake_queue(root_task_id) WHERE {_WAKE_OPEN}',
    f'CREATE INDEX IF NOT EXISTS idx_wake_queue_current_run ON wake_queue(root_run_id) WHERE {_WAKE_OPEN}',
)


def runtime_evidence_paths(home: Path):
    """只跳过从未初始化的存量空库；有日志、换代、读错和空规范库均不能证明无债。"""
    from .schema import runtime_db_path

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
            if db.lstat() != info or db.parent.lstat() != parent:
                raise ValueError("legacy runtime database changed during inspection")
            continue
        yield db


def has_orphan_obligations(conn) -> bool:
    """只决定是否继续巡检；旧 schema 缺索引、读失败交调用方按未知保留。"""
    return bool(conn.execute(
        f"SELECT EXISTS(SELECT 1 FROM agent_runs INDEXED BY idx_agent_runs_current_run WHERE {_RUN_OPEN}) "
        "OR EXISTS(SELECT 1 FROM agent_attempts INDEXED BY idx_agent_attempts_status_ended "
        "WHERE status IN ('created', ?, 'running')) "
        "OR EXISTS(SELECT 1 FROM tool_operations INDEXED BY idx_tool_operations_status "
        "WHERE status=? OR (status=? AND handler_started_at>0))",
        (ATTEMPT_STATUS_PENDING, OP_EXECUTING, OP_CLAIMED),
    ).fetchone()[0])


def _identities(values):
    values = tuple(dict.fromkeys(values))
    if len(values) > 512 or any(type(value) is not str or not value for value in values):
        raise ValueError('current_obligation_identity_batch_invalid')
    return values


def _requested(ids):
    return 'WITH requested(id) AS (VALUES ' + ','.join('(?)' for _ in ids) + ') '


def pending_wake_ids(conn, ids, *, kind):
    ids = _identities(ids)
    if not ids:
        return set()
    column, index = (('root_task_id', 'idx_wake_queue_current_task') if kind == 'task' else
                     ('root_run_id', 'idx_wake_queue_current_run') if kind == 'run' else (None, None))
    if column is None:
        raise ValueError('current_obligation_scope_invalid')
    query = (_requested(ids) + f'SELECT id FROM requested r WHERE EXISTS('
             f'SELECT 1 FROM wake_queue INDEXED BY {index} WHERE {column}=r.id AND {_WAKE_OPEN} LIMIT 1)')
    return {row[0] for row in conn.execute(query, ids)}


def closed_task_ids(conn, ids):
    """结果最多与请求key数相同；历史库存只做存在性seek，非终态只读当前集合。"""
    ids = _identities(ids)
    if not ids:
        return set()
    marks = ','.join('?' for _ in ids)
    known = {row[0] for row in conn.execute(_requested(ids) + 'SELECT id FROM requested r WHERE EXISTS('
        'SELECT 1 FROM task_runs INDEXED BY idx_task_runs_task WHERE task_id=r.id LIMIT 1)', ids)}
    active = {row[0] for row in conn.execute(f'SELECT DISTINCT task_id FROM task_runs INDEXED BY idx_task_runs_current_task '
        f'WHERE {_RUN_OPEN} AND task_id IN ({marks})', ids)}
    # CROSS JOIN固定从当前AgentRun集合开始，避免优化器对每个旧TaskRun再探子执行体。
    agent_open = _RUN_OPEN.replace('status', 'a.status')
    active.update(row[0] for row in conn.execute('SELECT DISTINCT t.task_id FROM agent_runs a '
        'INDEXED BY idx_agent_runs_current_run CROSS JOIN task_runs t '
        f'WHERE {agent_open} AND t.task_run_id=a.task_run_id AND t.task_id IN ({marks})', ids))
    return known - active - pending_wake_ids(conn, ids, kind='task')


def recorded_run_ids(conn, ids):
    """精确业务run存在性seek；旧副本没有本批身份时不要求它拥有新维护索引。"""
    ids = _identities(ids)
    if not ids:
        return set()
    return {row[0] for row in conn.execute(_requested(ids) + 'SELECT id FROM requested r WHERE EXISTS('
        'SELECT 1 FROM agent_runs INDEXED BY idx_agent_runs_run_id WHERE run_id=r.id LIMIT 1)', ids)}


def closed_attempt_bindings(conn, run_attempts):
    """原launch必须携准确attempt主键；只有旧run_id而无代次的日志保持未知。"""
    runs = _identities(run_attempts)
    attempts = _identities(run_attempts.values())
    if not runs or len(attempts) != len(runs):
        return False, set()
    marks = ','.join('?' for _ in attempts)
    rows = conn.execute('SELECT aa.attempt_id,aa.status,a.run_id,a.status,t.status,t.task_id '
        'FROM agent_attempts aa JOIN agent_runs a ON a.agent_run_id=aa.agent_run_id '
        f'JOIN task_runs t ON t.task_run_id=a.task_run_id WHERE aa.attempt_id IN ({marks})', attempts).fetchall()
    if len(rows) != len(attempts):
        return False, set()
    task_ids = set()
    attempt_terminal = AGENT_RUN_TERMINAL_STATUSES | {ATTEMPT_STATUS_RECOVERED}
    for attempt, status, run, agent_status, task_status, task in rows:
        if (run_attempts.get(run) != attempt or status not in attempt_terminal
                or agent_status not in AGENT_RUN_TERMINAL_STATUSES or task_status not in AGENT_RUN_TERMINAL_STATUSES):
            return False, set()
        task_ids.add(task)
    if pending_wake_ids(conn, runs, kind='run') or pending_wake_ids(conn, task_ids, kind='task'):
        return False, set()
    return True, task_ids


@dataclass(frozen=True)
class ChildBinding:
    owner_id: str
    task_id: str
    task_run_id: str
    agent_run_id: str
    run_id: str
    attempt_id: str
    parent_id: str
    root_id: str
    require_closed_parent: bool

    def wake_ids(self):
        return tuple(dict.fromkeys(filter(None, (self.task_id, self.run_id, self.parent_id, self.root_id))))


def _quiet_run(conn, run):
    """只接受完整且已经退出的代次。截断、异常遗留锁和未知工具效果均保留。"""
    key = run["agent_run_id"]
    if conn.execute("SELECT 1 FROM resource_locks WHERE canonical_scope=?", (exec_lock_scope(key),)).fetchone():
        return False
    attempts = conn.execute(
        "SELECT a.attempt_id,a.attempt_generation,a.status,a.ended_at,"
        "EXISTS(SELECT 1 FROM resource_locks WHERE attempt_id=a.attempt_id) AS locked,"
        "EXISTS(SELECT 1 FROM resource_mutations WHERE attempt_id=a.attempt_id AND state IN ('DIRTY','MUTATING')) AS dirty "
        "FROM agent_attempts a WHERE agent_run_id=? ORDER BY attempt_generation DESC LIMIT 65", (key,),
    ).fetchall()
    if len(attempts) > 64 or any(
        row["status"] not in AGENT_RUN_TERMINAL_STATUSES | {ATTEMPT_STATUS_RECOVERED}
        or not math.isfinite(row["ended_at"]) or row["ended_at"] <= 0 or row["locked"] or row["dirty"]
        for row in attempts
    ):
        return False
    latest = (attempts[0]["attempt_id"], attempts[0]["attempt_generation"]) if attempts else ("", 0)
    if latest != (run["current_attempt_id"], run["current_attempt_generation"]):
        return False
    if not attempts and conn.execute("SELECT 1 FROM tool_operations WHERE agent_run_id=? LIMIT 1", (key,)).fetchone():
        return False
    return not conn.execute(
        "SELECT 1 FROM tool_operations WHERE agent_run_id=? AND status IN (?,?,?) LIMIT 1",
        (key, OP_EXECUTING, OP_UNKNOWN, OP_CLAIMED),
    ).fetchone()


def quiet_child_status(conn, binding: ChildBinding):
    """在同一快照复核 owner、同树直接父级、执行代次、锁和未消费唤醒。None 不允许写入。"""
    rows = conn.execute(
        "SELECT ar.*,t.owner_id,tr.task_id FROM agent_runs ar "
        "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id JOIN tasks t ON t.task_id=tr.task_id "
        "WHERE ar.run_id=? LIMIT 2", (binding.run_id,)
    ).fetchall()
    if len(rows) != 1:
        return None
    run = rows[0]
    if ((run["owner_id"], run["task_id"], run["task_run_id"], run["agent_run_id"], run["current_attempt_id"])
            != (binding.owner_id, binding.task_id, binding.task_run_id, binding.agent_run_id, binding.attempt_id)
            or run["status"] not in RUN_STATUS_LEGACY_CREATED | AGENT_RUN_TERMINAL_STATUSES
            or not _quiet_run(conn, run)):
        return None
    if binding.require_closed_parent or run["status"] in RUN_STATUS_LEGACY_CREATED:
        parent = conn.execute("SELECT * FROM agent_runs WHERE agent_run_id=? AND task_run_id=?",
                              (run["parent_agent_run_id"], binding.task_run_id)).fetchone()
        if (not binding.parent_id or not parent or parent["run_id"] != binding.parent_id
                or parent["status"] not in AGENT_RUN_TERMINAL_STATUSES or not _quiet_run(conn, parent)):
            return None
    children = conn.execute("SELECT status FROM agent_runs WHERE parent_agent_run_id=? LIMIT 65",
                            (binding.agent_run_id,)).fetchall()
    if len(children) > 64 or any(row["status"] not in AGENT_RUN_TERMINAL_STATUSES for row in children):
        return None
    if any(pending_wake_ids(conn, binding.wake_ids(), kind=kind) for kind in ("run", "task")):
        return None
    return run["status"]
