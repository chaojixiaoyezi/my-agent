"""按主键和当前义务partial索引证明终态，不枚举同实体全部历史运行。"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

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
NEVER_STARTED = "never_started_parent_ended"

# 声明由RuntimeSchemaMixin统一安装并进入原schema指纹；读侧INDEXED BY缺失时只能未知保留。
# LLM: 这四种事件每问一句都写，查它们的语句都带着运行号，走 agent_run_seq 就够；按类型翻找的都是少见的事件。只给少见的建类型索引，
#   每次开跑和收口就少改几页。查少见事件的语句必须原样带上这一段，SQLite 才会用这个只管一部分行的索引。
# 函数用途: 给出“不是每问都写的那四种事件”这一段条件，建索引和查询用同一句。
def rare_event(alias: str = "") -> str:
    return f"{alias}event_type NOT IN ('agent_run.completed','agent_run.created','task.created','task_run.closed')"


# LLM: 每问一句都有一次新的执行开始又结束，绝大多数还没有上级。只给没结束的执行和真有上级的执行建索引，开跑和收口就少改几页，
#   历史再多也不拖慢。查它们的语句要原样带上这两段条件，SQLite 才会用这种只管一部分行的索引。
# 函数用途: 给出“这一轮执行还没有结束”这一段条件。
def open_attempt(alias: str = "") -> str:
    return f"{alias}status IN ('created','pending','running','unknown')"


# 函数用途: 给出“这个执行有上级”这一段条件，查谁的孩子时用。
def has_parent(alias: str = "") -> str:
    return f"{alias}parent_agent_run_id<>''"


# 函数用途: 投影只收尚未送达的前台恢复，读取时仍用同一条件核对原事件。
def pending_foreground_event():
    return (
        "e.event_type='attempt_recovered' AND CASE WHEN json_valid(e.payload_json) THEN "
        "json_extract(e.payload_json,'$.operator')='foreground-user-turn' END "
        "AND NOT EXISTS (SELECT 1 FROM runtime_events d WHERE d.attempt_id=e.attempt_id "
        "AND d.event_type='foreground_recovery_notice_delivered')"
    )


def foreground_event_candidates(conn, agent_run_id: str, thread_id: str) -> tuple[str, ...]:
    # 待办只供定位。按事件序号合并两条命中路径，再从同一快照核对原文、送达和任务树。
    rows = conn.execute(
        "SELECT e.attempt_id FROM ("
        "SELECT seq FROM pending_foreground_targets WHERE agent_run_id=:run AND :run<>'' UNION "
        "SELECT seq FROM pending_foreground_targets WHERE thread_id=:thread AND :thread<>'') p "
        "CROSS JOIN runtime_events e ON e.seq=p.seq "
        f"WHERE {pending_foreground_event()} AND ((e.agent_run_id=:run AND :run<>'') OR ("
        "CASE WHEN json_valid(e.payload_json) THEN "
        "json_extract(e.payload_json,'$.recovery_target')='child_agent_run' "
        "AND json_extract(e.payload_json,'$.thread_id')=:thread AND :thread<>'' END "
        "AND EXISTS (SELECT 1 FROM agent_runs ar CROSS JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
        "CROSS JOIN tasks t ON t.task_id=tr.task_id WHERE ar.agent_run_id=e.agent_run_id AND t.thread_id=:thread))) "
        "ORDER BY +e.rowid",
        {"run": agent_run_id, "thread": thread_id},
    ).fetchall()
    return tuple(str(item[0]) for item in rows)


def project_foreground_targets(*, inserted: bool) -> str:
    # 一次尝试可以留下多条恢复。子轮的会话取自事件，任务改绑时仍由读端实时核实。
    where = "p.attempt_id=NEW.attempt_id AND " if inserted else ""
    return (
        "INSERT INTO pending_foreground_targets(attempt_id,seq,agent_run_id,thread_id) "
        "SELECT e.attempt_id,e.seq,e.agent_run_id,CASE WHEN json_valid(e.payload_json) THEN "
        "CASE WHEN json_extract(e.payload_json,'$.recovery_target')='child_agent_run' "
        "THEN json_extract(e.payload_json,'$.thread_id') END END "
        "FROM pending_foreground_recoveries p CROSS JOIN runtime_events e "
        "INDEXED BY idx_runtime_events_attempt ON e.attempt_id=p.attempt_id "
        f"WHERE {where}{pending_foreground_event()}"
    )


# 函数用途: 只在恢复或送达事件改变时按尝试号复核，旧版写入和保留清理也在原事务里同步。
def _refresh_pending_attempt(source):
    return (
        f"DELETE FROM pending_foreground_recoveries WHERE attempt_id={source}.attempt_id; "
        "INSERT INTO pending_foreground_recoveries(attempt_id) "
        "SELECT e.attempt_id FROM runtime_events e INDEXED BY idx_runtime_events_attempt "
        f"WHERE e.attempt_id={source}.attempt_id AND {pending_foreground_event()} LIMIT 1; "
    )


# 只给未交接的事件加定位键。旧写者仍走原表的触发器，删除送达记录时会重新出现。
def foreground_obligation_schema():
    events = "('attempt_recovered','foreground_recovery_notice_delivered')"
    return (
        "CREATE TABLE IF NOT EXISTS pending_foreground_recoveries (attempt_id TEXT PRIMARY KEY) WITHOUT ROWID",
        "CREATE TABLE IF NOT EXISTS pending_foreground_targets (attempt_id TEXT, seq INTEGER, "
        "agent_run_id TEXT, thread_id TEXT, PRIMARY KEY(attempt_id,seq)) WITHOUT ROWID",
        "CREATE INDEX IF NOT EXISTS idx_foreground_target_run ON pending_foreground_targets(agent_run_id)",
        "CREATE INDEX IF NOT EXISTS idx_foreground_target_thread ON pending_foreground_targets(thread_id) "
        "WHERE thread_id IS NOT NULL",
        "CREATE TRIGGER IF NOT EXISTS sync_foreground_target_delete AFTER DELETE ON pending_foreground_recoveries "
        "BEGIN DELETE FROM pending_foreground_targets WHERE attempt_id=OLD.attempt_id; END",
        "CREATE TRIGGER IF NOT EXISTS sync_foreground_target_insert AFTER INSERT ON pending_foreground_recoveries "
        f"BEGIN {project_foreground_targets(inserted=True)}; END",
        *(f"CREATE TRIGGER IF NOT EXISTS sync_foreground_recovery_{verb} AFTER {verb} ON runtime_events "
          f"WHEN {source}.event_type IN {events} BEGIN {_refresh_pending_attempt(source)} END"
          for verb, source in (("insert", "NEW"), ("delete", "OLD"))),
        # 原触发器没覆盖运行号和事件序号的改动。升级时在原迁移事务内换掉。
        "DROP TRIGGER IF EXISTS sync_foreground_recovery_update",
        "CREATE TRIGGER sync_foreground_recovery_update AFTER UPDATE ON runtime_events "
        f"WHEN OLD.event_type IN {events} OR NEW.event_type IN {events} BEGIN "
        f"{_refresh_pending_attempt('OLD')}{_refresh_pending_attempt('NEW')} END",
    )


# 建它要把整张事件表读一遍，用了几个月的库要十几秒：新库当场建，老库先用列完全一样的那条旧索引，由空闲车道换成它。
RARE_EVENT_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_rare_type ON runtime_events(event_type, agent_run_id, attempt_id, seq) "
    f"WHERE {rare_event()}"
)
CURRENT_OBLIGATION_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_agent_attempts_open_time ON agent_attempts(started_at, agent_run_id, attempt_id, status) "
    f"WHERE {open_attempt()}",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_child_of ON agent_runs(parent_agent_run_id, task_run_id, status, agent_run_id) "
    f"WHERE {has_parent()}",
    f'CREATE INDEX IF NOT EXISTS idx_task_runs_current_task ON task_runs(task_id,task_run_id) WHERE {_RUN_OPEN}',
    f'CREATE INDEX IF NOT EXISTS idx_agent_runs_current_run ON agent_runs(run_id,task_run_id) WHERE {_RUN_OPEN}',
    f'CREATE INDEX IF NOT EXISTS idx_wake_queue_current_task ON wake_queue(root_task_id) WHERE {_WAKE_OPEN}',
    f'CREATE INDEX IF NOT EXISTS idx_wake_queue_current_run ON wake_queue(root_run_id) WHERE {_WAKE_OPEN}',
)


def has_orphan_obligations(conn) -> bool:
    """只决定是否继续巡检；旧 schema 缺索引、读失败交调用方按未知保留。"""
    return bool(conn.execute(
        f"SELECT EXISTS(SELECT 1 FROM agent_runs INDEXED BY idx_agent_runs_current_run WHERE {_RUN_OPEN}) "
        "OR EXISTS(SELECT 1 FROM agent_attempts INDEXED BY idx_agent_attempts_open_time "
        f"WHERE {open_attempt()} AND status IN ('created', ?, 'running')) "
        "OR EXISTS(SELECT 1 FROM tool_operations INDEXED BY idx_tool_operations_status "
        "WHERE status=? OR (status=? AND handler_started_at>0))",
        (ATTEMPT_STATUS_PENDING, OP_EXECUTING, OP_CLAIMED),
    ).fetchone()[0])


def has_running_attempt(conn, *, started_after: float) -> bool:
    """给定时刻以后开始、现在还在跑的执行轮：它的进程可能无声死掉，巡检不能放慢。"""
    return bool(conn.execute(
        "SELECT EXISTS(SELECT 1 FROM agent_attempts INDEXED BY idx_agent_attempts_open_time "
        f"WHERE {open_attempt()} AND status='running' AND started_at>?)", (started_after,),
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
    # 只有容量维护在原创建者已退出、规范记录仍是首版时提交；普通静止回收不接受 pending。
    planning_metadata: str = ""

    def wake_ids(self):
        ids = self.task_id, self.task_run_id, self.agent_run_id, self.run_id, self.parent_id, self.root_id
        return tuple(dict.fromkeys(filter(None, ids)))


def _quiet_run(conn, run):
    """只接受完整且已经退出的代次。截断、异常遗留锁和未知工具效果均保留。"""
    key = run["agent_run_id"]
    if conn.execute("SELECT 1 FROM resource_locks WHERE canonical_scope=?", (exec_lock_scope(key),)).fetchone():
        return False
    attempts = conn.execute(
        "SELECT a.attempt_id,a.attempt_generation,a.status,a.ended_at,"
        "EXISTS(SELECT 1 FROM resource_locks WHERE attempt_id=a.attempt_id) AS locked,"
        "(EXISTS(SELECT 1 FROM resource_mutations WHERE attempt_id=a.attempt_id AND state<'STABLE') OR "
        " EXISTS(SELECT 1 FROM resource_mutations WHERE attempt_id=a.attempt_id AND state>'STABLE')) AS dirty "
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


def _unlaunched_child(conn, run, binding, parent):
    """同写事务核对完整首代；pending 已被预留、曾有工具或任何其它执行痕迹，都不能算未派发。"""
    key, attempt = binding.agent_run_id, binding.attempt_id
    rows = conn.execute("SELECT * FROM agent_attempts WHERE agent_run_id=? LIMIT 2", (key,)).fetchall()
    if len(rows) != 1 or not attempt or rows[0]["metadata_json"] != binding.planning_metadata:
        return False
    row = rows[0]
    meta = json.loads(binding.planning_metadata)
    origin = meta["planning_origin"]
    if (not parent or parent["current_attempt_id"] != origin["parent_attempt_id"]
            or not parent["current_attempt_id"] or run["workspace_epoch"] != 1
            or run["current_attempt_generation"] != 1 or row["attempt_generation"] != 1
            or row["attempt_id"] != attempt or row["started_at"] != run["created_at"]
            or not math.isfinite(row["started_at"]) or row["started_at"] <= 0):
        return False
    ownership = conn.execute(
        "SELECT t.conversation_task_id,t.thread_id,tr.metadata_json FROM tasks t "
        "JOIN task_runs tr ON tr.task_id=t.task_id WHERE t.task_id=? AND tr.task_run_id=?",
        (binding.task_id, binding.task_run_id),
    ).fetchone()
    if (parent["role"] != "main" or not ownership or not origin["task"] or not origin["thread"]
            or tuple(ownership) != (origin["task"], origin["thread"], "{}")):
        return False
    parent_attempt = conn.execute(
        "SELECT status FROM agent_attempts WHERE attempt_id=? AND agent_run_id=?",
        (parent["current_attempt_id"], parent["agent_run_id"]),
    ).fetchone()
    if not parent_attempt or parent_attempt["status"] != parent["status"]:
        return False
    expected = {"lifecycle": "pending", "takeover_generation": 1, "planning_origin": origin}
    if run["status"] == "cancelled":
        # 上次事务已完成、规范元数据未写完：只补同一条耐久回执，不接管其它取消。
        expected["planning_outcome"] = NEVER_STARTED
        if row["status"] != "cancelled" or row["ended_at"] <= 0 or row["ended_at"] != run["updated_at"]:
            return False
    elif (run["status"] != "created" or row["status"] != ATTEMPT_STATUS_PENDING or row["ended_at"] != 0
          or run["updated_at"] != run["created_at"]):
        return False
    if meta != expected or type(meta["takeover_generation"]) is not int:
        return False
    events = conn.execute(
        "SELECT event_type,attempt_id,task_run_id,payload_json,created_at FROM runtime_events "
        "WHERE agent_run_id=? ORDER BY seq LIMIT 4", (key,),
    ).fetchall()
    if ([e["event_type"] for e in events] != ["task.created", "agent_run.created"] +
            (["agent_run.completed"] if run["status"] == "cancelled" else [])
            or any(e["attempt_id"] != attempt or e["task_run_id"] != binding.task_run_id for e in events)
            or any(e["payload_json"] != "{}" or e["created_at"] != run["created_at"] for e in events[:2])):
        return False
    if len(events) == 3 and (events[2]["created_at"] != run["updated_at"]
                             or json.loads(events[2]["payload_json"]).get("runtime_reason") != NEVER_STARTED):
        return False
    delegation = conn.execute(
        "SELECT parent_agent_run_id, child_agent_run_id, child_attempt_id FROM delegations WHERE delegation_id=?",
        (run["delegation_id"],),
    ).fetchone()
    if not delegation or tuple(delegation) != (parent["agent_run_id"], key, attempt):
        return False
    return not conn.execute(
        "SELECT 1 WHERE EXISTS(SELECT 1 FROM resource_locks WHERE canonical_scope=? OR attempt_id=?) "
        "OR EXISTS(SELECT 1 FROM resource_mutations WHERE attempt_id=?) "
        "OR EXISTS(SELECT 1 FROM workspace_bindings WHERE agent_run_id=?) "
        "OR EXISTS(SELECT 1 FROM thread_stop_fences WHERE attempt_id=?) "
        "OR EXISTS(SELECT 1 FROM tool_operations WHERE agent_run_id=? OR attempt_id=?) "
        "OR EXISTS(SELECT 1 FROM attempt_tool_generations WHERE attempt_id=?) "
        "OR EXISTS(SELECT 1 FROM runtime_events WHERE attempt_id=? AND agent_run_id<>?) "
        f"OR EXISTS(SELECT 1 FROM agent_runs WHERE parent_agent_run_id=? AND {has_parent()})",
        (exec_lock_scope(key), attempt, attempt, key, attempt, key, attempt, attempt, attempt, key, key),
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
            or (not binding.planning_metadata and not _quiet_run(conn, run))):
        return None
    if binding.planning_metadata or binding.require_closed_parent or run["status"] in RUN_STATUS_LEGACY_CREATED:
        parent = conn.execute("SELECT * FROM agent_runs WHERE agent_run_id=? AND task_run_id=?",
                              (run["parent_agent_run_id"], binding.task_run_id)).fetchone()
        if (not binding.parent_id or not parent or parent["run_id"] != binding.parent_id
                or parent["status"] not in AGENT_RUN_TERMINAL_STATUSES or not _quiet_run(conn, parent)):
            return None
        root = conn.execute("SELECT task_run_id,parent_agent_run_id FROM agent_runs WHERE run_id=? LIMIT 2",
                            (binding.root_id,)).fetchall()
        if len(root) != 1 or root[0]["task_run_id"] != binding.task_run_id or root[0]["parent_agent_run_id"]:
            return None
        if binding.planning_metadata and not _unlaunched_child(conn, run, binding, parent):
            return None
        if not binding.planning_metadata and run["status"] == "cancelled":
            # 未派发结清的写盘中断由原证据链续写，不能被普通 quiet 回收改成另一个原因。
            row = conn.execute("SELECT metadata_json FROM agent_attempts WHERE attempt_id=?",
                               (binding.attempt_id,)).fetchone()
            if row and "planning_outcome" in str(row[0]):
                if json.loads(row[0]).get("planning_outcome") == NEVER_STARTED:
                    return None
    children = conn.execute(f"SELECT status FROM agent_runs WHERE parent_agent_run_id=? AND {has_parent()} LIMIT 65",
                            (binding.agent_run_id,)).fetchall()
    if len(children) > 64 or any(row["status"] not in AGENT_RUN_TERMINAL_STATUSES for row in children):
        return None
    if any(pending_wake_ids(conn, binding.wake_ids(), kind=kind) for kind in ("run", "task")):
        return None
    return run["status"]
