# LLM: 新existing_only只供真实C原库写入，禁止初始化/迁移；它不借F1普通rw连接，也不成为第二RuntimeDB权威。
# 模块用途: 在原仓储上选择只读、普通或现存库零等待模式，SQL和默认行为保持。
# LLM: 执行权与 current CAS 共用原 RuntimeDB；查询可禁止初始化和写入，未启动收口同事务核对无操作，联测 UNKNOWN 与换代。
#   wakes_need_attention只合并读取候选条件，不能更改或缓存实际到期、领取、回收与取消状态。
# 模块用途: 保存任务、执行轮和委托关系，以事务领取和收回执行权，并提供不修改原账的结果查询。
"""Owner runtime.db 权威实体仓储（3.txt A/C/D/F 节落地面）。

职责：
- 主链（A.4）：Task → TaskRun → AgentRun 树 → AgentAttempt 的创建与读取。
- 不可变委托（A.7）：child 必须先建自己的 AgentAttempt 才能被 delegate。
- current attempt pointer（F.2/F.3）：create_attempt 以 CAS 递增 generation
  并替换 agent_runs.current_attempt_id；旧 attempt 的身份与执行事实不可改写，
  但其生命周期必须在换代事务内收口，不能留下非 current 的幽灵 RUNNING。
- WorkspaceBinding / root claims（D 节）：绑定承载可读写根集合与 epoch，
  同一物理写根在库内唯一声明（D.5）。
- runtime_events（A.3）：append-only 权威事件流，每事件追到 attempt（A.8）。

所有 ID 由 B.1 统一生成器（common.id_generator.new_id）铸造，本模块不手拼。
"""

# LLM: runtime.db 只保存 Task 身份与 TaskRun/AgentRun/Attempt 的执行生命周期；
# 禁止把已退休的机器验收合同或 Task 业务完成状态重新接回这个权威仓储。
# 冷 owner 的精确恢复与启动扫描共用进程死亡证明，展示投影不得覆盖 current attempt。
# 换代清理保留已确认 STABLE 资源，不把旧执行失去权限等同于其已完成副作用变得未知。
# 取消以同一写事务核对原 attempt/status；UNKNOWN 的执行锁与恢复障碍不能随资源停止清除。
# 模块用途: 管理 owner 级任务身份、每次执行、代理树、工具操作和恢复状态。

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypedDict

_REQUEST_STAGE_TIMING: ContextVar[dict | None] = ContextVar("runtime_request_stage_timing", default=None)


# LLM: 请求词法作用域的纯遥测，不进入签名业务 payload，不签发执行权。
# 函数用途: 把已观测阶段时间交给本线程实际创建的 attempt。
@contextmanager
def request_stage_timing_scope(stages: dict):
    token = _REQUEST_STAGE_TIMING.set(stages)
    try:
        yield
    finally:
        _REQUEST_STAGE_TIMING.reset(token)


# LLM: 仅供同线程观察同步，不从遥测恢复身份或权限。
# 函数用途: 返回当前阶段字典，缺席时不构造执行来源。
def current_request_stage_timing() -> dict | None:
    return _REQUEST_STAGE_TIMING.get()


# LLM: attempt_id 由仓储铸造后绑定，阶段副本只进 metadata_json。
# 函数用途: 生成绑定真实 attempt 的开工时刻及前序阶段账。
def _attempt_stage_metadata(attempt_id: str) -> dict:
    stages = _REQUEST_STAGE_TIMING.get()
    if not stages:
        return {}
    return {"request_stage_timing": {**stages, "attempt_id": attempt_id, "attempt_started_at": time.time()}}

# LLM: 与 scheduler P0-4 共用同一套进程死亡证明判定（RUN-01），禁止另写第二份判死实现；
#   启动指纹统一取自 common.heartbeat（跨平台字符串），比较走 start_time_matches 双口径
#   （旧数字记录与字符串指纹都能核验，核验不了不判死）。
from ..common.heartbeat import (
    process_start_time as _proc_start_time,
)
from ..common.heartbeat import (
    start_time_matches,
)
from ..common.id_generator import new_id
from ..common.startup_checkpoint import startup_checkpoint
from ..common.strict_json import load_strict_json
from ..contracts.effect_settlement import (
    SETTLEMENT_FAILED,
    SETTLEMENT_NOT_STARTED,
    SETTLEMENT_PARTIAL,
    SETTLEMENT_UNKNOWN,
    classify_effect_settlement,
)
from ..conversation.business_contracts import BusinessExecutionContext, HostParentExecutionRef
from ..io.sqlite_error_codes import sqlite_error_codes
from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
from ..owner_activity_index import note_orphan_change
from ..scheduler.repository import (
    _process_state as _proc_state,
)
from .current_obligations import (
    _RUN_OPEN,
    NEVER_STARTED,
    ChildBinding,
    has_orphan_obligations,
    has_parent,
    has_running_attempt,
    open_attempt,
    quiet_child_status,
    rare_event,
)
from .delivery_operations import RuntimeDeliveryMixin, conn_row_to_event
from .executor_liveness import executor_exit_reason
from .host_commands import (
    HostCommandBinding,
    HostCommandIdentity,
    HostCommandRequest,
    insert_host_command,
    read_host_command,
    read_host_command_by_operation,
)
from .input_lifecycle import RuntimeInputLifecycleMixin, _notify_wake_writer
from .operations import (
    _ATTEMPT_TERMINAL_STATUSES,
    AGENT_RUN_TERMINAL_STATUSES,
    ATTEMPT_EFFECT_DISPOSITIONS,
    ATTEMPT_STATUS_PENDING,
    ATTEMPT_STATUS_RECOVERED,
    ATTEMPT_STATUS_UNKNOWN,
    EXEC_LOCK_GRACE_SECONDS,
    EXEC_LOCK_LEASE_SECONDS,
    EXEC_LOCK_SCOPE_PREFIX,
    LOST_OPERATION_SQL,
    OP_CANCELLED,
    OP_CLAIMED,
    OP_EXECUTING,
    OP_FAILED,
    OP_SUCCEEDED,
    OP_UNKNOWN,
    RUN_STATUS_LEGACY_CREATED,
    BackgroundFailedRootAuthorityRequired,
    RuntimeConflictError,
    RuntimeExecutionBusyError,
    RuntimeOperationsMixin,
    RuntimeRecoveryRequiredError,
    RuntimeStopFenced,
    _unknown_operation_outcome,
    directory_id_for_opaque,
    exec_lock_scope,
    holder_is_alive,
    require_unfenced_attempt,
)
from .recovery_guard import (
    RUNTIME_WRITE_BUSY_TIMEOUT_MS,
    RUNTIME_WRITE_RETRY_BUDGET_SECONDS,
    classify_sqlite_operational_error,
    file_identity_this_wakeup,
    retry_transient_sqlite_busy,
    sqlite_attempt_busy_timeout,
)
from .run_creation import RunCreation, RunCreationIdentity, create_run_chain, prepare_run_identity
from .schema import (
    RECORDS_LOST_KEY,
    RECORDS_SINCE_KEY,
    RuntimeSchemaMixin,
    RuntimeWriteFence,
    _close_runtime_after_error,
    joined_runtime_transaction,
    runtime_db_identity,
)

_SKILL_REFERENCE_FIELDS = ("skill_snapshot_refs", "skill_refs", "scheduler_skill_refs", "allowed_skills")
_SKILL_REFERENCE_REVISION = "skill_protection_revision"


def _skill_metadata_projection(row, execution_fields):
    paths = [f"'$.{field}'" for field in (*_SKILL_REFERENCE_FIELDS, *execution_fields)]
    metadata = f"{row}.metadata_json"
    values = ", ".join(f"json_type({metadata}, {path}), json_extract({metadata}, {path})" for path in paths)
    # Distinguish absent fields from explicit null, and JSON containers from strings.
    return (f"CASE WHEN json_valid({metadata}) THEN "
            f"CASE WHEN json_type({metadata})='object' THEN json_array({values}) ELSE {metadata} END "
            f"ELSE {metadata} END")


def _skill_reference_triggers():
    """Track the inputs of the protection scan inside the canonical SQL transaction."""
    def unsettled(row):
        return (f"({row}.status IN ('{OP_EXECUTING}','{OP_UNKNOWN}') "
                f"OR ({row}.status='{OP_CLAIMED}' AND {row}.handler_started_at>0))")

    old_unsettled, new_unsettled = unsettled("OLD"), unsettled("NEW")
    execution = ("executor", "runner_pid", "runner_start_time", "lifecycle")
    sources = (
        ("tasks", "task_id,thread_id,conversation_task_id", "", ""),
        ("task_runs", "task_run_id,task_id,created_at,closed_at", "",
         "OLD.closed_at=0 OR NEW.closed_at=0"),
        ("agent_runs", "agent_run_id,task_run_id,parent_agent_run_id,status,current_attempt_id,current_attempt_generation",
         "", ""),
        ("agent_attempts", "attempt_id,agent_run_id,attempt_generation,status,ended_at", "", ""),
        ("resource_locks", "canonical_scope", f"canonical_scope LIKE '{EXEC_LOCK_SCOPE_PREFIX}%'",
         f"OLD.canonical_scope LIKE '{EXEC_LOCK_SCOPE_PREFIX}%' OR NEW.canonical_scope LIKE '{EXEC_LOCK_SCOPE_PREFIX}%'"),
        ("tool_operations", "attempt_id,status,handler_started_at", "",
         f"{old_unsettled} IS NOT {new_unsettled} OR "
         f"({old_unsettled} AND OLD.attempt_id IS NOT NEW.attempt_id)"),
    )
    body = f"UPDATE metadata SET value=lower(hex(randomblob(16))) WHERE key='{_SKILL_REFERENCE_REVISION}';"
    for table, fields, membership, update_scope in sources:
        columns = fields.split(",")
        changed = [f"OLD.{column} IS NOT NEW.{column}" for column in columns]
        if table in {"task_runs", "agent_attempts"}:
            columns.append("metadata_json")
            extra = execution if table == "agent_attempts" else ()
            changed.append(f"({_skill_metadata_projection('OLD', extra)}) "
                           f"IS NOT ({_skill_metadata_projection('NEW', extra)})")
        insert_scope = membership.replace("canonical_scope", "NEW.canonical_scope")
        delete_scope = membership.replace("canonical_scope", "OLD.canonical_scope")
        if table == "tool_operations":
            insert_scope, delete_scope = new_unsettled, old_unsettled
        for action, event, condition in (
            ("insert", "INSERT", insert_scope),
            ("delete", "DELETE", delete_scope),
            ("update", "UPDATE OF " + ",".join(columns),
             f"({' OR '.join(changed)})" + (f" AND ({update_scope})" if update_scope else "")),
        ):
            name = f"skill_reference_{table}_{action}"
            when = f" WHEN {condition}" if condition else ""
            yield f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON {table}{when} BEGIN {body} END"


def _skill_reference_generation(conn):
    row = conn.execute(
        "SELECT value FROM metadata WHERE key=? AND EXISTS "
        "(SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='skill_reference_tasks_insert')",
        (_SKILL_REFERENCE_REVISION,),
    ).fetchone()
    return row[0] if row and row[0] else None


#: D.6/D.9：binding 生命周期状态。v1 不扩容（D.8），迁移时旧 ACTIVE → SUPERSEDED。
BINDING_ACTIVE = "ACTIVE"
BINDING_SUPERSEDED = "SUPERSEDED"

#: D.7：可写根集合 digest 不同但包含/交叉 → 拒绝（BINDING_ROOT_OVERLAP）。
BINDING_ROOT_OVERLAP = "BINDING_ROOT_OVERLAP"

#: D.5：同一物理写根已被其他 binding 声明 → 冲突。
ROOT_CLAIM_CONFLICT = "ROOT_CLAIM_CONFLICT"

#: B5 收紧钩子写入的“无法审批”终态（设计第 8.5/9 节）；B6 只按它单独计数。
#: B5 合入后若错误合同已有同源常量，统一引用那一处，勿保留两个字符串。
PLUGIN_GATE_APPROVAL_UNAVAILABLE = "PLUGIN_GATE_APPROVAL_UNAVAILABLE"

#: 设计第 9 节 plugin_gate.decided 的字段白名单；展示层只消费这些键，message 等其它 payload 键不外泄。
_PLUGIN_GATE_DECISION_FIELDS = (
    "plugin_id", "version", "activation_id", "gate_id", "tool", "call_id", "operation_id", "args_hash",
    "actor", "outcome", "verdict", "reason_code", "latency_ms", "host_status", "final_status",
)

# RuntimeConflictError 统一由 operations 模块定义（本模块 import 复用，
# 勿重复定义同名类——会遮蔽 operations 抛出的异常类导致调用方捕获不到）。


# LLM: 主代理自动挂载与后台调度必须共用这个纯结构化闸；新增状态时同步检查
# create_attempt 与 main_agent_recovery_block_for_task，禁止调用方解析异常文案。
# 函数用途: 根据 run/attempt 的权威状态返回是否必须先人工恢复。
#: 能让非终态子 run 算“已静止”的 attempt 状态：attempt 终态集去掉 unknown。unknown 是“结果不明”，必须等显式恢复
#: （recovered）或结算，不能因为锁没了就默认已结束，否则 task_run.closed 会盖过一个没有定论的子结果；recovered 表示
#: 恢复协议已经结算过，可以算。
_QUIESCENT_ATTEMPT_STATUSES = _ATTEMPT_TERMINAL_STATUSES - {ATTEMPT_STATUS_UNKNOWN}


# LLM: TaskRun 收口的树判定，只读 runtime 自己的表（agent_runs / agent_attempts / resource_locks），不读 canonical。
#   run 终态直接算结束；非根 run 若 current attempt 在 _QUIESCENT_ATTEMPT_STATUSES（终态集去掉 unknown）且执行锁已不在，
#   算“已静止”（BLOCKED/unfinished 只关 attempt、删锁、run 留 created 是设计）；根 run 必须终态，因为 TaskRun 状态取根。
#   没有 attempt 的 run 和 unknown attempt 都证明不了静止。返回 None 表示树仍活跃；否则返回静止 run 的 ID 列表，供
#   task_run.closed 留证。判定可逆：静止子 run 之后 create_attempt 会经 _reopen_task_run_for_attempt_conn 重开 TaskRun。
#   改判据要同步 test_task_run_settle_quiescent_children。
# 函数用途: 判断一棵代理树是否都已结束或静止，并列出靠“attempt 已结算且无锁”判定的子 run。
_ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS = 3600


def _orphan_created_has_no_execution(conn, row) -> bool:
    """未启动孤儿的结构化事实。调用者持有自己的 SQLite 快照或写事务。"""
    if row["current_attempt_id"] or row["attempt_status"] is not None or row["run_status"] != "created":
        return False
    run_id = row["agent_run_id"]
    return not any(conn.execute(sql, (value,)).fetchone() for sql, value in (
        ("SELECT 1 FROM agent_attempts WHERE agent_run_id=?", run_id),
        ("SELECT 1 FROM tool_operations WHERE agent_run_id=?", run_id),
        ("SELECT 1 FROM resource_locks WHERE canonical_scope=?", exec_lock_scope(run_id)),
        (f"SELECT 1 FROM agent_runs WHERE parent_agent_run_id=? AND {has_parent()} AND status IN ('created','running','unknown','')",
         run_id),
    ))


def _task_tree_has_unsettled_effects(conn, task_run_id):
    """历史未知效果须保留；只认可准确恢复事件覆盖之前的操作，晚到更新仍保护。"""
    return conn.execute(
        "SELECT 1 FROM agent_runs ar JOIN tool_operations op ON op.agent_run_id=ar.agent_run_id "
        "WHERE ar.task_run_id=? AND (op.status IN (?,?) OR (op.status=? AND op.handler_started_at>0)) "
        "AND NOT EXISTS (SELECT 1 FROM agent_attempts aa JOIN runtime_events e "
        "ON e.attempt_id=aa.attempt_id AND e.agent_run_id=aa.agent_run_id "
        "WHERE aa.attempt_id=op.attempt_id AND aa.agent_run_id=op.agent_run_id AND aa.status='recovered' "
        "AND e.event_type='attempt_recovered' AND json_extract(e.payload_json,'$.status')='recovered' "
        "AND json_extract(e.payload_json,'$.operator') != '' "
        "AND json_extract(e.payload_json,'$.effect_disposition') IN ('confirmed_noop','recorded','abandoned') "
        "AND e.created_at >= max(op.created_at,op.updated_at,op.handler_started_at)) LIMIT 1",
        (task_run_id, OP_EXECUTING, OP_UNKNOWN, OP_CLAIMED)).fetchone() is not None


def _quiescent_nonterminal_agent_runs(conn: sqlite3.Connection, agents: list[sqlite3.Row]) -> list[str] | None:
    quiescent: list[str] = []
    for row in agents:
        if str(row["status"] or "") in AGENT_RUN_TERMINAL_STATUSES:
            continue
        if not str(row["parent_agent_run_id"] or ""):
            return None
        if str(row["attempt_status"] or "") not in _QUIESCENT_ATTEMPT_STATUSES:
            return None
        agent_run_id = str(row["agent_run_id"] or "")
        lock = conn.execute(
            "SELECT 1 FROM resource_locks WHERE canonical_scope = ?", (exec_lock_scope(agent_run_id),),
        ).fetchone()
        if lock is not None:
            return None
        quiescent.append(agent_run_id)
    return quiescent


def _preview_task_run_agent_tree(conn, task_run_id, agents=None):
    """复用调用方已取到的同代树；查询和判定不修改库。"""
    if agents is None:
        agents = conn.execute(
            "SELECT ar.agent_run_id, ar.parent_agent_run_id, ar.status, aa.status AS attempt_status "
            "FROM agent_runs ar LEFT JOIN agent_attempts aa ON aa.attempt_id=ar.current_attempt_id "
            "WHERE ar.task_run_id=?", (task_run_id,)).fetchall()
    if not agents:
        return {"eligible": False, "reason": "no_agent_runs_reference_proof_required"}
    if _task_tree_has_unsettled_effects(conn, task_run_id):
        return {"eligible": False, "reason": "execution_effect_unknown"}
    if any(str(row["attempt_status"] or "") == "unknown" for row in agents):
        return {"eligible": False, "reason": "attempt_unknown"}
    if _quiescent_nonterminal_agent_runs(conn, agents) is None:
        return {"eligible": False, "reason": "agent_tree_active"}
    if len([row for row in agents if not row["parent_agent_run_id"]]) != 1:
        return {"eligible": False, "reason": "invalid_agent_tree"}
    return {"eligible": True, "reason": "agent_tree_terminal"}


# LLM: RuntimeDB 恢复门只识别原结构状态集合；未知 run 或 unknown attempt 必须阻断续接，不能根据模型文字推断可恢复。
# 函数用途: 给主/子代理续跑检查返回明确阻塞原因，合法状态返回空字符串。
def _main_agent_recovery_reason(run_status: str, attempt_status: str) -> str:
    normalized_run = str(run_status or "")
    if normalized_run not in RUN_STATUS_LEGACY_CREATED and \
            normalized_run not in AGENT_RUN_TERMINAL_STATUSES:
        return "unknown_run_status"
    if str(attempt_status or "") == ATTEMPT_STATUS_UNKNOWN:
        return "attempt_unknown_terminal"
    return ""


# LLM: RuntimeDB 恢复只以 metadata 中可解析的正 PID 作为进入死亡证明的前提；存在 PID 本身不证明死亡或允许接管。
# 函数用途: 判断 attempt metadata 里是否记了正整数 runner_pid（有身份才能走进程死亡证明）。
def _runner_pid_recorded(metadata_json: object) -> bool:
    meta = _json_object(metadata_json)
    try:
        return int(meta.get("runner_pid") or 0) > 0
    except (TypeError, ValueError):
        return False


# LLM: RuntimeDB metadata 容错解析只产生字典，不写回损坏记录；恢复调用方仍须独立检查身份和状态，不能将空字典作为授权。
# 函数用途: 把 metadata_json 解析成字典；坏 JSON 或非对象按空字典。
def _json_object(value: object) -> dict[str, Any]:
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _mark_unsettled_attempt_operations_unknown(
    conn: sqlite3.Connection, attempt_id: str, *, reason: str, now: float,
) -> list[sqlite3.Row]:
    operations = conn.execute(
        "SELECT operation_id, outcome_json FROM tool_operations "
        "WHERE attempt_id = ? AND status IN ('CLAIMED', 'EXECUTING')",
        (attempt_id,),
    ).fetchall()
    for operation in operations:
        conn.execute(
            "UPDATE tool_operations SET status = 'UNKNOWN', outcome_json = ?, "
            "updated_at = ? WHERE operation_id = ? "
            "AND status IN ('CLAIMED', 'EXECUTING')",
            (_unknown_operation_outcome(operation["outcome_json"], reason),
             now, operation["operation_id"]),
        )
    return operations


def _mark_unconfirmed_attempt_mutations_dirty(
    conn: sqlite3.Connection, attempt_id: str, *, reason: str, now: float,
) -> None:
    # STABLE 已有确认事实，不能因换代重新判为未知。
    # 其余未确认 mutation 保守标 DIRTY，已有 DIRTY 的原因和时间保持。
    conn.execute(
        "UPDATE resource_mutations SET state = 'DIRTY', dirty_reason = ?, "
        "updated_at = ? WHERE attempt_id = ? AND state NOT IN ('STABLE', 'DIRTY')",
        (reason, now, attempt_id),
    )


# LLM: 崩溃调和（RUN-01）依赖 attempt 记录的 runner 身份；start_time 统一取 common.heartbeat
#   （Linux /proc ticks、macOS sysctl 秒.微秒，字符串指纹），判死比较走 start_time_matches。
# 函数用途: 构造进程身份，并可携带同请求已观测的阶段账；阶段数据不影响死亡证明。
def _runner_identity_metadata(*, attempt_id: str = "") -> dict[str, object]:
    return {
        "runner_pid": os.getpid(),
        "runner_start_time": _proc_start_time(os.getpid()),
        **(_attempt_stage_metadata(attempt_id) if attempt_id else {}),
    }


# LLM: CLI 启动与精确 owner 回合恢复共用同一死亡证明与 current-attempt CAS；身份缺失或不可核验
#   一律不接管。指纹比较走 start_time_matches：旧数字记录与新字符串指纹双口径，不误杀活进程。
# 函数用途: 证实原进程已死后，将仍是 current 的运行轮记为 unknown；不按时长猜死，也不动新执行者。
def _mark_dead_runner_attempt_unknown(conn, row, current: float) -> bool:
    try:
        meta = json.loads(str(row["metadata_json"] or "{}"))
        pid = int(meta.get("runner_pid") or 0)
        if pid <= 0:
            return False
        state = _proc_state(pid)
        if state != "dead":
            if state != "alive" or meta.get("runner_start_time") is None:
                return False
            if start_time_matches(meta.get("runner_start_time"), _proc_start_time(pid)):
                return False
    except (AttributeError, TypeError, ValueError):
        return False
    attempt_id = str(row["current_attempt_id"] or "")
    agent_run_id = str(row["agent_run_id"] or "")
    # 保留原 runner 的身份和首次退出观测，供重启后回读同一轮证明。
    meta["runner_exit_observed_at"] = current
    changed = conn.execute(
        "UPDATE agent_attempts SET status='unknown', ended_at=?, metadata_json=? WHERE attempt_id=? "
        "AND agent_run_id=? AND metadata_json=? AND status IN ('running','created') AND EXISTS "
        "(SELECT 1 FROM agent_runs WHERE agent_run_id=? AND current_attempt_id=? "
        "AND current_attempt_generation=agent_attempts.attempt_generation AND status IN ('','created'))",
        (current, json.dumps(meta, ensure_ascii=False), attempt_id, agent_run_id, row["metadata_json"],
         agent_run_id, attempt_id),
    ).rowcount
    if changed != 1:
        return False
    conn.execute(
        "UPDATE agent_runs SET status='unknown', updated_at=? "
        "WHERE agent_run_id=? AND current_attempt_id=? AND status IN ('','created')",
        (current, agent_run_id, attempt_id),
    )
    return True


class _RunnerCloseoutReceipt(TypedDict):
    run_id: str
    attempt_id: str
    status: str
    created_at: float
    file_revision: tuple[int, ...]
    bound: bool


def _closeout_evidence_row(conn, agent_run_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT ar.run_id, ar.task_run_id, ar.status AS run_status, ar.current_attempt_id, "
        "ar.current_attempt_generation, aa.attempt_generation, aa.status AS attempt_status, "
        "aa.started_at, aa.ended_at, aa.metadata_json "
        "FROM agent_runs ar LEFT JOIN agent_attempts aa "
        "ON aa.attempt_id=ar.current_attempt_id AND aa.agent_run_id=ar.agent_run_id "
        "WHERE ar.agent_run_id=?",
        (agent_run_id,),
    ).fetchone()


def _recorded_runner_exit(metadata_json: object) -> bool:
    meta = _json_object(metadata_json)
    observed_at = meta.get("runner_exit_observed_at")
    if type(observed_at) in {int, float} and observed_at > 0:
        return True
    try:
        return bool(executor_exit_reason(meta))
    except (TypeError, ValueError, OverflowError):
        return False


def _operation_effect(row: sqlite3.Row) -> str:
    """从原操作行读取显式效果，未启动占位也须遵从已有回执。"""
    try:
        payload = load_strict_json(row["outcome_json"])
    except (TypeError, ValueError, RecursionError):
        return SETTLEMENT_UNKNOWN
    if not isinstance(payload, dict) or payload.get("schema", "managed_operation.v1") != "managed_operation.v1":
        return SETTLEMENT_UNKNOWN
    receipt = payload.get("result", {})
    if not isinstance(receipt, dict):
        return SETTLEMENT_UNKNOWN
    outcome = receipt.get("effect_outcome")
    if outcome is not None and not isinstance(outcome, str):
        return SETTLEMENT_UNKNOWN
    handler = receipt.get("handler_executed")
    if handler is not None and type(handler) is not bool:
        return SETTLEMENT_UNKNOWN
    status = str(row["status"] or "").upper()
    if status in {OP_CLAIMED, OP_CANCELLED}:
        if row["handler_started_at"] != 0:
            return SETTLEMENT_UNKNOWN
        outcome = outcome or SETTLEMENT_NOT_STARTED
    elif status not in {OP_SUCCEEDED, OP_FAILED}:
        return SETTLEMENT_UNKNOWN
    reason = payload.get("unknown_reason")
    effect = classify_effect_settlement(
        handler, outcome, status, unknown_reason=reason if isinstance(reason, str) else "", legacy_failed_row=True,
    )
    if status in {OP_CLAIMED, OP_CANCELLED} and effect != SETTLEMENT_NOT_STARTED:
        return SETTLEMENT_UNKNOWN
    return effect


def _attempt_effect_blocker(conn, agent_run_id, attempt_id, generation) -> tuple[str, str] | None:
    """核对同代次操作和变更记录，保留一个未决证据引用供下次索引读取。"""
    mutation = conn.execute(
        "SELECT mutation_id FROM resource_mutations WHERE attempt_id=? AND state != 'STABLE' LIMIT 1",
        (attempt_id,),
    ).fetchone()
    if mutation is not None:
        return "resource_mutation", str(mutation["mutation_id"])
    operations = conn.execute(
        "SELECT operation_id, agent_run_id, attempt_generation, status, handler_started_at, "
        "settled_at, outcome_json FROM tool_operations WHERE attempt_id=?",
        (attempt_id,),
    )
    with closing(operations):
        for op in operations:
            if (op["agent_run_id"] != agent_run_id or op["attempt_generation"] != generation
                    or (op["status"] != OP_CLAIMED and op["settled_at"] <= 0)
                    or _operation_effect(op) in {SETTLEMENT_UNKNOWN, SETTLEMENT_PARTIAL}):
                return "tool_operation", str(op["operation_id"])
    return None


BACKGROUND_INVOCATION_SOURCES: frozenset[str] = frozenset({"background_main_agent", "background_user_action_notice", "scheduler_tool"})


def attempt_row_invocation_source(row: object) -> str:
    """从 agent_attempts 行（sqlite3.Row 或映射）提取 invocation_source（metadata_json 权威）。"""
    if row is None:
        return ""
    try:
        direct = row["invocation_source"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        direct = None
    if isinstance(direct, str) and direct:
        return direct
    try:
        raw_meta = row["metadata_json"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return ""
    meta = raw_meta if isinstance(raw_meta, dict) else _json_object(raw_meta)
    source = meta.get("invocation_source")
    return source if isinstance(source, str) else ""


def _failed_attempt_background_resumable(conn, attempt_id: str, *, require_origin: bool = True) -> bool:
    row = conn.execute(
        "SELECT metadata_json FROM agent_attempts a WHERE a.attempt_id=? "
        "AND NOT EXISTS (SELECT 1 FROM thread_stop_fences f WHERE f.attempt_id=a.attempt_id)",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return False
    if not require_origin:
        return True
    source = _json_object(row["metadata_json"]).get("invocation_source")
    return isinstance(source, str) and source in BACKGROUND_INVOCATION_SOURCES


def _require_background_compact_predecessor(conn, run, agent_run_id, predecessor):
    """租约对准的旧代必须仍是当前代，且其最终结算确为溢出；停机与未决副作用均阻止续代。"""
    if run["status"] != "failed" or run["current_attempt_id"] != predecessor:
        raise RuntimeRecoveryRequiredError("后台压缩的原执行轮已切换，需重新核对恢复身份")
    require_unfenced_attempt(conn, predecessor)
    final = conn.execute(
        "SELECT a.ended_at, e.created_at, e.payload_json FROM agent_attempts a JOIN runtime_events e "
        "ON e.agent_run_id=a.agent_run_id AND e.attempt_id=a.attempt_id "
        "WHERE a.agent_run_id=? AND a.attempt_id=? AND a.attempt_generation=? AND a.status='failed' "
        "AND e.event_type='agent_run.completed' AND e.task_run_id=? ORDER BY e.seq DESC LIMIT 1",
        (agent_run_id, predecessor, run["current_attempt_generation"], run["task_run_id"]),
    ).fetchone()
    try:
        payload = load_strict_json(final["payload_json"]) if final else None
    except (TypeError, ValueError, RecursionError):
        payload = None
    if (not isinstance(payload, dict) or payload.get("runtime_status") != "context_overflow"
            or payload.get("status") != "failed" or not final["ended_at"] or final["ended_at"] != final["created_at"]):
        raise RuntimeRecoveryRequiredError("后台原执行轮缺少已结算的上下文溢出回执，需由原任务核实")
    if blocker := _attempt_effect_blocker(conn, agent_run_id, predecessor, run["current_attempt_generation"]):
        raise RuntimeRecoveryRequiredError(f"后台压缩前的 {blocker[0]} 尚未核实，需先核对原执行结果")


def _executions_of_the_step(conn, agent_run_id: str) -> list[str]:
    """一步里上下文满了会换一次执行，被强杀后接着做的也换；从当前这次往前，到上一步正常做完为止。"""
    step = []
    for row in conn.execute(
            "SELECT a.attempt_id, a.status, "
            "(SELECT CASE WHEN json_valid(e.payload_json) THEN json_extract(e.payload_json,'$.runtime_status') END FROM runtime_events e "
            "WHERE e.agent_run_id=a.agent_run_id AND e.attempt_id=a.attempt_id "
            "AND e.event_type IN ('agent_attempt.completed','agent_run.completed') ORDER BY e.seq DESC LIMIT 1) AS ended_by "
            "FROM agent_attempts a WHERE a.agent_run_id=? ORDER BY a.attempt_generation DESC", (agent_run_id,)):
        if step and row["status"] != ATTEMPT_STATUS_RECOVERED and row["ended_by"] != "context_overflow":
            break
        step.insert(0, row["attempt_id"])
    return step


def _closeout_evidence_revision(
    conn, row: sqlite3.Row, *, kind: str, ref: str, file_revision: tuple[int, ...],
    exit_proven: bool = False,
) -> int:
    # 每次巡检只看当前指针及一个未决事实。退避时钟和其它 run 的写入不参与修订。
    attempt_id = row["current_attempt_id"]
    snapshot: list[Any] = [
        row["run_status"], attempt_id, row["current_attempt_generation"],
        row["attempt_status"], row["attempt_generation"],
    ]
    if kind == "executor_exit":
        snapshot.extend((row["metadata_json"], row["ended_at"], exit_proven))
    elif kind == "runner_result":
        snapshot.append(file_revision)
    elif kind == "tool_operation":
        source = conn.execute(
            "SELECT agent_run_id, attempt_generation, status, tool_operation_generation, "
            "handler_started_at, settled_at, updated_at "
            "FROM tool_operations WHERE operation_id=? AND attempt_id=?",
            (ref, attempt_id),
        ).fetchone()
        snapshot.append(tuple(source) if source is not None else None)
    elif kind == "resource_mutation":
        source = conn.execute(
            "SELECT state, version, updated_at FROM resource_mutations WHERE mutation_id=? AND attempt_id=?",
            (ref, attempt_id),
        ).fetchone()
        snapshot.append(tuple(source) if source is not None else None)
    encoded = json.dumps(snapshot, ensure_ascii=True).encode("ascii")
    # 六字节摘要可经 JSON 数字无损传递。
    return int.from_bytes(hashlib.sha256(encoded).digest()[:6], "big")


# LLM: 原收口事务只取消精确作用域内 CLAIMED 且 handler 未启动的行；保留领取身份、输入和资源元数据，联测三个调用方及严格回读。
# 函数用途: 结束未执行的工具占位；损坏结果原文保留，不妨碍撤回已证实未启动操作的执行权。
def _cancel_unstarted_tool_operations(
    conn: sqlite3.Connection,
    *,
    agent_run_id: str,
    now: float,
    attempt_id: str = "",
) -> None:
    """Cancel CLAIMED operations whose handler provably never started."""
    scope_sql = "attempt_id = ?" if attempt_id else "agent_run_id = ?"
    scope_value = attempt_id or agent_run_id
    rows = conn.execute(
        "SELECT operation_id, operation_type, outcome_json FROM tool_operations "
        f"WHERE {scope_sql} AND status = ? AND handler_started_at = 0",
        (scope_value, OP_CLAIMED),
    ).fetchall()
    for row in rows:
        result_json = _unstarted_cancellation_payload(row["outcome_json"], row["operation_type"])
        conn.execute(
            "UPDATE tool_operations SET status = ?, settled_at = ?, outcome_json = ?, updated_at = ? "
            "WHERE operation_id = ? AND status = ? AND handler_started_at = 0",
            (OP_CANCELLED, now, result_json, now, str(row["operation_id"]), OP_CLAIMED),
        )


# LLM: 这里只拥有取消结果字段；仅处理原 TEXT JSON，SQLite 非文本值、过深或坏内容保留，严格读取端拒绝；原领取身份不改。
# 函数用途: 给合法领取记录追加未启动取消回执，不修改磁盘；不可读内容交回原字节供后续诊断。
def _unstarted_cancellation_payload(raw: str | bytes, tool: str) -> str | bytes:
    if not isinstance(raw, str):
        return raw
    try:
        payload = load_strict_json(raw)
    except (TypeError, ValueError, RecursionError):
        return raw
    if not isinstance(payload, dict) or payload.get("schema", "managed_operation.v1") != "managed_operation.v1":
        return raw
    payload.update(
        schema="managed_operation.v1",
        result={
            "schema_version": "tool_execution_result.v1", "tool": str(tool or ""), "ok": False,
            "output": "未启动(not_started): 执行轮已结束, 操作从未执行, 无副作用(G.5 CANCELLED)",
            "error_code": "TOOL_OPERATION_CANCELLED_NOT_STARTED", "effect_outcome": "not_started",
            "handler_executed": False,
        },
        error_code="TOOL_OPERATION_CANCELLED_NOT_STARTED",
        unknown_reason="",
    )
    return json.dumps(payload, ensure_ascii=False)


# LLM: RuntimeDB 手工与活动回合恢复共用 unknown→recovered CAS；调用方先核副作用，此处仅在原事务更新准确 current、修复 run、释放锁并追加事件。
# 函数用途: 在副作用已经由上层结构化核对后，原子恢复当前 unknown 执行轮并释放执行锁。
def _recover_unknown_attempt_conn(
    repository: Any,
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    operator: str,
    effect_disposition: str,
    reason: str,
    event_facts: dict[str, object] | None = None,
) -> dict[str, Any]:
    now = time.time()
    row = conn.execute(
        "SELECT aa.agent_run_id, ar.current_attempt_id, ar.status AS run_status "
        "FROM agent_attempts aa "
        "JOIN agent_runs ar ON ar.agent_run_id = aa.agent_run_id "
        "WHERE aa.attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return {"recovered": False, "reason": "no_such_attempt"}
    if str(row["current_attempt_id"] or "") != str(attempt_id):
        return {"recovered": False, "reason": "not_current_attempt"}
    cur = conn.execute(
        "UPDATE agent_attempts SET status = ?, ended_at = ? "
        "WHERE attempt_id = ? AND status = ? "
        "AND EXISTS (SELECT 1 FROM agent_runs ar "
        "WHERE ar.agent_run_id = agent_attempts.agent_run_id "
        "AND ar.current_attempt_id = agent_attempts.attempt_id)",
        (ATTEMPT_STATUS_RECOVERED, now, attempt_id, ATTEMPT_STATUS_UNKNOWN),
    )
    if cur.rowcount != 1:
        return {"recovered": False, "reason": "not_unknown"}
    agent_run_id = str(row["agent_run_id"] or "")
    run_status_before = str(row["run_status"] or "")
    run_status_after = run_status_before
    if run_status_before == ATTEMPT_STATUS_UNKNOWN:
        conn.execute(
            "UPDATE agent_runs SET status = 'created', updated_at = ? "
            "WHERE agent_run_id = ? AND status = 'unknown'",
            (now, agent_run_id),
        )
        run_status_after = "created"
    conn.execute(
        "DELETE FROM resource_locks WHERE canonical_scope = ? AND attempt_id = ?",
        (exec_lock_scope(agent_run_id), attempt_id),
    )
    payload: dict[str, object] = {
        "status": ATTEMPT_STATUS_RECOVERED,
        "operator": str(operator or ""),
        "effect_disposition": effect_disposition,
        "reason": str(reason or ""),
        "run_status_before": run_status_before,
        "run_status_after": run_status_after,
    }
    payload.update(dict(event_facts or {}))
    repository._append_event_conn(
        conn,
        event_type="attempt_recovered",
        attempt_id=attempt_id,
        agent_run_id=agent_run_id,
        payload=payload,
    )
    return {
        "recovered": True,
        "attempt_id": attempt_id,
        "agent_run_id": agent_run_id,
        "run_status": run_status_after,
    }


# LLM: RuntimeDB 活动回合归档在与权威行匹配前仍是不可信投影；仅规范化操作状态/类型并丢弃空 ID，不扩大恢复证据字段。
# 函数用途: 规范化同一回合工具归档里的操作 ID、终态和工具名，供事务核对使用。
def _normalize_recorded_operation_facts(
    facts_by_id: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    return {
        str(operation_id or "").strip(): {
            "status": str((facts or {}).get("status") or "").strip().upper(),
            "operation_type": str((facts or {}).get("operation_type") or "").strip(),
        }
        for operation_id, facts in dict(facts_by_id or {}).items()
        if str(operation_id or "").strip()
    }


# LLM: RuntimeDB 自动恢复必须精确匹配 task+run 及其 current attempt 的 PID/start，不回退到最新任务、线程、提示正文或兄弟代次。
# 函数用途: 读取精确 task/run 的根执行轮和同一 current attempt 的进程凭据，供原子恢复核对。
def _exact_active_turn_run(
    conn: sqlite3.Connection,
    task_id: str,
    run_id: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT ar.agent_run_id, ar.status AS run_status, "
        "ar.current_attempt_id, aa.status AS attempt_status, aa.metadata_json "
        "FROM agent_runs ar "
        "JOIN task_runs tr ON tr.task_run_id = ar.task_run_id "
        "JOIN tasks t ON t.task_id = tr.task_id "
        "LEFT JOIN agent_attempts aa ON aa.attempt_id = ar.current_attempt_id "
        "WHERE t.task_id = ? AND ar.run_id = ? AND ar.role = 'main' "
        "AND ar.parent_agent_run_id = '' "
        "ORDER BY ar.created_at DESC LIMIT 1",
        (task_id, run_id),
    ).fetchone()


# LLM: RuntimeDB 工具已结算仍不足以续跑，所有已启动成功/失败操作须有准确耐久归档；仅从未启动的 CLAIMED 可缺档，完整预检后才取消。
# 函数用途: 核对旧执行轮所有工具终态和耐久归档，返回可恢复性与安全取消数量。
def _active_turn_operation_recovery_report(
    conn: sqlite3.Connection,
    attempt_id: str,
    recorded: dict[str, dict[str, str]],
) -> dict[str, object]:
    operations = conn.execute(
        "SELECT operation_id, operation_type, status, handler_started_at, settled_at "
        "FROM tool_operations WHERE attempt_id = ? ORDER BY tool_operation_generation",
        (attempt_id,),
    ).fetchall()
    blockers: list[str] = []
    required: dict[str, tuple[str, str]] = {}
    unstarted_count = 0
    for operation in operations:
        operation_id = str(operation["operation_id"] or "")
        operation_type = str(operation["operation_type"] or "")
        status = str(operation["status"] or "").upper()
        handler_started_at = float(operation["handler_started_at"] or 0)
        settled_at = float(operation["settled_at"] or 0)
        if status == OP_CLAIMED and handler_started_at == 0:
            unstarted_count += 1
        elif status in {OP_SUCCEEDED, OP_FAILED} and settled_at > 0:
            required[operation_id] = (status, operation_type)
        elif not (status == OP_CANCELLED and handler_started_at == 0 and settled_at > 0):
            blockers.append(operation_id)
    if blockers:
        return {
            "ok": False,
            "reason": "operation_outcome_uncertain",
            "blocking_operation_ids": blockers,
        }
    missing: list[str] = []
    mismatched: list[str] = []
    for operation_id, (status, operation_type) in required.items():
        fact = recorded.get(operation_id)
        if fact is None:
            missing.append(operation_id)
        elif fact["status"] != status or fact["operation_type"] != operation_type:
            mismatched.append(operation_id)
    if missing or mismatched:
        return {
            "ok": False,
            "reason": "operation_record_incomplete",
            "missing_operation_ids": missing,
            "mismatched_operation_ids": mismatched,
        }
    return {
        "ok": True,
        "recorded_operation_count": len(required),
        "cancelled_unstarted_operation_count": unstarted_count,
    }


# LLM: RuntimeDB 资源 mutation 独立于工具终态；即使归档全匹配，DIRTY/MUTATING 仍须保留 unknown 硬停，不能自动重放。
# 函数用途: 列出指定旧执行轮仍不稳定的资源修改，空列表才允许自动恢复。
def _uncertain_attempt_mutation_ids(
    conn: sqlite3.Connection,
    attempt_id: str,
) -> list[str]:
    rows = conn.execute(
        "SELECT mutation_id FROM resource_mutations "
        "WHERE attempt_id = ? AND state != 'STABLE' ORDER BY mutation_id",
        (attempt_id,),
    ).fetchall()
    return [str(item["mutation_id"] or "") for item in rows]


# LLM: RuntimeDB unknown 恢复和曾 unknown 后被取消的回合共用原事务只读证明；资源全部稳定才返回工具报告，不改运行账。
# 函数用途: 先核工具归档，再核资源稳定性，共用副作用安全闸而不重放或改写运行账。
# LLM: 执行绑定不符时只报告真正不同的字段：expected 来自请求上的 runtime_authority，actual 来自 RuntimeDB current 指针，
#   诊断要能直接看出是 attempt 还是 agent_run 换了、换成了谁（60-TUI w39 的回执只有 execution_binding_changed）。
# 函数用途: 列出请求绑定与 RuntimeDB 当前执行之间不一致的身份字段及其期望值/实际值。
def _execution_binding_mismatch(
    row: sqlite3.Row, expected_attempt_id: str, expected_agent_run_id: str,
) -> dict[str, dict[str, str]]:
    actual = {"attempt_id": str(row["current_attempt_id"] or ""), "agent_run_id": str(row["agent_run_id"] or "")}
    expected = {"attempt_id": str(expected_attempt_id or ""), "agent_run_id": str(expected_agent_run_id or "")}
    return {key: {"expected": expected[key], "actual": actual[key]}
            for key in actual if expected[key] and expected[key] != actual[key]}


# LLM: 核心先 create_attempt、再把精确身份发布到请求（bind_runtime_authority）；发布被请求栅栏拒绝或进程中断即终止，
#   尚未进入模型或工具。所以同一 agent_run 上比请求绑定更新、且（含中间各代）没有任何工具操作的 current attempt，
#   只能是丢了执行权的旧持有者在发布前留下的未绑定 attempt：它没有副作用，不能让整个请求判成持久化失败。
#   换了 agent_run、请求绑定的 attempt 不属于这个 run、或更新的任一代已有工具操作，都仍按绑定已变化拒绝（fail-closed）。
# 函数用途: 判断 current attempt 是否是比请求绑定更新、从未发布绑定的无副作用 attempt，是则返回诊断事实，否则返回 None。
def _stale_unbound_attempt(conn: sqlite3.Connection, row: sqlite3.Row, expected_attempt_id: str) -> dict[str, object] | None:
    agent_run_id = str(row["agent_run_id"] or "")
    actual_id = str(row["current_attempt_id"] or "")
    bound = conn.execute(
        "SELECT attempt_generation, status FROM agent_attempts WHERE attempt_id = ? AND agent_run_id = ?",
        (expected_attempt_id, agent_run_id),
    ).fetchone()
    actual = conn.execute(
        "SELECT attempt_generation FROM agent_attempts WHERE attempt_id = ? AND agent_run_id = ?",
        (actual_id, agent_run_id),
    ).fetchone()
    if bound is None or actual is None:
        return None
    bound_generation, actual_generation = int(bound["attempt_generation"] or 0), int(actual["attempt_generation"] or 0)
    if actual_generation <= bound_generation:
        return None
    newer_operation = conn.execute(
        "SELECT 1 FROM tool_operations op JOIN agent_attempts aa ON aa.attempt_id = op.attempt_id "
        "WHERE aa.agent_run_id = ? AND aa.attempt_generation > ? LIMIT 1",
        (agent_run_id, bound_generation),
    ).fetchone()
    if newer_operation is not None:
        return None
    return {
        "attempt_id": actual_id, "attempt_status": str(row["attempt_status"] or ""),
        "attempt_generation": actual_generation, "bound_attempt_id": str(expected_attempt_id),
        "bound_attempt_generation": bound_generation, "bound_attempt_status": str(bound["status"] or ""),
    }


def _active_turn_effect_recovery_report(
    conn: sqlite3.Connection, attempt_id: str, recorded: dict[str, dict[str, str]],
) -> dict[str, object]:
    report = _active_turn_operation_recovery_report(conn, attempt_id, recorded)
    if report.get("ok") is not True:
        return report
    mutation_ids = _uncertain_attempt_mutation_ids(conn, attempt_id)
    if mutation_ids:
        return {"reason": "resource_state_uncertain", "blocking_mutation_ids": mutation_ids}
    return report


TEXT_DECODE_ERROR = "RUNTIME_TEXT_DECODE"


# LLM: RuntimeRepository 是 owner runtime.db 的唯一写入口；新增状态前必须区分
# 长期 Task 身份与可停止、失败、恢复的 TaskRun/AgentRun/Attempt 执行状态。
# wake合并探针只读取原WHERE条件，提交与取消仍走现有事务。
# 类用途: 为 Gateway、主代理和恢复器提供同一份 SQLite 运行事实源；只读wake探针不能替代领取和回收事务。
# LLM: 原runtime库复用精确输入生命周期mixin；默认事务和旧收口规则不变，新增例外仍在最终SQL拒UNKNOWN与换代。
# 类用途: 提供同一owner运行账读写，包含原字条和准确输入退休执行账事务。
class RuntimeRepository(
    RuntimeInputLifecycleMixin,
    RuntimeSchemaMixin,
    RuntimeOperationsMixin,
    RuntimeDeliveryMixin,
):
    """单 owner 权威库入口。每个 owner 一个实例（A.1）。"""

    # LLM: ro 与 existing_only 均不初始化或迁移；仅显式结清可为现存库写连接设置短忙等。
    # 函数用途: 打开唯一 owner 运行库，管理状态查询不会因读取而建立新账本。
    def __init__(
        self, db_path: str | Path, *, instance_id: str = "", read_only: bool = False, existing_only: bool = False,
        existing_write_busy_timeout_ms: int = 0,
    ):
        self.db_path = Path(db_path)
        self.read_only = read_only
        self.existing_only = existing_only
        self._existing_write_busy_timeout_ms = existing_write_busy_timeout_ms
        # R1-03：执行权锁 holder 身份（host-pid 实例级，跨进程天然互斥，
        # 同进程多次换代视为同一 worker 续跑——compact/账本续跑轮）。
        # instance_id 可选注入：测试模拟另一进程（同进程多实例 pid 相同，
        # 默认 identity 无法区分）。
        self.instance_id = instance_id or f"{socket.gethostname()}-{os.getpid()}"
        if not read_only and not existing_only:
            try:
                self._init_runtime_schema()
            except sqlite3.Error as error:
                # 只重进无外部副作用的构造阶段；请求正文/工具永远不自动重放。
                recovery_status = getattr(error, "runtime_db_recovery", {}).get("status")
                if (classify_sqlite_operational_error(error) != "integrity_review"
                        or recovery_status not in {"recovered", "healthy", "already_recovered"}):
                    raise
                self._init_runtime_schema()

    def _observe_runtime_db_error(self, error: BaseException, identity) -> None:
        # CPython sqlite3 默认解码失败没有结果码或 cause。只认驱动这一种诊断，先去掉其附带的原文。
        if (type(error) is sqlite3.OperationalError and sqlite_error_codes(error)[0] is None
                and len(error.args) == 1 and isinstance(error.args[0], str)
                and error.args[0].startswith("Could not decode to UTF-8 column '")):
            error.args = ("运行库文本无法按 UTF-8 解码，需复核原库",)
            error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_CORRUPT, TEXT_DECODE_ERROR
        super()._observe_runtime_db_error(error, identity)

    # 函数用途: 在可写库安装时补齐同线程任务索引。只读旧库仍按原字段核对交接。
    def _install_runtime_schema(self, conn) -> bool:
        installed = super()._install_runtime_schema(conn)
        if any(row[1] == "idx_tasks_thread_task" for row in conn.execute("PRAGMA index_list(tasks)")):
            return installed
        owns_transaction = not conn.in_transaction
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_thread_task ON tasks(thread_id, task_id)")
        if owns_transaction:
            conn.commit()
        return True

    # ------------------------------------------------------------------ 事务
    @contextmanager
    def _transaction_connection(self, identity):
        # 显式事务和普通读写先后借同一条连接：归还时回滚、关游标、还原行工厂，会话状态带不过来。
        if os.name == "posix" and not self.read_only and not self.existing_only:
            with self._runtime_connection_scope(identity) as conn:
                yield conn
            return
        conn = self._runtime_connect()
        original = None
        try:
            yield RuntimeWriteFence(conn, self.db_path, self._checkpoint_runtime) if not self.read_only else conn
        except BaseException as error:
            original = error
            raise
        finally:
            _close_runtime_after_error(conn, original)

    # 函数用途: 为多实体操作提供不可被并发升级穿透的写事务。
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """多实体权威写入的原子事务（A.9：ConversationTaskLink 需同事务）。本线程已在这个库里开着写事务时并进去。"""
        from ..user_space import kept_files

        outer = self._open_thread_transaction()
        if outer is not None:
            with joined_runtime_transaction(outer, self.db_path) as conn:
                yield conn
                conn.commit()
            return
        self._heal_runtime_db_before_open()
        identity = file_identity_this_wakeup(self.db_path)
        try:
            with kept_files.registered_transaction(self.db_path) as register, self._transaction_connection(identity) as conn:
                if not self.read_only:
                    register(conn)
                try:
                    yield conn
                    kept_files.refuse_undone(self.db_path)
                    conn.commit()
                except BaseException as error:
                    try:
                        conn.rollback()
                    except Exception as cleanup:
                        error.sqlite_cleanup_error = cleanup
                        raise error from cleanup
                    raise
        except BaseException as error:
            self._observe_runtime_db_error(error, identity)
            raise

    def prepare_skill_reference_generation(self) -> None:
        """Install reference tracking for an existing owner only when discovery first needs it."""
        with self._runtime_connection() as conn:
            if _skill_reference_generation(conn) is not None:
                return
        if self.read_only or self.existing_only:
            return
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if _skill_reference_generation(conn) is None:
                for statement in _skill_reference_triggers():
                    conn.execute(statement)
                conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)",
                             (_SKILL_REFERENCE_REVISION, uuid.uuid4().hex))

    def skill_reference_generation(self) -> list | None:
        identity = runtime_db_identity(self.db_path)
        with self._runtime_connection() as conn:
            revision = _skill_reference_generation(conn)
        if identity is None or revision is None or runtime_db_identity(self.db_path) != identity:
            return None
        return [*identity, revision]

    def curator_compact_cursor(self, thread_id: str) -> dict | None:
        with self._read_leaf() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?",
                               (f"curator.compact.thread:{thread_id}",)).fetchone()
        return json.loads(row["value"]) if row else None

    def curator_compact_wake_generation(self) -> int:
        with self._read_leaf() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key='curator.compact.wake'").fetchone()
        return int(row["value"]) if row else 0

    def curator_compact_migration_position(self) -> int:
        with self._read_leaf() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key='curator.compact.migration'").fetchone()
        return int(row["value"]) if row else 0

    def migrate_curator_compact_cursors(self, cursors, *, position=None, advance=None):
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if position is not None:
                row = conn.execute("SELECT value FROM metadata WHERE key='curator.compact.migration'").fetchone()
                if (int(row["value"]) if row else 0) != position:
                    return
            conn.executemany("INSERT OR IGNORE INTO metadata(key,value) VALUES(?,?)",
                             [(f"curator.compact.thread:{key}", json.dumps(value)) for key, value in cursors])
            if advance is not None:
                conn.execute("INSERT INTO metadata(key,value) VALUES('curator.compact.migration',?)"
                             " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(advance),))

    def claim_curator_compact_cursor(self, thread_id, expected, cursor, *, wake: bool):
        key = f"curator.compact.thread:{thread_id}"
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            if (json.loads(row["value"]) if row else {}) != expected:
                return
            conn.execute("INSERT INTO metadata(key,value) VALUES(?,?)"
                         " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(cursor)))
            if wake:
                conn.execute("INSERT INTO metadata(key,value) VALUES('curator.compact.wake','1')"
                             " ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")

    def records_since(self) -> float:
        """这份账开始有记录的时刻，旧库是 0。更早开始、这里又查不到的事是结果未知，不是没有开始。"""
        with self._read_leaf() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (RECORDS_SINCE_KEY,)).fetchone()
        return float(row["value"]) if row else 0.0

    def records_lost(self) -> str:
        """坏库抢救不全又还没告诉本人时，返回另存的坏库文件名。"""
        with self._read_leaf() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (RECORDS_LOST_KEY,)).fetchone()
        return row["value"] if row else ""

    def records_lost_told(self, kept_as: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM metadata WHERE key=? AND value=?", (RECORDS_LOST_KEY, kept_as))

    def register_lost_attempt(
        self, binding: dict[str, str], *, started_at: float, owner_id: str, thread_id: str, role: str = "main",
    ) -> bool:
        """这份账开始之前就绑定过执行身份、现在查不到，是记录丢了：照原身份补登成结果未知，核对、接手和拦截都沿原来的规则走。

        补登的时间用原来的开工时间，本人后来说的话总是更新，不会又被它挡住。账开始之后的执行查不到，是正常清理掉的旧记录。
        """
        if started_at >= self.records_since():
            return False
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM agent_runs WHERE agent_run_id=? UNION ALL "
                            "SELECT 1 FROM agent_attempts WHERE attempt_id=?",
                            (binding["agent_run_id"], binding["attempt_id"])).fetchone() is not None:
                return False
            create_run_chain(conn, RunCreation(
                owner_id=owner_id, run_id=binding["run_id"], role=role, attempt_status=ATTEMPT_STATUS_UNKNOWN,
                attempt_metadata={"records_lost": True}, thread_id=thread_id,
                identity=RunCreationIdentity(binding["task_id"], new_id("task_run_id"), binding["agent_run_id"],
                                             binding["attempt_id"], ""),
            ), now=started_at)
            conn.execute("UPDATE agent_runs SET status=? WHERE agent_run_id=?",
                         (ATTEMPT_STATUS_UNKNOWN, binding["agent_run_id"]))
            conn.execute("UPDATE agent_attempts SET ended_at=? WHERE attempt_id=?", (started_at, binding["attempt_id"]))
            conn.execute(LOST_OPERATION_SQL + "WHERE attempt_id=?", (OP_UNKNOWN, started_at, binding["attempt_id"]))
        return True

    # -------------------------------------------- A.4/A.5/A.6/A.9 主链写入
    # LLM: 根运行创建新的 TaskRun，child 复用父 TaskRun；Task 本身只承载
    # owner/thread/goal 等耐久身份，不写本次执行状态。
    # 与宿主命令共用 run_creation 的同连接写入；本入口仍负责校验与事务，联测主代理及子代理创建。
    # 函数用途: 在同一事务登记任务、运行、首次尝试和委托，并把同请求阶段账绑定到真实 attempt。
    def prepare_run_identity(self, parent_run_id: str, conversation_task_id: str) -> RunCreationIdentity:
        with self._runtime_connection() as conn:
            return prepare_run_identity(conn, parent_run_id, conversation_task_id)

    def record_run_creation(
        self,
        *,
        owner_id: str,
        goal: str = "",
        conversation_task_id: str = "",
        thread_id: str = "",
        run_id: str = "",
        role: str = "",
        parent_run_id: str = "",
        attempt_status: str = "running",
        task_run_metadata: dict[str, Any] | None = None,
        host_parent_execution: HostParentExecutionRef | None = None,
        invocation_source: str = "",
        delegation_scope: dict[str, Any] | str | None = None,
        planning_origin: dict[str, object] | None = None,
        identity: RunCreationIdentity | None = None,
        publish: Callable[[], AbstractContextManager] | None = None,
    ) -> dict[str, str]:
        """create_run 权威主链写入（单事务）。

        一个 TaskRun（=一次执行）→ 一棵 root/child AgentRun 树（A.4/A.5：
        一次 TaskRun 下一棵根树；每个 TaskRun 创建一个 root AgentRun）→
        每个 AgentRun 第一个 AgentAttempt（A.6：执行任何工具前必须有
        attempt）→ current pointer（F.3 初值 generation 1）。
        conversation_task_id 与 thread_id 在同一事务进入 tasks 行（A.9：
        ConversationTaskLink 不再是独立权威）。

        ``attempt_status=pending`` 用于只完成委托登记、尚未交给 runner 的
        子代理；真实 dispatcher 启动时必须原子激活同一个 generation 1，
        不能再造一条 running attempt。默认 running 保留“登记即执行”的主代理
        和底层直接调用语义。

        F9（A.4 树建模）：child（parent 有权威记录）并入 parent 的 TaskRun，
        不新建 TaskRun/Task——树的 AgentRun 同属一个 TaskRun，链是
        Task→TaskRun→AgentRun tree→AgentAttempt；child 经 immutable
        Delegation 连接 parent AgentRun（A.7）。parent 无权威记录
        （R1 前存量/旁路）时 child 自成新树根（parent/delegation 为空 =
        合法根身份 A.7），不阻断新链。
        """
        normalized_attempt_status = str(attempt_status or "").strip().lower()
        if normalized_attempt_status not in {ATTEMPT_STATUS_PENDING, "running"}:
            raise ValueError(f"不支持的初始 attempt 状态: {attempt_status!r}")
        scope_json = (
            None
            if delegation_scope is None
            else (
                delegation_scope
                if isinstance(delegation_scope, str)
                else json.dumps(delegation_scope, ensure_ascii=False)
            )
        )

        def _execute_attempt() -> dict[str, str]:
            committed = False
            timeout_ms = 0 if self.existing_only else RUNTIME_WRITE_BUSY_TIMEOUT_MS
            # 另一库马上会绑定这里签发的执行编号。不能让网关记得绑定、个人库却查不到这一轮。
            with (sqlite_commit_durability(SQLiteCommitDurability.PRE_EFFECT),
                  self._runtime_connection() as conn, sqlite_attempt_busy_timeout(conn, timeout_ms)):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    metadata = json.loads(json.dumps(task_run_metadata or {}, ensure_ascii=False))
                    if "business_context" in metadata:
                        context = BusinessExecutionContext.from_dict(metadata["business_context"])
                        if context.owner_id != owner_id or metadata.get("session_task_ref") != context.task_id:
                            raise ValueError("business context owner/session_task_ref mismatch")
                    effective_parent_run_id = parent_run_id
                    parent = None
                    if host_parent_execution is not None:
                        parent = self._validated_parent_execution(conn, owner_id, host_parent_execution)
                        if effective_parent_run_id and effective_parent_run_id != host_parent_execution.run_id:
                            raise ValueError("host parent run_id conflicts with legacy parent")
                        effective_parent_run_id = host_parent_execution.run_id
                        inherited = _json_object(parent["metadata_json"])
                        if metadata and metadata != inherited:
                            raise ValueError("child business context conflicts with parent TaskRun")
                    elif effective_parent_run_id:
                        parent = conn.execute(
                            "SELECT t.owner_id,ar.current_attempt_id FROM agent_runs ar "
                            "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                            "JOIN tasks t ON t.task_id=tr.task_id WHERE ar.run_id=?", (effective_parent_run_id,)).fetchone()
                        if parent is not None and parent["owner_id"] != owner_id:
                            raise ValueError("parent owner mismatch")
                        if metadata:
                            raise ValueError("business child requires host parent execution proof")
                    existing_task = conn.execute("SELECT owner_id FROM tasks WHERE task_id=?", (conversation_task_id,)).fetchone()
                    if existing_task is not None and existing_task["owner_id"] != owner_id:
                        raise ValueError("task owner mismatch")
                    # 孩子登记与父代次采样在同一事务。旁路无父、无出生证明或未托管的历史记录不补签。
                    creation = {}
                    if (planning_origin and parent and parent["current_attempt_id"]
                            and normalized_attempt_status == ATTEMPT_STATUS_PENDING):
                        creation["planning_origin"] = dict(planning_origin, parent_attempt_id=parent["current_attempt_id"])
                    result = create_run_chain(
                        conn,
                        RunCreation(
                            owner_id=owner_id, goal=goal, conversation_task_id=conversation_task_id,
                            thread_id=thread_id, run_id=run_id, role=role, parent_run_id=effective_parent_run_id,
                            attempt_status=normalized_attempt_status, identity=identity,
                            task_run_metadata=metadata,
                            attempt_metadata={
                                **(_runner_identity_metadata() if normalized_attempt_status == "running"
                                   else {"lifecycle": ATTEMPT_STATUS_PENDING}),
                                **({"invocation_source": invocation_source} if invocation_source else {}),
                                "takeover_generation": 1,
                                **creation,
                            },
                        ),
                        now=time.time(),
                    )
                    timing = _attempt_stage_metadata(result["attempt_id"])
                    if timing and normalized_attempt_status == "running":
                        row = conn.execute("SELECT metadata_json FROM agent_attempts WHERE attempt_id=?", (result["attempt_id"],)).fetchone()
                        meta = _json_object(row["metadata_json"])
                        meta.update(timing)
                        conn.execute("UPDATE agent_attempts SET metadata_json=? WHERE attempt_id=?",
                                     (json.dumps(meta, ensure_ascii=False), result["attempt_id"]))
                    if scope_json is not None and result.get("delegation_id"):
                        conn.execute(
                            "UPDATE delegations SET granted_scope_json = ? WHERE delegation_id = ?",
                            (scope_json, result["delegation_id"]),
                        )
                    if identity is not None:
                        directory_id = directory_id_for_opaque(run_id, kind="run_id")
                        self._register_id_path(conn, run_id, "run_id", directory_id)
                        mapped = conn.execute("SELECT directory_id FROM id_path_mapping WHERE opaque_id=?",
                                              (run_id,)).fetchone()
                        if mapped["directory_id"] != directory_id:
                            raise RuntimeConflictError("子代理目录登记已变化，请重新派工")
                    # 文件已在事务外写完。目录发布出错则回滚本次登记，提交失败同样撤回目录。
                    with publish() if publish is not None else nullcontext():
                        conn.commit()
                        committed = True
                    note_orphan_change(self.db_path.parent)
                    return result
                except BaseException as exc:
                    if committed:
                        try:
                            exc._after_commit = True
                        except Exception:
                            pass
                    if getattr(conn, "in_transaction", False):
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                    raise

        return retry_transient_sqlite_busy(
            _execute_attempt,
            budget_seconds=0.0 if self.existing_only else RUNTIME_WRITE_RETRY_BUDGET_SECONDS,
        )

    @staticmethod
    def _validated_parent_execution(conn, owner_id: str, parent: HostParentExecutionRef):
        if not isinstance(parent, HostParentExecutionRef) or parent.owner_id != owner_id:
            raise ValueError("host parent owner mismatch")
        row = conn.execute(
            "SELECT ar.*, tr.metadata_json, t.owner_id FROM agent_runs ar "
            "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id JOIN tasks t ON t.task_id=tr.task_id "
            "WHERE ar.agent_run_id=? AND ar.run_id=? AND ar.task_run_id=? AND t.owner_id=?",
            (parent.agent_run_id, parent.run_id, parent.task_run_id, owner_id)).fetchone()
        if row is None:
            raise ValueError("host parent execution identity mismatch")
        # 稳定父边不要求running；只有提供了观察attempt时才复核准确归属及当前指针。
        if parent.observed_attempt_id is not None:
            attempt = conn.execute("SELECT agent_run_id FROM agent_attempts WHERE attempt_id=?",
                                   (parent.observed_attempt_id,)).fetchone()
            if (attempt is None or attempt["agent_run_id"] != parent.agent_run_id
                    or row["current_attempt_id"] != parent.observed_attempt_id):
                raise ValueError("host parent attempt mismatch")
        return row

    def parent_execution_ref(self, *, owner_id: str, run_id: str,
                             attempt_id: str | None = None) -> HostParentExecutionRef:
        with self._read_leaf() as conn:
            row = conn.execute("SELECT agent_run_id,task_run_id FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise ValueError("host parent execution missing")
            ref = HostParentExecutionRef(owner_id, run_id, row["agent_run_id"], row["task_run_id"], attempt_id)
            self._validated_parent_execution(conn, owner_id, ref)
            return ref

    def business_context_for_execution(self, *, owner_id: str, run_id: str,
                                        attempt_id: str) -> BusinessExecutionContext | None:
        with self._read_leaf() as conn:
            row = conn.execute(
                "SELECT tr.metadata_json,t.owner_id,ar.agent_run_id,ar.current_attempt_id "
                "FROM agent_attempts aa JOIN agent_runs ar ON ar.agent_run_id=aa.agent_run_id "
                "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id JOIN tasks t ON t.task_id=tr.task_id "
                "WHERE ar.run_id=? AND aa.attempt_id=?", (run_id, attempt_id)).fetchone()
            if row is None or row["owner_id"] != owner_id or row["current_attempt_id"] != attempt_id:
                raise ValueError("business execution run/attempt/owner mismatch")
            metadata = _json_object(row["metadata_json"])
            if "business_context" not in metadata:
                return None
            context = BusinessExecutionContext.from_dict(metadata["business_context"])
            if context.owner_id != owner_id or metadata.get("session_task_ref") != context.task_id:
                raise ValueError("business execution context/locator mismatch")
            return context

    # LLM: 请求身份已经由宿主鉴权；查找、创建链和唯一事件必须在同一写事务，重复请求不换代。
    # 函数用途: 为显式管理命令登记或复用原 pending 运行，不启动模型或普通任务调度。
    def register_host_command(self, request: HostCommandRequest) -> HostCommandBinding:
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = read_host_command(conn, request)
            if existing is not None:
                return existing
            binding = insert_host_command(conn, request, now=time.time())
        # 新开的宿主命令运行与执行轮同样是孤儿监督义务；提交后才发表。
        note_orphan_change(self.db_path.parent)
        return binding

    # LLM: 只读原请求绑定，查询不能补建链、重开 attempt 或消除 UNKNOWN；联测请求冲突和损坏记录。
    # 函数用途: 供宿主命令查询或重送前取得原始执行身份。
    def find_host_command(self, request: HostCommandIdentity) -> HostCommandBinding | None:
        with self._runtime_connection() as conn:
            return read_host_command(conn, request)

    # LLM: 仅供宿主消费已持久化的 operation 引用；owner 必须已鉴权，返回原首次绑定，不授予新执行权限。
    # 函数用途: 为插件撤销等资源管理找回原创建操作，缺失查询不创建运行。
    def find_host_command_by_operation(self, *, owner_id: str, operation_id: str) -> HostCommandBinding | None:
        with self._runtime_connection() as conn:
            return read_host_command_by_operation(conn, owner_id=owner_id, operation_id=operation_id)

    # ------------------------------------------------------------------ Task
    # LLM: Task 是可跨多次执行复用的长期身份，运行终态只能写到 TaskRun。
    # 函数用途: 新建一个 owner 级任务身份，供后续一次或多次 TaskRun 关联。
    def create_task(
        self,
        *,
        owner_id: str,
        task_id: str = "",
        thread_id: str = "",
        conversation_task_id: str = "",
        title: str = "",
        goal: str = "",
    ) -> sqlite3.Row:
        """创建 Task。task_id 缺省由框架铸造（B.1 task_id）。"""
        task_id = task_id or new_id("task_id")
        now = time.time()
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT INTO tasks(task_id, owner_id, thread_id, conversation_task_id,
                                  title, goal, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, owner_id, thread_id, conversation_task_id, title, goal, now, now),
            )
            conn.commit()
        row = self.get_task(task_id)
        assert row is not None
        return row

    # LLM: RuntimeDB 按准确 task_id 查权威行，不创建业务记录；连接模式由仓储决定，缺失返回 None 不能误当已完成。
    # 函数用途: 读取一个任务登记，供任务链和授权调用方继续核验。
    def get_task(self, task_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()

    # -------------------------------------------------------------- TaskRun
    # LLM: RuntimeDB 创建 TaskRun 会生成 ID、插入并提交，再回读权威行；生命周期/owner 准入由外层负责，修改须联查 AgentRun 创建。
    # 函数用途: 为既有任务新建一次执行总账并保存初始状态与元数据。
    def create_task_run(
        self,
        *,
        task_id: str,
        status: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> sqlite3.Row:
        task_run_id = new_id("task_run_id")
        now = time.time()
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT INTO task_runs(task_run_id, task_id, status, created_at, updated_at, metadata_json)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (task_run_id, task_id, status, now, now, json.dumps(metadata or {}, ensure_ascii=False)),
            )
            conn.commit()
        row = self.get_task_run(task_run_id)
        assert row is not None
        return row

    # LLM: RuntimeDB 精确读取 TaskRun，缺失保持 None；不得用最新行或 task-only 查询替代本入口的执行身份。
    # 函数用途: 按执行总账 ID 取回一条记录，不修改任务状态。
    def get_task_run(self, task_run_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM task_runs WHERE task_run_id = ?", (task_run_id,)
            ).fetchone()

    # LLM: 只读原 owner、主执行和精确 attempt 的既有关闭证明，同任务有任何未关执行或停机栅栏均保留。
    # 函数用途: 在同一只读快照核证锁所属任务已无执行责任，不写状态、不开新任务或重试。
    def closed_gateway_task_binding(self, *, owner_id: str, task_id: str, run_id: str,
                                    agent_run_id: str, attempt_id: str, deadline=None) -> bool:
        if not self.read_only or not self.existing_only:
            raise ValueError("closed task proof requires an existing-only readonly repository")
        with self._runtime_connection(deadline=deadline) as conn:
            return conn.execute(
                """SELECT 1 FROM agent_runs a JOIN task_runs r ON r.task_run_id=a.task_run_id
                   JOIN tasks t ON t.task_id=r.task_id
                   JOIN agent_attempts b ON b.attempt_id=a.current_attempt_id AND b.agent_run_id=a.agent_run_id
                   WHERE a.agent_run_id=? AND a.run_id=? AND a.current_attempt_id=? AND a.role='main'
                     AND a.parent_agent_run_id='' AND r.task_id=? AND t.owner_id=? AND r.closed_at>0
                     AND a.status IN ('done','failed','cancelled') AND b.status=a.status AND b.ended_at>0
                     AND NOT EXISTS (SELECT 1 FROM task_runs p WHERE p.task_id=r.task_id AND p.closed_at=0)
                     AND NOT EXISTS (SELECT 1 FROM thread_stop_fences f WHERE f.attempt_id=a.current_attempt_id)""",
                (agent_run_id, run_id, attempt_id, task_id, owner_id),
            ).fetchone() is not None

    # LLM: RuntimeDB 返回指定任务全部 TaskRun 并按创建时间排序；这是历史查询而非可恢复性判断，调用方须再核终态/current。
    # 函数用途: 列出一个任务历次执行总账，不写入数据库。
    def task_runs_for_task(self, task_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM task_runs WHERE task_id = ? ORDER BY created_at",
                (task_id,),
            ).fetchall()
        return list(rows)

    # LLM: RuntimeDB 恢复候选仅按 closed_at=0 查询规范 TaskRun；不从状态别名推断未结束，避免重扫终态历史。
    # 函数用途: 列出尚未写入 closed_at 的执行总账，供启动/发现层幂等补齐终态。
    def open_task_runs(self, *, limit: int = 0) -> list[sqlite3.Row]:
        normalized_limit = max(0, int(limit or 0))
        query = "SELECT * FROM task_runs WHERE closed_at = 0 ORDER BY created_at"
        params: tuple[object, ...] = ()
        if normalized_limit:
            query += " LIMIT ?"
            params = (normalized_limit,)
        with self._runtime_connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return list(rows)

    def open_task_runs_page(self, *, after_created_at: float = 0.0,
                            after_task_run_id: str = "", limit: int | None = None) -> dict[str, object]:
        from ..settings.defaults import default_config_int

        size = max(1, int(default_config_int("retention_scan_slice_entries") if limit is None else limit))
        with self._read_leaf() as conn:
            rows = conn.execute(
                "SELECT * FROM task_runs WHERE closed_at=0 AND (created_at,task_run_id) > (?,?) "
                "ORDER BY created_at,task_run_id LIMIT ?",
                (float(after_created_at), str(after_task_run_id), size + 1)).fetchall()
        items = list(rows[:size])
        partial = len(rows) > size
        cursor = ({"after_created_at": items[-1]["created_at"],
                   "after_task_run_id": items[-1]["task_run_id"]} if items and partial else None)
        return {"items": items, "next_cursor": cursor, "partial": partial}

    # 函数用途: 从未终态执行的部分索引出发，按执行总账主键取任务和本地日期所需的时间。
    def open_main_wake_page(self, after, limit: int):
        # run_id 可以为空或重用。最后两列让同名的执行也能跨页，库连接不跨片。
        query = (
            "SELECT a.run_id, a.task_run_id, a.rowid, r.task_id, r.created_at "
            "FROM agent_runs a INDEXED BY idx_agent_runs_current_run "
            "CROSS JOIN task_runs r ON r.task_run_id=a.task_run_id "
            "WHERE a.role='main' AND a.parent_agent_run_id='' AND " + _RUN_OPEN.replace("status", "a.status")
        )
        if after is not None:
            query += " AND (a.run_id,a.task_run_id,a.rowid)>(?,?,?)"
        query += " ORDER BY a.run_id,a.task_run_id,a.rowid LIMIT ?"
        with self._read_leaf() as conn:
            rows = conn.execute(query, (limit,) if after is None else (*after, limit)).fetchall()
        following = tuple(rows[-1][:3]) if len(rows) == limit else None
        return rows, following

    # 函数用途: 沿到期索引分片读取全部待处理字条，保留原行给事务内逐字段比对。
    def pending_wakes_reconcile_page(self, after, limit: int):
        query = "SELECT rowid AS position, * FROM wake_queue INDEXED BY idx_wake_queue_due WHERE status='pending' "
        with self._runtime_connection() as conn:
            rows = []
            if after is not None:
                # 同一时刻到期的字条可能很多，按 rowid 续读，避免每页重走同一段。
                rows = conn.execute(query + "AND next_due_at=? AND rowid>? ORDER BY rowid LIMIT ?",
                                    (*after, limit)).fetchall()
            if len(rows) < limit:
                if after is not None:
                    query += "AND next_due_at>? "
                rows.extend(conn.execute(
                    query + "ORDER BY next_due_at,rowid LIMIT ?",
                    (limit,) if after is None else (after[0], limit - len(rows)),
                ).fetchall())
        following = (rows[-1]["next_due_at"], rows[-1]["position"]) if len(rows) == limit else None
        wakes = [dict(row) for row in rows]
        for wake in wakes:
            del wake["position"]
        return wakes, following

    # LLM: S4-5g：游标值没变（空载时每轮都是 {} → {}）就不开写事务，免得每次发现都推进 runtime.db WAL、
    #   让后台规划器误以为 owner 有新写入；值变了照旧写，进度语义与并发覆盖规则不变。
    # 函数用途: 读一页未收口的任务运行并保存轮转游标，游标不变时不写库。
    def next_open_task_runs_reconcile_page(self, reader: RuntimeRepository | None = None) -> list[sqlite3.Row]:
        """发现轮转游标只保存进度；受保护对象下一轮绕回重试，不扫描终态历史。

        reader 是这个人正在用的那个仓库：给了就借它停放着的连接来读，不为看一页另开一次库。
        """
        key = "task_run_closeout.cursor"
        # 恢复发现保留原写入续点权限，但冷库观察只借用已核验的只读连接。
        if reader is None:
            reader = self
        if reader is self and self.existing_only and not self.read_only:
            reader = RuntimeRepository(self.db_path, instance_id=self.instance_id, existing_only=True, read_only=True)
        with reader._runtime_connection() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            # 只有从头开始且无活动行时才不用第二次开库；旧游标仍须回卷，坏值照常修复。
            # idx_task_runs_open_page 覆盖存在性检查；不跨调用缓存空结论。
            if (reader.existing_only and reader.read_only and (row is None or row["value"] == "{}")
                    and conn.execute("SELECT 1 FROM task_runs WHERE closed_at=0 LIMIT 1").fetchone() is None):
                return []
        try:
            cursor = json.loads(row["value"]) if row else {}
        except (ValueError, TypeError):
            cursor = {}
        page = reader.open_task_runs_page(**cursor)
        value = json.dumps(page["next_cursor"] or {})
        if (row["value"] if row else json.dumps({})) != value:
            with self.transaction() as conn:
                conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE "
                             "SET value=excluded.value", (key, value))
        return page["items"]

    def settle_empty_task_run(self, *, task_run_id: str, task_id: str,
                              generation: dict[str, object]) -> dict[str, object]:
        """调用者已持全部引用创建门；数据库最终复核空树与准确代次。"""
        now = time.time()
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE task_runs SET status='cancelled',closed_at=?,updated_at=? "
                "WHERE task_run_id=? AND task_id=? AND closed_at=0 AND created_at=? AND updated_at=? "
                "AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE task_run_id=?)",
                (now, now, task_run_id, task_id, generation["created_at"], generation["updated_at"],
                 task_run_id)).rowcount
            if not changed:
                return {"settled": False, "reason": "empty_task_run_generation_changed"}
            self._append_event_conn(conn, event_type="task_run.closed", attempt_id="", agent_run_id="",
                                    task_run_id=task_run_id, payload={"status": "cancelled", "task_id": task_id,
                                    "reason": "unstarted_no_references", "operator": "conversation-runtime"})
        return {"settled": True}

    def preview_task_run_agent_tree(self, *, task_run_id: str) -> dict[str, object]:
        """只读复用原树判据；真正写入仍在独立事务重新核验。"""
        with self._runtime_connection() as conn:
            return _preview_task_run_agent_tree(conn, task_run_id)

    # ------------------------------------------------------------ AgentRun
    # LLM: RuntimeDB 新 AgentRun 以空 current 和初始 epoch 入库并提交；父为空表示根，只有后续 create_attempt 才获取执行权。
    # 函数用途: 创建主代理或子代理的逻辑执行节点，不启动 runner 或工具。
    def create_agent_run(
        self,
        *,
        task_run_id: str,
        parent_agent_run_id: str = "",
        role: str = "",
        run_id: str = "",
    ) -> sqlite3.Row:
        """创建 AgentRun。parent 为空 = root 身份（A.5/A.7，合法）。

        root/child 的 current attempt pointer 在 create_attempt 时 CAS 生效。
        """
        agent_run_id = new_id("agent_run_id")
        now = time.time()
        with self._runtime_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO agent_runs(agent_run_id, task_run_id, parent_agent_run_id,
                                       delegation_id, run_id, role, status,
                                       current_attempt_id, current_attempt_generation,
                                       workspace_epoch, created_at, updated_at)
                VALUES(?, ?, ?, '', ?, ?, '', '', 0, 1, ?, ?)
                """,
                (agent_run_id, task_run_id, parent_agent_run_id, run_id, role, now, now),
            )
            self._reopen_task_run_for_attempt_conn(
                conn,
                {"task_run_id": task_run_id},
                agent_run_id,
                "",
                now,
            )
            conn.commit()
        note_orphan_change(self.db_path.parent)
        row = self.get_agent_run(agent_run_id)
        assert row is not None
        return row

    # LLM: RuntimeDB 以规范 agent_run_id 读取唯一节点，缺失返回 None；修改须保持调用方准确执行链而非投影身份。
    # 函数用途: 读取一个逻辑代理节点的状态与 current 指针。
    def get_agent_run(self, agent_run_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM agent_runs WHERE agent_run_id = ?", (agent_run_id,)
            ).fetchone()

    # LLM: RuntimeDB 用既有 run_id 对账 AgentRun，不按线程或文本猜身份；查询本身不赋予该 run 写入权限。
    # 函数用途: 把外层 runner 的 run_id 映射到权威逻辑代理行。
    def agent_run_for_run_id(self, run_id: str) -> sqlite3.Row | None:
        """按既有 subagent run_id 找权威 AgentRun（新旧对账键，B.6 重算链路）。"""
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)
            ).fetchone()

    def task_link_run(self, run_id: str, *, include_goal: bool = True) -> sqlite3.Row | None:
        """仅按运行编号点查原树和当前代次，不把同一会话或任务下的其他运行当作它。"""
        return self._task_link_row(run_id, include_goal=include_goal)

    def task_link_run_matches(self, run_id: str, previous: sqlite3.Row | None) -> bool:
        """提交前只取匹配结论。没有借用任务目标时，进度和目标变化都不影响补链。"""
        if previous is None:
            with self._read_leaf() as conn:
                return conn.execute("SELECT 1 FROM agent_runs WHERE run_id=? LIMIT 1", (run_id,)).fetchone() is None
        match = self._task_link_row(run_id, include_goal=previous["goal"] is not None, previous=previous)
        return match is not None and bool(match[0])

    def _task_link_row(self, run_id, *, include_goal, previous=None):
        query = """SELECT t.owner_id,t.thread_id,t.conversation_task_id,CASE WHEN ? THEN t.goal END AS goal,
                          a.created_at,a.parent_agent_run_id,a.agent_run_id,a.task_run_id,a.workspace_epoch,
                          a.status,b.status AS attempt_status,b.ended_at,a.current_attempt_id,a.current_attempt_generation
                   FROM agent_runs a
                   LEFT JOIN task_runs r ON r.task_run_id=a.task_run_id
                   LEFT JOIN tasks t ON t.task_id=r.task_id
                   LEFT JOIN agent_attempts b ON b.attempt_id=a.current_attempt_id
                        AND b.agent_run_id=a.agent_run_id AND b.attempt_generation=a.current_attempt_generation
                   WHERE a.run_id=? LIMIT 2"""
        params = (include_goal, run_id)
        if previous is not None:
            query = f"""SELECT (owner_id,thread_id,conversation_task_id,goal,created_at,parent_agent_run_id,
                                agent_run_id,task_run_id,workspace_epoch,status,attempt_status,ended_at,
                                current_attempt_id,current_attempt_generation)
                               IS (?,?,?,?,?,?,?,?,?,?,?,?,?,?) FROM ({query})"""
            params = (*previous, *params)
        with self._read_leaf() as conn:
            rows = conn.execute(query, params).fetchall()
        if len(rows) > 1:
            raise ValueError(f"运行编号不唯一，保留原活动成员 run_id={run_id}")
        return rows[0] if rows else None

    def recover_background_restart_attempt(
        self, authority: dict, *, owner_id: str, thread_id: str, generation: int,
        runner_pid: int, runner_start_time: str, request_id: str,
    ) -> str:
        """收回已核验退出的原 Gateway 后台轮，空字符串表示可按原唤醒续接。"""
        if holder_is_alive(runner_pid, runner_start_time):
            return "background_attempt_runner_exit_unconfirmed"
        agent_run_id, attempt_id = authority["agent_run_id"], authority["attempt_id"]
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT ar.task_run_id, ar.status AS run_status, ar.workspace_epoch, "
                "aa.status AS attempt_status, aa.ended_at, aa.metadata_json "
                "FROM agent_runs ar JOIN agent_attempts aa ON aa.agent_run_id=ar.agent_run_id "
                "AND aa.attempt_id=ar.current_attempt_id AND aa.attempt_generation=ar.current_attempt_generation "
                "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id JOIN tasks t ON t.task_id=tr.task_id "
                "WHERE ar.agent_run_id=? AND aa.attempt_id=? AND aa.attempt_generation=? "
                "AND ar.run_id=? AND ar.role='main' AND ar.parent_agent_run_id='' "
                # 无根任务的原后台轮不填 RuntimeDB thread_id；原会话 claim 已准确绑定 thread。
                "AND t.task_id=? AND t.owner_id=? AND t.thread_id IN ('',?) "
                "AND NOT EXISTS (SELECT 1 FROM thread_stop_fences WHERE attempt_id=aa.attempt_id)",
                (agent_run_id, attempt_id, generation, authority["run_id"], authority["task_id"], owner_id, thread_id),
            ).fetchone()
            if row is None:
                return "background_attempt_identity_changed"
            meta = _json_object(row["metadata_json"])
            if meta.get("runner_pid") != runner_pid or meta.get("runner_start_time") != runner_start_time:
                return "background_attempt_runner_changed"
            if _attempt_effect_blocker(conn, agent_run_id, attempt_id, generation) is not None:
                return "background_attempt_effect_unsettled"
            scope = exec_lock_scope(agent_run_id)
            lock = conn.execute("SELECT * FROM resource_locks WHERE canonical_scope=?", (scope,)).fetchone()
            if conn.execute("SELECT 1 FROM resource_locks WHERE attempt_id=? AND canonical_scope!=? LIMIT 1",
                            (attempt_id, scope)).fetchone() is not None:
                return "background_attempt_resource_lock_present"
            if lock is not None and (
                lock["attempt_id"] != attempt_id or lock["attempt_generation"] != generation
                or lock["workspace_epoch"] != row["workspace_epoch"]
                or lock["pid"] != runner_pid or lock["start_token"] != runner_start_time
            ):
                return "background_attempt_lock_identity_changed"
            if row["attempt_status"] == "cancelled" and row["ended_at"] > 0 and lock is None:
                return "" if row["run_status"] in RUN_STATUS_LEGACY_CREATED | {"cancelled"} else "background_run_terminal"
            if (row["run_status"] not in RUN_STATUS_LEGACY_CREATED or row["ended_at"] != 0
                    or row["attempt_status"] not in {"running", "created"}):
                return "background_attempt_not_parkable"
            current = time.time()
            conn.execute("UPDATE agent_attempts SET status='cancelled', ended_at=? WHERE attempt_id=?",
                         (current, attempt_id))
            conn.execute("UPDATE agent_runs SET status='cancelled', updated_at=? WHERE agent_run_id=?",
                         (current, agent_run_id))
            _cancel_unstarted_tool_operations(conn, agent_run_id=agent_run_id, attempt_id=attempt_id, now=current)
            conn.execute("DELETE FROM resource_locks WHERE canonical_scope=? AND attempt_id=?", (scope, attempt_id))
            self._append_event_conn(conn, event_type="agent_run.completed", attempt_id=attempt_id,
                agent_run_id=agent_run_id, task_run_id=row["task_run_id"], payload={
                    "status": "cancelled", "runtime_reason": "gateway_restart_park",
                    "restart_request_id": request_id, "claim_id": authority["claim_id"],
                })
        return ""

    # LLM: RuntimeDB 启动恢复复用 owner 活动回合的 current CAS；PID/start 身份不可核实则保持原行，不能以年龄推断死亡。
    # 函数用途: 启动时统一调和已经证实进程死亡的运行轮，与按用户恢复保持同一判断和写入路径。
    def recover_stale_attempts(self, *, now: float | None = None) -> list[str]:
        """RUN-01（2026-08-15 C1 真机实证）：普通 CLI run 崩溃后悬挂 attempt 的调和。

        现象：CLI run 被 kill -9 后，agent_runs 卡 created、attempt 卡 running，
        startup_recovery 的崩溃检测只覆盖子代理后台任务（无 pid 记录），导致
        悬挂 attempt 永久不可见。本函数用 attempt 落账的 runner 身份做进程死亡
        证明：仅当 pid 明确查无此进程（ProcessLookupError）或 pid 存活但
        start_time 不匹配（pid 复用 = 原进程已死）才归 unknown；无 pid 记录、
        进程存活且 start_time 匹配、或不可证实（unverifiable）一律保持原态
        （fail-closed 不猜）。判定与 scheduler P0-4 recover_interrupted_executions
        及 长期助手 cron/executions.py 同模式；只调和 current_attempt 非终态的 run。

        函数用途: 把崩溃且进程死亡被证实的悬挂 run/attempt 收敛为 unknown 终态，
        返回被调和（归 unknown）的 agent_run_id 列表。
        """
        current = time.time() if now is None else now
        recovered: list[str] = []
        with self._runtime_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT ar.agent_run_id, ar.current_attempt_id,
                       at.metadata_json, at.status AS attempt_status
                FROM agent_attempts at INDEXED BY idx_agent_attempts_open_time
                CROSS JOIN agent_runs ar ON ar.agent_run_id = at.agent_run_id AND ar.current_attempt_id = at.attempt_id
                WHERE {open_attempt('at.')} AND at.status IN ('running', 'created')
                """,
            ).fetchall()
            for row in rows:
                startup_checkpoint(paced=True)
                if _mark_dead_runner_attempt_unknown(conn, row, current):
                    recovered.append(str(row["agent_run_id"] or ""))
            conn.commit()
        return recovered

    # LLM: LEFT JOIN保留孤儿/坏指针；legacy unknown即使写过结清标记也继续列出，直到状态收敛。保持旧输出字段。
    # 函数用途: 列出尚未取消收敛的历史unknown、无身份尝试和无尝试孤儿。
    def unidentified_stale_attempts(self) -> list[dict[str, Any]]:
        with self._runtime_connection() as conn:
            rows = self._stale_runtime_rows(conn, limit=0)
        result = []
        for row in rows:
            startup_checkpoint(paced=True)
            meta = _json_object(row["metadata_json"])
            if row["attempt_status"] != "unknown" and (meta.get("operator_settled_at") or meta.get("settled_at")):
                continue
            if row["attempt_status"] != "unknown" and _runner_pid_recorded(row["metadata_json"]):
                continue
            result.append({
                "agent_run_id": str(row["agent_run_id"] or ""), "run_id": str(row["run_id"] or ""),
                "attempt_id": str(row["current_attempt_id"] or ""), "role": str(row["role"] or ""),
                "run_status": str(row["run_status"] or ""),
                "attempt_status": str(row["attempt_status"] or ("missing_attempt_row" if row["current_attempt_id"] else "never_created")),
                "started_at": float(row["started_at"] or 0.0),
            })
        return result

    # LLM: 两个索引分支各取B+1，在内存仅合并这一页；旧事件不得隐藏unknown，空/悬空指针保持区别。
    # 函数用途: 读取活动attempt与created孤儿，不让终态运行历史进入维护扫描或SQL排序。
    def _stale_runtime_rows(self, conn, *, after: tuple = (0.0, ""), limit: int = 256) -> list:
        projection = ("SELECT ar.agent_run_id, ar.run_id, ar.role, ar.status AS run_status, ar.current_attempt_id, "
                      "at.status AS attempt_status, {time} AS started_at, at.metadata_json ")
        unsettled = (" AND (at.status='unknown' OR NOT EXISTS (SELECT 1 FROM runtime_events ev "
                     "WHERE ev.agent_run_id=ar.agent_run_id AND ev.attempt_id=COALESCE(ar.current_attempt_id,'') "
                     f"AND ev.event_type='agent_run.operational_settlement' AND {rare_event('ev.')})) ")
        page_limit = int(limit) + 1 if limit else -1
        rows = conn.execute(
            projection.format(time="at.started_at") +
            "FROM agent_attempts at INDEXED BY idx_agent_attempts_open_time "
            "JOIN agent_runs ar ON ar.agent_run_id=at.agent_run_id AND ar.current_attempt_id=at.attempt_id "
            f"WHERE {open_attempt('at.')} AND at.status IN ('running','created','unknown') "
            "AND (at.started_at,at.agent_run_id) > (?,?) " + unsettled +
            "ORDER BY at.started_at,at.agent_run_id LIMIT ?", (*after, page_limit),
        ).fetchall()
        rows += conn.execute(
            projection.format(time="ar.created_at") +
            "FROM agent_runs ar INDEXED BY idx_agent_runs_created_time "
            "LEFT JOIN agent_attempts at ON at.attempt_id=ar.current_attempt_id AND at.agent_run_id=ar.agent_run_id "
            "WHERE ar.status='created' AND at.attempt_id IS NULL "
            "AND (ar.created_at,ar.agent_run_id) > (?,?) " + unsettled +
            "ORDER BY ar.created_at,ar.agent_run_id LIMIT ?", (*after, page_limit),
        ).fetchall()
        rows.sort(key=lambda row: (row["started_at"], row["agent_run_id"]))
        return rows[:limit] if limit else rows

    # LLM: 候选在短只读快照读取；写事务逐id重读并比对前像，继续核原死亡/lease/current约束；年龄跨门槛可提前重访，不重放工具。
    # 函数用途: 将历史无关的候选读取移出写锁，只在批内CAS结清安全欠账。
    def settle_unidentified_attempts(self, *, older_than_seconds: float, now: float | None = None,
                                     settled_by: str = "explicit_control", automatic: bool = False) -> list[str]:
        current = time.time() if now is None else float(now)
        cutoff = current - max(0.0, float(older_than_seconds))
        settled: list[str] = []
        after = getattr(self, "_stale_settlement_cursor", (0.0, "")) if automatic else (0.0, "")
        revisit_at = getattr(self, "_stale_settlement_revisit_at", 0.0) if automatic else 0.0
        if automatic and revisit_at and current >= revisit_at:
            # 已见候选跨过原年龄门槛时重访；不是因为短页长度而每拍重置。
            after, revisit_at = (0.0, ""), 0.0
        with self._kept_read_connection() as conn:
            rows = self._stale_runtime_rows(conn, after=after, limit=256 if automatic else 0)
        if rows:
            with self.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for candidate in rows:
                    row = conn.execute(
                        "SELECT ar.agent_run_id, ar.run_id, ar.role, ar.status AS run_status, ar.current_attempt_id, "
                        "at.status AS attempt_status, COALESCE(at.started_at,ar.created_at) AS started_at, at.metadata_json "
                        "FROM agent_runs ar LEFT JOIN agent_attempts at "
                        "ON at.attempt_id=ar.current_attempt_id AND at.agent_run_id=ar.agent_run_id "
                        "WHERE ar.agent_run_id=? AND (at.status='unknown' OR NOT EXISTS "
                        "(SELECT 1 FROM runtime_events ev WHERE ev.agent_run_id=ar.agent_run_id "
                        "AND ev.attempt_id=COALESCE(ar.current_attempt_id,'') "
                        f"AND ev.event_type='agent_run.operational_settlement' AND {rare_event('ev.')}))",
                        (candidate["agent_run_id"],),
                    ).fetchone()
                    if row is None or dict(row) != dict(candidate):
                        continue
                    if float(row["started_at"] or 0) <= cutoff and self._settle_stale_runtime_row(
                            conn, row, current, settled_by, automatic):
                        settled.append(str(row["agent_run_id"]))
        if automatic:
            # 短页保留位置，下一次空页才开始新一轮活动集；过早/活锁候选不会永久饥饿。
            self._stale_settlement_cursor = (rows[-1]["started_at"], rows[-1]["agent_run_id"]) if rows else (0.0, "")
            for row in rows:
                if row["attempt_status"] not in (None, "unknown"):
                    continue
                age = max(max(0.0, float(older_than_seconds)), 86400 if row["attempt_status"] == "unknown" else _ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS)
                eligible_at = float(row["started_at"] or 0.0) + age
                if eligible_at > current:
                    revisit_at = min(revisit_at, eligible_at) if revisit_at else eligible_at
            self._stale_settlement_revisit_at = revisit_at
        return settled

    # LLM: 没有 attempt、op、资源锁或子运行才证明未执行；非空悬空指针是损坏，绝不当孤儿取消。
    # 函数用途: 事务内复核并取消从未开始的孤儿，写结构化原因与运维确认事件。
    def _settle_orphan_created(self, conn, row, now: float, actor: str) -> bool:
        if not _orphan_created_has_no_execution(conn, row):
            return False
        run_id = row["agent_run_id"]
        changed = conn.execute(
            "UPDATE agent_runs SET status='cancelled', updated_at=? WHERE agent_run_id=? AND status='created' "
            "AND COALESCE(current_attempt_id,'')=''", (now, run_id)
        ).rowcount
        if changed:
            self._append_event_conn(conn, event_type="agent_run.operational_settlement", attempt_id="",
                agent_run_id=run_id, payload={"recovery_reason": "orphan_created_no_attempt", "settled_by": actor,
                                             "operator_settled_at": now, "status": "cancelled"})
        return bool(changed)

    # LLM: 原IMMEDIATE事务内通过阈值、runner及全锁死亡证明的current attempt才可取消；旧标记不跳过unknown。
    #   释放旧锁并取消未启动CLAIMED，不改执行中/UNKNOWN工具或DIRTY/MUTATING，不伪造noop/成功；run已有终态不覆盖。
    # 函数用途: 取消并解锁安全可结清的旧运行，保留abandoned及原状态审计，允许后续新attempt。
    def _settle_stale_runtime_row(self, conn, row, now: float, actor: str, automatic: bool) -> bool:
        if row["attempt_status"] is None:
            if automatic and now - row["started_at"] < _ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS:
                return False
            return self._settle_orphan_created(conn, row, now, actor)
        meta = _json_object(row["metadata_json"])
        status = row["attempt_status"]
        if status != "unknown" and (meta.get("settled_at") or meta.get("operator_settled_at")):
            return False
        if automatic and (status != "unknown" or now - row["started_at"] < 86400):
            return False
        if _runner_pid_recorded(row["metadata_json"]):
            if status != "unknown" or holder_is_alive(int(meta["runner_pid"]), str(meta.get("runner_start_time") or "")):
                return False
        locks = conn.execute("SELECT * FROM resource_locks WHERE attempt_id=?", (row["current_attempt_id"],)).fetchall()
        if any(not self._lock_is_takeoverable(lock, now) for lock in locks):
            return False
        meta.update({"settled_by": actor, "settled_at": now, "operator_settled_at": now,
                     "previous_attempt_status": status, "effect_disposition": "abandoned"})
        meta.setdefault("recovery_reason", "historical_unknown_acknowledged" if status == "unknown" else "no_runner_identity")
        changed = conn.execute(
            "UPDATE agent_attempts SET status='cancelled', ended_at=CASE WHEN ended_at=0 THEN ? ELSE ended_at END, "
            "metadata_json=? WHERE attempt_id=? AND status=? AND EXISTS "
            "(SELECT 1 FROM agent_runs WHERE agent_run_id=? AND current_attempt_id=?)",
            (now, json.dumps(meta, ensure_ascii=False), row["current_attempt_id"], status,
             row["agent_run_id"], row["current_attempt_id"]),
        ).rowcount
        if changed:
            conn.execute("DELETE FROM resource_locks WHERE attempt_id=?", (row["current_attempt_id"],))
            _cancel_unstarted_tool_operations(conn, agent_run_id=row["agent_run_id"], now=now,
                                             attempt_id=row["current_attempt_id"])
            conn.execute("UPDATE agent_runs SET status='cancelled', updated_at=? WHERE agent_run_id=? AND current_attempt_id=? "
                         "AND status NOT IN ('done', 'failed', 'cancelled', 'abandoned')",
                         (now, row["agent_run_id"], row["current_attempt_id"]))
            self._append_event_conn(conn, event_type="agent_run.operational_settlement", attempt_id=row["current_attempt_id"],
                agent_run_id=row["agent_run_id"], payload={"operator_settled_at": now, "settled_by": actor,
                                                         "status": "cancelled", "previous_status": status})
        return bool(changed)

    # LLM: exec 锁仍只按原死亡证明回收；终态且租约到期的工具锁按同事务 UNKNOWN/DIRTY 收口。
    #   bounded仅保留调用兼容；始终扫描一页，游标回到起点表示本轮扫描完成。
    # 函数用途: 有界回收死持主或已停止续租的终态工具锁，保留未决副作用证明。
    def cleanup_stale_resource_locks(self, *, now: float | None = None, bounded: bool = True) -> list[str]:
        current = time.time() if now is None else float(now)
        released = []
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            after = getattr(self, "_stale_lock_cursor", (0.0, ""))
            rows = conn.execute("SELECT * FROM resource_locks WHERE (lease_expires_at,lock_id) > (?,?) "
                "ORDER BY lease_expires_at,lock_id LIMIT ?", (*after, 256)).fetchall()
            for lock in rows:
                if not self._lock_is_takeoverable(lock, current):
                    if (str(lock['canonical_scope']).startswith(EXEC_LOCK_SCOPE_PREFIX)
                            or float(lock['lease_expires_at']) > current):
                        continue
                    # 整 attempt 清理必须等每把工具锁到期；exec 锁始终留给原生命周期，不由工具兜底释放。
                    protected = conn.execute('SELECT 1 FROM resource_locks WHERE attempt_id = ? '
                        'AND (substr(canonical_scope, 1, ?) = ? OR lease_expires_at > ?) LIMIT 1',
                        (str(lock['attempt_id'] or ''), len(EXEC_LOCK_SCOPE_PREFIX), EXEC_LOCK_SCOPE_PREFIX, current)).fetchone()
                    if protected is not None:
                        continue
                    _, lock_ids = self._release_terminal_attempt_resources_conn(conn, str(lock['attempt_id'] or ''),
                        reason='terminal_attempt_lease_expired', now=current)
                    released.extend(lock_ids)
                    continue
                # 仅收回死 holder 的执行权；op/mutation 不属于运维确认，必须完整保留原未知/脏事实。
                fields = ("lock_id", "canonical_scope", "holder_instance", "pid", "start_token", "attempt_id",
                          "attempt_generation", "workspace_epoch", "tool_operation_generation", "lease_expires_at", "updated_at")
                changed = conn.execute("DELETE FROM resource_locks WHERE " + " AND ".join(f"{key}=?" for key in fields),
                                       tuple(lock[key] for key in fields)).rowcount
                if changed:
                    released.append(str(lock["lock_id"]))
            self._stale_lock_cursor = (rows[-1]["lease_expires_at"], rows[-1]["lock_id"]) if len(rows) == 256 else (0.0, "")
        return released

    # LLM: 原死亡恢复先标unknown；自动仅取消满24小时unknown与一小时孤儿，不重放未决工具或洗白脏资源。
    # 函数用途: 为启动及后台维护提供幂等结清入口，自动解除可安全取消的历史unknown阻塞。
    def cleanup_stale_runtime(self, *, now: float | None = None) -> dict[str, list[str]]:
        current = time.time() if now is None else float(now)
        recovered = self.recover_stale_attempts(now=current)
        locks = self.cleanup_stale_resource_locks(now=current, bounded=True)
        settled = self.settle_unidentified_attempts(older_than_seconds=3600, now=current,
                                                   settled_by="gateway_maintenance", automatic=True)
        return {"recovered": recovered, "settled": settled, "released_locks": locks}

    # LLM: RuntimeDB 仅本入口允许凭准确 task/run、完整工具归档与稳定资源自动恢复 UNKNOWN；保留以下逐项合同并联查活动回合恢复测试。
    # This is the only automatic exception to the generic UNKNOWN hard stop.  It accepts
    # two exact durable identities plus a complete operation-record projection, then proves in
    # one transaction that no handler outcome or mutation is uncertain.  Never broaden it to a
    # task-only match, model text, error strings, PID age, or a best-effort archive scan.
    # Owner Agents may be loaded lazily after Gateway startup: reconcile only this exact
    # current runner using durable PID/start identity, then apply the unchanged effect proof.
    # A cancelled attempt previously unknown must still pass the same proof before returning
    # not_required; operational settlement is not durable effect evidence or permission to replay.
    # 函数用途: 按精确执行绑定核对旧工具和资源证据；运维取消不能绕过原副作用安全闸。
    def recover_recorded_active_turn_attempt(
        self,
        *,
        task_id: str,
        run_id: str,
        recorded_operation_facts: dict[str, dict[str, str]],
        operator: str,
        expected_attempt_id: str = "",
        expected_agent_run_id: str = "",
        unless_stopped: bool = False,
        next_step_is_told: dict | None = None,
    ) -> dict[str, Any]:
        """Recover one exact root turn only when every started effect is durable.

        Generic ``unknown`` attempts still require ``recover_attempt_unknown``.
        This narrower path is authorized only by an already validated active-turn
        recovery marker at the transport layer. RuntimeDB independently requires
        the exact task+run pair, the current unknown (or provably dead) attempt, terminal tool rows,
        matching durable operation records, and no MUTATING/DIRTY resource.
        """

        selected_task_id = str(task_id or "").strip()
        selected_run_id = str(run_id or "").strip()
        if not selected_run_id:
            return {"recovered": False, "status": "blocked", "reason": "identity_missing"}
        recorded = _normalize_recorded_operation_facts(recorded_operation_facts)
        with self.transaction() as conn:
            if unless_stopped:
                # 本人可能正在点停止：先拿写权再看，停止要么已经写下，要么等这笔恢复之后再写。
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM thread_stop_fences WHERE attempt_id=?", (expected_attempt_id,)).fetchone():
                    return {"recovered": False, "status": "blocked", "reason": "stopped_by_the_person"}
            if not selected_task_id:
                # 执行身份先建在库里、再写回请求，写回之后才会找模型或用工具。进程死在这两步之间时请求里没有任务编号，
                #   但这一轮的编号就是请求自己的编号：只有一条、又是主回合，才算找到，后面的核对照样一条不少。
                rows = conn.execute(
                    "SELECT tr.task_id, ar.role='main' AND ar.parent_agent_run_id='' AS is_root FROM agent_runs ar "
                    "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id WHERE ar.run_id=?", (selected_run_id,)).fetchall()
                if len(rows) != 1 or not rows[0]["is_root"]:
                    return {"recovered": False, "status": "blocked" if rows else "absent",
                            "reason": "identity_missing" if rows else "no_exact_run"}
                selected_task_id = rows[0]["task_id"]
            row = _exact_active_turn_run(conn, selected_task_id, selected_run_id)
            if row is None:
                return {"recovered": False, "status": "absent", "reason": "no_exact_run"}
            attempt_id = str(row["current_attempt_id"] or "")
            mismatch = _execution_binding_mismatch(row, expected_attempt_id, expected_agent_run_id)
            diagnostics: dict[str, Any] = {}
            if mismatch:
                diagnostics = {"binding_mismatch": mismatch}
                stale = _stale_unbound_attempt(conn, row, expected_attempt_id) if set(mismatch) == {"attempt_id"} else None
                if stale is None:
                    return {"recovered": False, "status": "blocked", "reason": "execution_binding_changed", **diagnostics}
                diagnostics["stale_unbound_attempt"] = stale
                # 请求最后绑定的 attempt 仍按原口径过副作用证明，非终态不能被跳过。证明不看生命周期标签：被新代取代转成
                #   cancelled（正常路径）或 failed 的 A1 同样可能已执行工具，未结算/缺回执/资源不稳就照原结构阻断。
                bound_status = str(stale["bound_attempt_status"])
                if bound_status not in _ATTEMPT_TERMINAL_STATUSES:
                    return {"recovered": False, "status": "blocked", "reason": "execution_binding_changed", **diagnostics}
                bound_report = _active_turn_effect_recovery_report(conn, expected_attempt_id, recorded)
                if bound_report.get("ok") is not True:
                    return {"recovered": False, "status": "blocked", "attempt_id": expected_attempt_id,
                            **bound_report, **diagnostics}
                if int(bound_report.get("cancelled_unstarted_operation_count") or 0):
                    # 原路径只在 current attempt 上取消未启动的领取；这里不替非 current 的绑定 attempt 改账，仍拒绝。
                    return {"recovered": False, "status": "blocked", "reason": "execution_binding_changed",
                            "attempt_id": expected_attempt_id, **diagnostics}
            attempt_status = str(row["attempt_status"] or "")
            if attempt_status in {"running", "created"} and _mark_dead_runner_attempt_unknown(
                conn, row, time.time(),
            ):
                attempt_status = ATTEMPT_STATUS_UNKNOWN
            recovery_reason = _main_agent_recovery_reason(
                str(row["run_status"] or ""),
                attempt_status,
            )
            settled_unknown = (attempt_status == "cancelled"
                               and _json_object(row["metadata_json"]).get("previous_attempt_status") == "unknown")
            if attempt_status != ATTEMPT_STATUS_UNKNOWN and not settled_unknown:
                not_required = not recovery_reason and attempt_status in _ATTEMPT_TERMINAL_STATUSES
                return {
                    "recovered": False,
                    "status": "not_required" if not_required else "blocked",
                    "reason": "attempt_already_terminal" if not_required else (
                        recovery_reason or "attempt_not_unknown"
                    ),
                    "attempt_id": attempt_id,
                    **diagnostics,
                }
            operation_report = _active_turn_effect_recovery_report(
                conn,
                attempt_id,
                recorded,
            )
            if operation_report.get("ok") is not True:
                return {
                    "recovered": False,
                    "status": "blocked",
                    "attempt_id": attempt_id,
                    **operation_report,
                    **diagnostics,
                }
            if settled_unknown:
                return {"recovered": False, "status": "not_required", "reason": "attempt_already_terminal",
                        "attempt_id": attempt_id, **diagnostics}
            _cancel_unstarted_tool_operations(
                conn,
                agent_run_id=str(row["agent_run_id"] or ""),
                attempt_id=attempt_id,
                now=time.time(),
            )
            recorded_count = int(operation_report["recorded_operation_count"] or 0)
            result = _recover_unknown_attempt_conn(
                self,
                conn,
                attempt_id=attempt_id,
                operator=operator,
                effect_disposition="recorded" if recorded_count else "confirmed_noop",
                reason="同一 active turn 崩溃重排；已核对全部工具终态与耐久记录",
                event_facts={
                    "recovery_mode": "recorded_active_turn",
                    "task_id": selected_task_id,
                    "run_id": selected_run_id,
                    **operation_report,
                },
            )
            if next_step_is_told and result.get("recovered"):
                conn.execute("UPDATE agent_attempts SET metadata_json=json_set(metadata_json,'$.next_step_is_told',json(?)) "
                             "WHERE attempt_id=?", (json.dumps(next_step_is_told, ensure_ascii=False), attempt_id))
            return {**result, "status": "recovered" if result.get("recovered") else "blocked", **diagnostics}

    def killed_background_steps(self) -> list[dict[str, Any]]:
        """进程已证实死亡、还没核对清楚的后台一步，和同一步里在它之前的执行；定时轮次由调度恢复核对，不在内。"""
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT ar.agent_run_id, ar.run_id, at.attempt_id, at.started_at, tr.task_id "
                "FROM agent_attempts at INDEXED BY idx_agent_attempts_open_time "
                "JOIN agent_runs ar ON ar.agent_run_id=at.agent_run_id AND ar.current_attempt_id=at.attempt_id "
                "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                f"WHERE {open_attempt('at.')} AND at.status='unknown' AND ar.role='main' "
                "AND substr(ar.run_id,1,5)!='srun_' AND CASE WHEN json_valid(at.metadata_json) "
                "THEN json_extract(at.metadata_json,'$.invocation_source') END='background_main_agent'").fetchall()
            return [{**row, "attempts": _executions_of_the_step(conn, row["agent_run_id"])} for row in rows]

    def told_by_killed_step(self, task_id: str) -> dict:
        """上一步被强杀并已核对清楚时，它做过的事记在哪里；下一步开工后当前执行就换成新的，只交这一次。"""
        with self._runtime_connection() as conn:
            run = self._main_agent_run_for_task_conn(conn, task_id)
            attempt = conn.execute("SELECT metadata_json FROM agent_attempts WHERE attempt_id=? AND status=?",
                                   (run["current_attempt_id"], ATTEMPT_STATUS_RECOVERED)).fetchone() if run is not None else None
        return _json_object(attempt["metadata_json"]).get("next_step_is_told", {}) if attempt is not None else {}

    # LLM: 调用方已证实原进程死亡。声明只读的脚本除自身输出外不改任何东西，被打断等同失败、没有外部效果
    #   （与 classify_started_failure 的 declared_read_only 同口径）；其它启动过又没有回执的操作原样保留为未知。
    # 函数用途: 结清一轮里被打断的只读脚本，返回本轮全部有回执的操作，供原轮续跑核对。
    def finished_round_operations(self, run_id: str, *, interrupted_read_only: str = "") -> dict[str, dict[str, str]]:
        now = time.time()
        receipt = json.dumps({"ok": False, "handler_executed": True, "effect_outcome": "failed"})
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if interrupted_read_only:
                conn.execute(
                    "UPDATE tool_operations SET status=?, settled_at=?, updated_at=?, "
                    "outcome_json=json_set(outcome_json,'$.result',json(?),'$.unknown_reason','') "
                    "WHERE operation_type=? AND status IN (?,?) AND handler_started_at>0 "
                    "AND agent_run_id IN (SELECT agent_run_id FROM agent_runs WHERE run_id=?)",
                    (OP_FAILED, now, now, receipt, interrupted_read_only, OP_EXECUTING, OP_UNKNOWN, run_id))
            rows = conn.execute(
                "SELECT o.operation_id, o.operation_type, o.status FROM tool_operations o "
                "JOIN agent_runs r ON r.agent_run_id=o.agent_run_id "
                "WHERE r.run_id=? AND o.status IN (?,?) AND o.settled_at>0", (run_id, OP_SUCCEEDED, OP_FAILED)).fetchall()
        return {row["operation_id"]: {"status": row["status"], "operation_type": row["operation_type"]} for row in rows}

    # LLM: 只由已证实原进程死亡、并决定让同一轮重来的调用方使用。被打断的那次执行可能已自己正常结束（done/cancelled），
    #   不走 unknown → recovered，不标就没有人知道下一次执行是它的重来。标在那次执行上，所以只对紧接着的一次有效。
    # 函数用途: 同一轮要重来：下一次执行原样重复的调用取回这次已有的回执，做过的不再做一遍。
    def hand_round_back(self, run_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE agent_attempts SET metadata_json=json_set(metadata_json,'$.round_handed_back',json('true')) "
                         "WHERE attempt_id IN (SELECT current_attempt_id FROM agent_runs WHERE run_id=?)", (run_id,))

    # LLM: RuntimeDB 换代修复仅信 current 指针，按原 UNKNOWN/DIRTY 路径清理非 current；无候选先只读返回，不能用年龄或模型文字授予执行权。
    # This upgrade repair trusts only the current_attempt pointer, never PID age or model
    # prose. A non-current pending/running row has no execution authority and must use the same
    # UNKNOWN/DIRTY cleanup as live takeover. Owner supervision calls this as an idempotent no-op;
    # precheck read-only first so steady-state ticks do not acquire BEGIN IMMEDIATE or scan full tables.
    # 函数用途: 清理旧版本遗留的非 current 幽灵运行轮，无候选时只读返回，避免空转写锁。
    def reconcile_superseded_attempts(self, *, now: float | None = None) -> list[str]:
        if not self._has_reconcilable_superseded_or_terminal_ops():
            return []
        current = time.time() if now is None else now
        reconciled: list[str] = []
        with self.transaction() as conn:
            runs = conn.execute(
                "SELECT DISTINCT ar.agent_run_id, ar.current_attempt_id, "
                "ar.current_attempt_generation, ar.task_run_id "
                "FROM agent_attempts aa INDEXED BY idx_agent_attempts_open_time CROSS JOIN agent_runs ar "
                "ON aa.agent_run_id = ar.agent_run_id "
                f"WHERE {open_attempt('aa.')} AND ar.current_attempt_id != '' "
                "AND aa.attempt_id != ar.current_attempt_id "
                "AND aa.status IN (?, 'running') AND aa.ended_at = 0",
                (ATTEMPT_STATUS_PENDING,),
            ).fetchall()
            for run in runs:
                reconciled.extend(
                    self._supersede_noncurrent_attempts_conn(
                        conn,
                        agent_run_id=str(run["agent_run_id"] or ""),
                        current_attempt_id=str(run["current_attempt_id"] or ""),
                        current_generation=int(
                            run["current_attempt_generation"] or 0
                        ),
                        task_run_id=str(run["task_run_id"] or ""),
                        now=current,
                        reason="stale_noncurrent_reconcile",
                    )
                )
            # LLM: 同一巡顺带清扫终态 attempt 下残留的未结工具操作（obsfix12 第 2 条）——
            #   这类孤儿不在上面的换代范围内（ended_at>0 已被排除），需要独立清扫。
            self._cleanup_terminal_attempt_operations_conn(conn, now=current)
        return reconciled

    # LLM: 只读探测是否存在非 current 的未结 attempt 或终态 attempt 下残留的未结工具操作；
    #   仅决定是否开启写事务，真实收敛仍在原 transaction 内复核并提交。
    # 函数用途: 在开启写锁前快速判断是否有待收口的旧运行轮或残留工具操作。
    def _has_reconcilable_superseded_or_terminal_ops(self) -> bool:
        terminal = sorted(_ATTEMPT_TERMINAL_STATUSES)
        placeholders = ",".join("?" for _ in terminal)
        with self._runtime_connection() as conn:
            stale_attempt = conn.execute(
                "SELECT 1 FROM agent_attempts aa INDEXED BY idx_agent_attempts_open_time CROSS JOIN agent_runs ar "
                "ON aa.agent_run_id = ar.agent_run_id "
                f"WHERE {open_attempt('aa.')} AND ar.current_attempt_id != '' "
                "AND aa.attempt_id != ar.current_attempt_id "
                "AND aa.status IN (?, 'running') AND aa.ended_at = 0 LIMIT 1",
                (ATTEMPT_STATUS_PENDING,),
            ).fetchone()
            if stale_attempt is not None:
                return True
            stale_op = conn.execute(
                "SELECT 1 FROM tool_operations op JOIN agent_attempts aa "
                "ON aa.attempt_id = op.attempt_id "
                f"WHERE (op.status = ? OR (op.status = ? AND op.handler_started_at > 0)) "
                f"AND aa.ended_at > 0 AND aa.status IN ({placeholders}) LIMIT 1",
                (OP_EXECUTING, OP_CLAIMED, *terminal),
            ).fetchone()
            return stale_op is not None

    # LLM: 终态 attempt 下残留的 CLAIMED/EXECUTING 操作没有任何回收路径：EXECUTING→UNKNOWN
    #   只在换代事务里发生，而执行器死亡（attempt 直接标 unknown）、孤儿回收与人工 /recover
    #   都不翻 op；find_orphaned_attempts 又只看非终态 attempt 的锁——生产有 11 条 EXECUTING
    #   从 9 月挂到现在。本清扫按 mark_operation_unknown 的语义只翻 op（保留 claim 元数据 +
    #   原因码）、每个操作一条审计事件；不动 attempt/run/锁（终态 attempt 的锁各自路径已处置）。
    #   幂等：只匹配未结状态，翻成 UNKNOWN 后不再匹配，重复巡检无副作用。
    #   obsfix12b 初审修正：未启动的 CLAIMED（handler_started_at=0）不翻——它没有副作用风险，
    #   是 _active_turn_operation_recovery_report 唯一可安全忽略的形态、也是
    #   _cancel_unstarted_tool_operations 的取消对象；清扫抢先翻 UNKNOWN 会把
    #   recover_recorded_active_turn_attempt 从 recovered 打成 blocked（operation_outcome_uncertain），
    #   卡死唯一的自动恢复出口。已启动的 CLAIMED（handler_started_at>0）与 EXECUTING 照翻。
    # 函数用途: 把终态执行轮下残留的未结工具操作翻成 UNKNOWN 并留下审计事件。
    def _cleanup_terminal_attempt_operations_conn(
        self, conn: sqlite3.Connection, *, now: float
    ) -> list[str]:
        terminal = sorted(_ATTEMPT_TERMINAL_STATUSES)
        placeholders = ",".join("?" for _ in terminal)
        rows = conn.execute(
            "SELECT op.operation_id, op.attempt_id, op.status, op.outcome_json, "
            "aa.agent_run_id, aa.status AS attempt_status "
            "FROM tool_operations op JOIN agent_attempts aa "
            "ON aa.attempt_id = op.attempt_id "
            f"WHERE aa.ended_at > 0 AND aa.status IN ({placeholders}) "
            "AND (op.status = ? OR (op.status = ? AND op.handler_started_at > 0))",
            (*terminal, OP_EXECUTING, OP_CLAIMED),
        ).fetchall()
        return [
            str(row["operation_id"])
            for row in rows
            if self._cleanup_one_terminal_attempt_operation_conn(conn, row, now=now)
        ]

    # LLM: 单条清扫保持与 mark_operation_unknown 同语义：保留 claim 元数据，只并入
    #   reason/unknown_reason 两个键；CAS 只匹配未结状态，已 settle/已翻过时安全返回 False。
    # 函数用途: 翻一条终态 attempt 残留操作为 UNKNOWN 并写审计事件；返回本次是否真的翻转。
    def _cleanup_one_terminal_attempt_operation_conn(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, now: float
    ) -> bool:
        reason = "terminal_attempt_op_cleanup"
        updated = conn.execute(
            "UPDATE tool_operations SET status = ?, outcome_json = ?, updated_at = ? "
            "WHERE operation_id = ? AND status IN (?, ?)",
            (OP_UNKNOWN, _unknown_operation_outcome(row["outcome_json"], reason), now,
             str(row["operation_id"]), OP_CLAIMED, OP_EXECUTING),
        ).rowcount
        if updated != 1:
            return False
        self._append_event_conn(
            conn,
            event_type="tool_operation.terminal_attempt_cleanup",
            attempt_id=str(row["attempt_id"]),
            agent_run_id=str(row["agent_run_id"]),
            payload={
                "operation_id": str(row["operation_id"]),
                "previous_status": str(row["status"]),
                "status": OP_UNKNOWN,
                "reason": reason,
                "attempt_status": str(row["attempt_status"]),
            },
        )
        return True

    # LLM: RuntimeDB 沿 AgentRun→TaskRun 查权威 task_id；不存在返回空，不从文件投影或模型输出回填 runner 身份。
    # 函数用途: 将 runner 的 run_id 关联到所属任务，供身份绑定使用。
    def task_id_for_run_id(self, run_id: str) -> str:
        """授权门同款 JOIN：run_id → 权威链 task_id（runner 身份回填用）。"""
        with self._read_leaf() as conn:
            row = conn.execute(
                """
                SELECT tr.task_id
                FROM agent_runs ar
                JOIN task_runs tr ON tr.task_run_id = ar.task_run_id
                WHERE ar.run_id = ?
                """,
                (run_id,),
            ).fetchone()
        return str(row["task_id"]) if row is not None else ""

    # LLM: RuntimeDB 仅列准确 TaskRun 下的全部 AgentRun；排序不等于 current 或终态优先，调用方独立核树状态。
    # 函数用途: 按创建顺序读取一次执行的代理节点集合。
    def agent_runs_for_task_run(self, task_run_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_runs WHERE task_run_id = ? ORDER BY created_at",
                (task_run_id,),
            ).fetchall()
        return list(rows)

    # LLM: RuntimeDB 按任务链读取最新 main 根节点以复用原树，不按 Gateway/后台 run_id 拼第二棵树；返回值仍须通过 current/锁门。
    # 函数用途: 找出某个任务所属的主代理根节点，供续跑及终态核对。
    def main_agent_run_for_task(self, task_id: str) -> sqlite3.Row | None:
        """task 的 role='main' root AgentRun（终态/锁过滤的权威锚点）。

        tasks → task_runs → agent_runs（role='main' 且 parent 空 = 主链根），
        取最新一条。R1-03 补漏：主代理续跑身份（bg-main-thread-{thread}）与
        gateway 请求身份（req_{id}）不同，按 run_id 查不到对方登记——回退
        按 task 查主链 run，续跑必须复用原 run（create_attempt 轮换
        generation），禁止同一 task 分裂第二棵 run 树（真机实证：unfinished
        任务续跑分裂出 taskrun 双份，挂载闸被绕过）。无权威记录 → None。
        """
        with self._read_leaf() as conn:
            return self._main_agent_run_for_task_conn(conn, task_id)

    @staticmethod
    def _main_agent_run_for_task_conn(conn, task_id: str) -> sqlite3.Row | None:
        # 一元 + 让 parent 空值只作过滤：根 run 占多数，走 parent 索引会扫全表。
        return conn.execute(
            "SELECT ar.* FROM agent_runs ar "
            "JOIN task_runs tr ON tr.task_run_id = ar.task_run_id "
            "JOIN tasks t ON t.task_id = tr.task_id "
            "WHERE t.task_id = ? AND ar.role = 'main' AND +ar.parent_agent_run_id = '' "
            "ORDER BY ar.created_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()

    # LLM: 后台调度只能读取此结构化投影决定“保留事件但不自动挂载”；最终执行权
    # 仍由 create_attempt 的同源事务闸裁决，不能把本方法当作执行许可。
    # 函数用途: 查询原恢复事实；健康任务保留旧None接口，版本变化即拒绝旧发现结果。
    def main_agent_recovery_block_for_task(self, task_id: str, *, expected_revision=None) -> dict | None:
        eligibility = self.recovery_eligibility_for_task(task_id, expected_revision=expected_revision)
        return None if eligibility["eligible"] else eligibility

    # LLM: 发现与领取共用同连接投影；版本只取原身份/状态/事件引用，不读取notice或reason正文。
    # 函数用途: 返回任务恢复资格的完整只读映射，不创建执行权。
    def recovery_eligibility_for_task(self, task_id: str, *, expected_revision=None) -> dict:
        with self._runtime_connection() as conn:
            return self._recovery_eligibility_conn(conn, task_id, expected_revision=expected_revision)

    # LLM: 与claim原写入共持RuntimeDB短事务，阻止发现后恢复事实换代；锁不跨模型或心跳。
    # 函数用途: 在领取原租约前复核来源版本，离开窗口即释放数据库事务。
    @contextmanager
    def recovery_claim_scope(self, task_id: str, *, expected_revision=None):
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield self._recovery_eligibility_conn(conn, task_id, expected_revision=expected_revision)

    # LLM: 只读取准确task树，不能把同owner另一个待交接任务扩散成owner级阻塞。
    # 函数用途: 在调用方已有连接内计算同一份恢复事实和稳定版本。
    def _recovery_eligibility_conn(self, conn, task_id, *, expected_revision=None):
        task_id = str(task_id or "")
        # 规划线程每拍对每条阻断唤醒调用；一元 + 保证经 task_runs(task_id) 定位，不扫 parent 空值索引。
        row = conn.execute(
            "SELECT ar.agent_run_id, ar.status AS run_status, ar.current_attempt_id, "
            "aa.status AS attempt_status, t.thread_id, ar.task_run_id "
            "FROM agent_runs ar JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
            "JOIN tasks t ON t.task_id=tr.task_id "
            "LEFT JOIN agent_attempts aa ON aa.attempt_id=ar.current_attempt_id "
            "WHERE t.task_id=? AND ar.role='main' AND +ar.parent_agent_run_id='' "
            "ORDER BY ar.created_at DESC LIMIT 1", (task_id,),
        ).fetchone()
        facts = dict(row) if row is not None else {}
        events = self._foreground_recovery_events_conn(conn, task_id=task_id)
        raw_pending = [event for event in events if not event["delivered_event_id"]]
        pending = []
        for event in raw_pending:
            ev_attempt_id = str(event["attempt_id"] or "")
            ev_thread_id = str(event["thread_id"] or facts.get("thread_id") or "")
            # 两个条件分别走任务主键和线程索引，再按运行号核对较新的终态。
            newer_terminal = conn.execute(
                "SELECT at.attempt_id FROM tasks t "
                "CROSS JOIN task_runs tr ON tr.task_id=t.task_id "
                "CROSS JOIN agent_runs ar ON ar.task_run_id=tr.task_run_id "
                "CROSS JOIN agent_attempts at ON at.agent_run_id=ar.agent_run_id "
                "WHERE (t.task_id=? OR t.thread_id=?) "
                "AND ar.role='main' "
                "AND at.started_at > (SELECT COALESCE(e_at.started_at, 0) FROM agent_attempts e_at WHERE e_at.attempt_id=?) "
                "AND at.status IN ('completed', 'failed', 'cancelled', 'done') "
                "ORDER BY at.started_at DESC LIMIT 1",
                (task_id, ev_thread_id, ev_attempt_id),
            ).fetchone()
            if newer_terminal is not None:
                newer_attempt_id = newer_terminal["attempt_id"]
                unsettled_ops = conn.execute(
                    "SELECT 1 FROM tool_operations WHERE attempt_id=? AND (status IN ('executing', 'unknown') "
                    "OR (status='claimed' AND handler_started_at > 0)) LIMIT 1",
                    (newer_attempt_id,),
                ).fetchone()
                if unsettled_ops is None:
                    continue
            pending.append(event)
        reason = _main_agent_recovery_reason(facts.get("run_status", ""), facts.get("attempt_status", ""))
        if not reason and pending:
            reason = "foreground_recovery_handoff_pending"
        source_revision = hashlib.sha256(json.dumps([facts, [
            (event["event_id"], event["delivered_event_id"]) for event in events
        ]], sort_keys=True).encode()).hexdigest()
        if expected_revision is not None and expected_revision != source_revision:
            reason = "source_revision_changed"
        return {
            "schema_version": "main-agent-recovery-block.v1",
            "reason": reason,
            "reason_code": reason or "recovery_eligible",
            "eligible": not bool(reason),
            "source_revision": source_revision,
            "next_check_at": None,
            "handoff_ref": self._foreground_handoff_ref(pending, facts.get("thread_id", "")) if pending else None,
            "task_id": task_id,
            "agent_run_id": str(facts.get("agent_run_id") or ""),
            "attempt_id": str(facts.get("current_attempt_id") or ""),
            "run_status": str(facts.get("run_status") or ""),
            "attempt_status": str(facts.get("attempt_status") or ""),
        }

    # LLM: 原恢复事件与交接确认是权威；旧无ref确认显式按同attempt且在恢复之后适配，不能匹配提示正文。
    # 函数用途: 读取指定任务或执行轮的原恢复事件及准确确认引用。
    def _foreground_recovery_events_conn(self, conn, *, task_id=None, attempt_ids=()):
        if task_id is not None:
            # 事件类型相同的历史可能很多。先按任务找到运行号，再用类型与运行号一起查。
            source = (
                "FROM task_runs tr CROSS JOIN tasks t ON t.task_id=tr.task_id "
                "CROSS JOIN agent_runs ar ON ar.task_run_id=tr.task_run_id "
                "CROSS JOIN runtime_events e ON e.agent_run_id=ar.agent_run_id "
            )
            where, values = "tr.task_id=?", [task_id]
        elif attempt_ids:
            source = (
                "FROM runtime_events e INDEXED BY idx_runtime_events_attempt "
                "CROSS JOIN agent_runs ar ON ar.agent_run_id=e.agent_run_id "
                "CROSS JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                "CROSS JOIN tasks t ON t.task_id=tr.task_id "
            )
            where, values = "e.attempt_id IN (" + ",".join("?" for _ in attempt_ids) + ")", list(attempt_ids)
        else:
            return []
        return conn.execute(
            "SELECT e.event_id,e.attempt_id,e.agent_run_id,t.thread_id, "
            "(SELECT d.event_id FROM runtime_events d WHERE d.attempt_id=e.attempt_id "
            "AND d.event_type='foreground_recovery_notice_delivered' AND d.rowid>e.rowid "
            "AND (json_extract(d.payload_json,'$.recovery_event_id')=e.event_id "
            "OR json_type(d.payload_json,'$.handoff_ref') IS NULL) ORDER BY d.rowid DESC LIMIT 1) AS delivered_event_id "
            + source + f"WHERE e.event_type='attempt_recovered' AND {rare_event('e.')} "
            "AND json_extract(e.payload_json,'$.operator')='foreground-user-turn' AND " + where + " ORDER BY e.rowid", values,
        ).fetchall()

    # LLM: ref绑定原事件集合、线程及结构化版本；不含自然语言内容、不签发独立权限。
    def main_agent_run_stop_fenced(self, task_id: str) -> bool:
        """返回任务主代理根节点的当前执行轮是否已挂起停止围栏。"""
        row = self.main_agent_run_for_task(task_id)
        attempt_id = str(row["current_attempt_id"] or "") if row is not None else ""
        if not attempt_id:
            return False
        with self._runtime_connection() as conn:
            try:
                require_unfenced_attempt(conn, attempt_id)
            except RuntimeStopFenced:
                return True
        return False

    def is_uninterrupted_background_continuation(
        self,
        agent_run_id: str,
        frozen_attempt_ids: set[str] | tuple[str, ...] | list[str],
        current_attempt_id: str,
    ) -> bool:
        """O(1) 核验从冻结代次到当前代次之间是否存在显式用户接管（仅允许连续后台续跑链）。"""
        frozen_list = [str(item) for item in frozen_attempt_ids if item]
        if not agent_run_id or not current_attempt_id or not frozen_list:
            return False
        with self._runtime_connection() as conn:
            placeholders = ",".join("?" for _ in frozen_list)
            frozen_row = conn.execute(
                f"SELECT MAX(attempt_generation) AS max_gen FROM agent_attempts "
                f"WHERE agent_run_id = ? AND attempt_id IN ({placeholders})",
                (agent_run_id, *frozen_list),
            ).fetchone()
            current_row = conn.execute(
                "SELECT attempt_generation, metadata_json FROM agent_attempts "
                "WHERE agent_run_id = ? AND attempt_id = ?",
                (agent_run_id, current_attempt_id),
            ).fetchone()
            if frozen_row is None or frozen_row["max_gen"] is None or current_row is None:
                return False
            frozen_gen = int(frozen_row["max_gen"])
            current_gen = int(current_row["attempt_generation"])
            if current_gen <= frozen_gen:
                return False
            meta = _json_object(current_row["metadata_json"])
            source = meta.get("invocation_source")
            if not isinstance(source, str) or source not in BACKGROUND_INVOCATION_SOURCES:
                return False
            takeover_gen = meta.get("takeover_generation")
            if type(takeover_gen) is int and takeover_gen > 0:
                return takeover_gen <= frozen_gen
            bg_sources = sorted(BACKGROUND_INVOCATION_SOURCES)
            bg_placeholders = ",".join("?" for _ in bg_sources)
            intervened = conn.execute(
                f"SELECT 1 FROM agent_attempts "
                f"WHERE agent_run_id = ? AND attempt_generation > ? AND attempt_generation <= ? "
                f"AND COALESCE(json_extract(metadata_json, '$.invocation_source'), '') NOT IN ({bg_placeholders}) "
                f"LIMIT 1",
                (agent_run_id, frozen_gen, current_gen, *bg_sources),
            ).fetchone()
            return intervened is None

    # 函数用途: 为前台接手边界构造可跨Compact传递的恢复交接引用。
    @staticmethod
    def _foreground_handoff_ref(events, thread_id):
        references = [(event["attempt_id"], event["event_id"]) for event in events]
        return {"schema_version": "foreground-recovery-handoff.v1", "thread_id": thread_id,
                "attempt_ids": sorted({item[0] for item in references}),
                "event_ids": [item[1] for item in references],
                "source_revision": hashlib.sha256(json.dumps(references).encode()).hexdigest()}

    # LLM: 仅原前台已核principal后调用；每个attempt仍须属于准确线程且已有恢复事件。
    # 函数用途: 从原事件构造交接引用，失败关闭而非用notice补造。
    def foreground_recovery_handoff_ref(self, thread_id, attempt_ids):
        with self._runtime_connection() as conn:
            events = self._foreground_recovery_events_conn(conn, attempt_ids=attempt_ids)
        if (not events or {event["attempt_id"] for event in events} != set(attempt_ids)
                or any(event["thread_id"] != thread_id for event in events)):
            return None
        return self._foreground_handoff_ref(events, thread_id)

    # LLM: carried参数必须是原事件的精确引用；改写/删除展示文案不改变准入。
    # 函数用途: 在接续边界复核交接引用，不能以任意attempt列表绕过恢复阻塞。
    def foreground_recovery_handoff_valid(self, ref, *, thread_id, attempt_ids):
        if not isinstance(ref, dict) or not set(attempt_ids).issubset(ref.get("attempt_ids", ())):
            return False
        return ref == self.foreground_recovery_handoff_ref(thread_id, ref.get("attempt_ids", ()))

    # LLM: 成功交给模型才追加原恢复事件的确认，不改旧操作结论；同一ref重复确认幂等。
    # 函数用途: 在原事务写回准确交接结果，过期或跨线程引用拒绝落账。
    def acknowledge_foreground_recovery_handoff(self, ref, *, delivered_by_attempt_id=""):
        if not isinstance(ref, dict):
            return False
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            events = self._foreground_recovery_events_conn(conn, attempt_ids=ref.get("attempt_ids", ()))
            if (not events or any(event["thread_id"] != ref.get("thread_id") for event in events)
                    or ref != self._foreground_handoff_ref(events, ref.get("thread_id"))):
                return False
            for event in events:
                if not event["delivered_event_id"]:
                    self._append_event_conn(conn, event_type="foreground_recovery_notice_delivered",
                        attempt_id=event["attempt_id"], agent_run_id=event["agent_run_id"],
                        payload={"handoff_ref": ref, "recovery_event_id": event["event_id"],
                                 "delivered_by_attempt_id": delivered_by_attempt_id})
        return True

    # LLM: RuntimeDB 子代理孤儿恢复在启动前读取本阻塞投影，最终仍以 create_attempt 事务为权威；已知 unknown 不得报告复活或占 runner 槽。
    # Subagent orphan recovery must consult this projection before it
    # schedules a replacement worker. The transactional create_attempt gate
    # remains the final authority; this read-side check prevents known-invalid
    # starts from being reported as revived or consuming a runner slot.
    # 函数用途: 按子代理 run_id 查询 unknown 权威状态，供自动孤儿恢复在启动前停手。
    def agent_run_recovery_block_for_run_id(self, run_id: str) -> dict[str, str] | None:
        with self._runtime_connection() as conn:
            row = conn.execute(
                "SELECT ar.agent_run_id, ar.status AS run_status, "
                "ar.current_attempt_id, aa.status AS attempt_status "
                "FROM agent_runs ar "
                "LEFT JOIN agent_attempts aa ON aa.attempt_id = ar.current_attempt_id "
                "WHERE ar.run_id = ? LIMIT 1",
                (str(run_id or ""),),
            ).fetchone()
        if row is None:
            return None
        reason = _main_agent_recovery_reason(
            str(row["run_status"] or ""),
            str(row["attempt_status"] or ""),
        )
        if not reason:
            return None
        return {
            "schema_version": "agent-run-recovery-block.v1",
            "reason": reason,
            "run_id": str(run_id or ""),
            "agent_run_id": str(row["agent_run_id"] or ""),
            "attempt_id": str(row["current_attempt_id"] or ""),
            "run_status": str(row["run_status"] or ""),
            "attempt_status": str(row["attempt_status"] or ""),
        }

    # ---------------------------------------------------------- AgentAttempt
    # LLM: RuntimeDB 委派子节点先登记 pending；激活须复用准确 current 代次，在同事务安装执行锁、替换真实 runner 身份并追加事件。
    # 函数用途: 在同一事务里把已登记但未启动的子代理 attempt 激活为真实运行态。
    def _activate_pending_attempt_conn(
        self,
        conn: sqlite3.Connection,
        *,
        run: sqlite3.Row,
        attempt: sqlite3.Row,
        now: float,
        scope: str,
    ) -> sqlite3.Row:
        attempt_id = str(attempt["attempt_id"] or "")
        agent_run_id = str(attempt["agent_run_id"] or "")
        generation = int(attempt["attempt_generation"] or 0)
        lock = conn.execute(
            "SELECT * FROM resource_locks WHERE canonical_scope = ?", (scope,)
        ).fetchone()
        if lock is not None:
            raise RuntimeConflictError(
                f"pending attempt 已存在执行权锁，拒绝重复启动: {scope}"
            )
        metadata = _runner_identity_metadata(attempt_id=attempt_id)
        prior_meta = _json_object(attempt["metadata_json"])
        source = prior_meta.get("invocation_source")
        if isinstance(source, str) and source:
            metadata["invocation_source"] = source
        takeover_gen = prior_meta.get("takeover_generation")
        if type(takeover_gen) is int and takeover_gen > 0:
            metadata["takeover_generation"] = takeover_gen
        else:
            metadata["takeover_generation"] = generation
        metadata_json = json.dumps(metadata, ensure_ascii=False)
        updated_attempt = conn.execute(
            "UPDATE agent_attempts SET status = 'running', started_at = ?, metadata_json = ? "
            "WHERE attempt_id = ? AND agent_run_id = ? AND status = ? AND ended_at = 0",
            (
                now,
                metadata_json,
                attempt_id,
                agent_run_id,
                ATTEMPT_STATUS_PENDING,
            ),
        ).rowcount
        if updated_attempt != 1:
            raise RuntimeConflictError(
                f"pending attempt 激活 CAS 失败: {agent_run_id} generation {generation}"
            )
        updated_run = conn.execute(
            "UPDATE agent_runs SET status = 'created', updated_at = ? "
            "WHERE agent_run_id = ? AND current_attempt_id = ? "
            "AND current_attempt_generation = ? AND status IN ('', 'created')",
            (now, agent_run_id, attempt_id, generation),
        ).rowcount
        if updated_run != 1:
            raise RuntimeConflictError(
                f"pending AgentRun 激活 CAS 失败: {agent_run_id} generation {generation}"
            )
        conn.execute(
            """
            INSERT INTO resource_locks(lock_id, canonical_scope, holder_instance,
                                       pid, start_token, attempt_id,
                                       attempt_generation, workspace_epoch,
                                       tool_operation_generation, lease_expires_at,
                                       created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                scope,
                self.instance_id,
                os.getpid(),
                self._start_token(),
                attempt_id,
                generation,
                int(run["workspace_epoch"] or 1),
                now + EXEC_LOCK_LEASE_SECONDS,
                now,
                now,
            ),
        )
        # 两个事件各记各的列：attempt 事件记 agent_attempts 列（pending → running），run 事件记 agent_runs 列（→ created）。
        for event_type, previous_status, status in (
            ("agent_attempt.started", ATTEMPT_STATUS_PENDING, "running"),
            ("agent_run.started", str(run["status"] or ""), "created"),
        ):
            self._append_event_conn(
                conn,
                event_type=event_type,
                attempt_id=attempt_id,
                agent_run_id=agent_run_id,
                task_run_id=str(run["task_run_id"] or ""),
                payload={
                    "previous_status": previous_status,
                    "status": status,
                    "attempt_generation": generation,
                },
            )
        row = conn.execute(
            "SELECT * FROM agent_attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        assert row is not None
        return row

    # LLM: current pointer 仍是唯一执行代次权威；正常续轮、活动接管和升级调和共用本事务。
    # 只将未确认资源保守置 DIRTY，保留 STABLE 和既有 DIRTY 证据；同步检查换代与 mutation 回归。
    # 函数用途: 收口被替代的旧执行轮并释放其锁；已确认资源保持可用，未完成副作用继续阻断。
    def _supersede_noncurrent_attempts_conn(
        self,
        conn: sqlite3.Connection,
        *,
        agent_run_id: str,
        current_attempt_id: str,
        current_generation: int,
        task_run_id: str,
        now: float,
        reason: str,
        extra_cleanup_attempt_ids: tuple[str, ...] = (),
    ) -> list[str]:
        stale_attempts = conn.execute(
            "SELECT attempt_id, attempt_generation, status FROM agent_attempts "
            "WHERE agent_run_id = ? AND attempt_id != ? "
            "AND status IN (?, 'running') AND ended_at = 0 "
            "ORDER BY attempt_generation ASC",
            (agent_run_id, current_attempt_id, ATTEMPT_STATUS_PENDING),
        ).fetchall()
        superseded_ids: list[str] = []
        for stale_attempt in stale_attempts:
            stale_attempt_id = str(stale_attempt["attempt_id"] or "")
            updated_stale = conn.execute(
                "UPDATE agent_attempts SET status = 'cancelled', ended_at = ? "
                "WHERE attempt_id = ? AND status IN (?, 'running') AND ended_at = 0",
                (now, stale_attempt_id, ATTEMPT_STATUS_PENDING),
            ).rowcount
            if updated_stale != 1:
                raise RuntimeConflictError(
                    f"旧 attempt 收口 CAS 失败: {stale_attempt_id}"
                )
            superseded_ids.append(stale_attempt_id)
            self._append_event_conn(
                conn,
                event_type="agent_attempt.superseded",
                attempt_id=stale_attempt_id,
                agent_run_id=agent_run_id,
                task_run_id=task_run_id,
                payload={
                    "previous_status": str(stale_attempt["status"] or ""),
                    "status": "cancelled",
                    "reason": reason,
                    "superseded_by_attempt_id": current_attempt_id,
                    "superseded_by_generation": current_generation,
                },
            )

        cleanup_ids = list(superseded_ids)
        for extra_attempt_id in extra_cleanup_attempt_ids:
            normalized = str(extra_attempt_id or "").strip()
            if normalized and normalized not in cleanup_ids:
                cleanup_ids.append(normalized)
        for cleanup_attempt_id in cleanup_ids:
            _mark_unsettled_attempt_operations_unknown(conn, cleanup_attempt_id, reason=reason, now=now)
            # 非 current attempt 已永久失去执行权；UNKNOWN 是结果不可知终态，旧锁必须释放。
            conn.execute(
                "DELETE FROM resource_locks WHERE attempt_id = ?",
                (cleanup_attempt_id,),
            )
            _mark_unconfirmed_attempt_mutations_dirty(conn, cleanup_attempt_id, reason=reason, now=now)
        return superseded_ids

    # LLM: 复用调用方写事务，仅处理 quiescent attempt；不释放 exec 锁，不触碰 UNKNOWN hard stop。
    # 函数用途: 保留原副作用元数据，把未结工具置 UNKNOWN、资源置 DIRTY，并记录实际释放的工具锁。
    def _release_terminal_attempt_resources_conn(
        self, conn, attempt_id: str, *, reason: str, now: float,
    ) -> tuple[list[str], list[str]]:
        row = conn.execute('SELECT status, agent_run_id FROM agent_attempts WHERE attempt_id = ?',
            (attempt_id,)).fetchone()
        if row is None or str(row['status'] or '') not in _QUIESCENT_ATTEMPT_STATUSES:
            return [], []
        operations = _mark_unsettled_attempt_operations_unknown(conn, attempt_id, reason=reason, now=now)
        locks = conn.execute('SELECT lock_id FROM resource_locks WHERE attempt_id = ? '
            'AND substr(canonical_scope, 1, ?) != ?',
            (attempt_id, len(EXEC_LOCK_SCOPE_PREFIX), EXEC_LOCK_SCOPE_PREFIX)).fetchall()
        conn.execute('DELETE FROM resource_locks WHERE attempt_id = ? AND substr(canonical_scope, 1, ?) != ?',
            (attempt_id, len(EXEC_LOCK_SCOPE_PREFIX), EXEC_LOCK_SCOPE_PREFIX))
        _mark_unconfirmed_attempt_mutations_dirty(conn, attempt_id, reason=reason, now=now)
        operation_ids = [str(operation['operation_id']) for operation in operations]
        lock_ids = [str(lock['lock_id']) for lock in locks]
        if operation_ids or lock_ids:
            self._append_event_conn(conn, event_type='agent_attempt.terminal_resources_released',
                attempt_id=attempt_id, agent_run_id=str(row['agent_run_id']),
                payload={'operation_ids': operation_ids, 'lock_ids': lock_ids, 'reason': reason})
        return operation_ids, lock_ids

    # LLM: 调用者须已等真实 worker 退出；终态与资源清理只在一个 BEGIN IMMEDIATE 连接内判定和提交。
    # 函数用途: 撤权中断交回后释放工具锁，保留原操作事实并幂等追加清理事件。
    def release_terminal_attempt_operations(
        self, attempt_id: str, *, reason: str, now: float | None = None,
    ) -> list[str]:
        current = time.time() if now is None else float(now)
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            operation_ids, _ = self._release_terminal_attempt_resources_conn(conn, attempt_id, reason=reason, now=current)
        return operation_ids

    # LLM: RuntimeDB 显式外部输入仅能为既有非终态代理预留 pending；此处写账不启动，生命周期与 owner 准入仍由外层核验，唯一激活在 create_attempt。
    # An explicit external input may reserve the next turn for one existing
    # nonterminal logical agent while no runner owns execution. This method only
    # creates/reuses a pending attempt; create_attempt(reuse_pending=True) remains
    # the sole activation edge that acquires the execution lock. Callers must
    # still enforce task lifecycle, owner authorization, and terminal read-only
    # rules before using this repository primitive.
    # expected_current_attempt_id/pending_attempt_id 成对固定外层已经锁定的旧、新轮；事务不得换领后来 current。
    # 函数用途: 给暂时空闲或等待孩子的同一个代理预留下一执行轮；这里只排队，不启动模型或工具。
    def queue_pending_attempt(
        self,
        agent_run_id: str,
        *,
        source: str = "external_input",
        expected_current_attempt_id: str | None = None,
        pending_attempt_id: str | None = None,
        reuse_only: str | None = None,
    ) -> sqlite3.Row:
        """Create or reuse one unstarted current attempt for an explicit wake."""

        now = time.time()
        normalized_source = str(source or "external_input").strip() or "external_input"
        exact = expected_current_attempt_id is not None or pending_attempt_id is not None
        if exact and (
            not str(expected_current_attempt_id or "").strip()
            or not str(pending_attempt_id or "").strip()
            or expected_current_attempt_id == pending_attempt_id
        ):
            raise ValueError("准确预留必须同时提供不同的原轮和新轮身份")
        scope = exec_lock_scope(agent_run_id)
        with self.transaction() as conn:
            # Reserve the writer before reading current_generation. Two TUI/Web
            # submissions may target the same idle child concurrently; the
            # second caller must observe and reuse the first pending row rather
            # than race the UNIQUE(agent_run_id, generation) constraint.
            conn.execute("BEGIN IMMEDIATE")
            run, current = self._load_pending_attempt_source_conn(
                conn,
                agent_run_id,
            )
            if reuse_only is not None and (exact or not reuse_only or current["attempt_id"] != reuse_only
                                           or current["status"] != ATTEMPT_STATUS_PENDING or current["ended_at"] != 0):
                raise RuntimeConflictError("原预留不再等待启动，不能接纳其它执行轮")
            metadata = _json_object(run["pending_metadata"])
            if metadata.get("planning_outcome") == NEVER_STARTED:
                raise RuntimeConflictError("父回合已结束，原子代理未启动即已取消")
            if current["status"] in {ATTEMPT_STATUS_PENDING, "running"}:
                require_unfenced_attempt(conn, current["attempt_id"])
            if exact and str(current["attempt_id"]) != expected_current_attempt_id:
                raise RuntimeConflictError("预留原轮已变化，不能复用后来的 current")
            reusable = self._validate_pending_attempt_transition_conn(
                conn,
                run=run,
                current=current,
                agent_run_id=agent_run_id,
                scope=scope,
                source=normalized_source,
            )
            if reusable is not None:
                if exact:
                    raise RuntimeConflictError("准确后继预留不能替换或复用尚未启动的原轮")
                # 初始 pending 本身不是启动；首次接纳（含准确复用和插话）必须先不可逆地消费凭证。
                if "planning_origin" in metadata:
                    del metadata["planning_origin"]
                    conn.execute("UPDATE agent_attempts SET metadata_json=? WHERE attempt_id=?",
                                 (json.dumps(metadata, ensure_ascii=False), current["attempt_id"]))
                return reusable
            queued = self._insert_pending_attempt_conn(
                conn,
                run=run,
                current=current,
                agent_run_id=agent_run_id,
                source=normalized_source,
                now=now,
                attempt_id=pending_attempt_id or new_id("attempt_id"),
            )
        note_orphan_change(self.db_path.parent)
        return queued

    # LLM: RuntimeDB 排队写事务必须一起读取 run 指针及其准确 attempt；缺失是损坏/冲突，不得视作空闲代理。
    # 函数用途: 在排队事务中读取同一 AgentRun 的 current pointer 和执行轮。
    def _load_pending_attempt_source_conn(
        self,
        conn: sqlite3.Connection,
        agent_run_id: str,
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        run = conn.execute(
            "SELECT current_attempt_generation, current_attempt_id, "
            "status, task_run_id, workspace_epoch, "
            "(SELECT metadata_json FROM agent_attempts WHERE attempt_id=current_attempt_id) AS pending_metadata "
            "FROM agent_runs "
            "WHERE agent_run_id = ?",
            (agent_run_id,),
        ).fetchone()
        if run is None:
            raise KeyError(f"agent_run 不存在: {agent_run_id}")
        current_attempt_id = str(run["current_attempt_id"] or "")
        current = conn.execute(
            "SELECT attempt_id, agent_run_id, attempt_generation, status, ended_at "
            "FROM agent_attempts WHERE attempt_id = ? AND agent_run_id = ?",
            (current_attempt_id, agent_run_id),
        ).fetchone()
        if current is None:
            raise RuntimeConflictError(
                f"current attempt 缺失，拒绝排队新轮次: {agent_run_id}"
            )
        return run, current

    # LLM: RuntimeDB 仅复用未启动 current pending；running、unknown、其它非终态及仍持锁的前轮必须在插入代次前拒绝。
    # 函数用途: 校验旧执行轮是否允许续接；已有 pending 直接复用，其它冲突明确拒绝。
    def _validate_pending_attempt_transition_conn(
        self,
        conn: sqlite3.Connection,
        *,
        run: sqlite3.Row,
        current: sqlite3.Row,
        agent_run_id: str,
        scope: str,
        source: str,
    ) -> sqlite3.Row | None:
        current_status = str(current["status"] or "").strip().lower()
        current_ended_at = float(current["ended_at"] or 0.0)
        if current_status == ATTEMPT_STATUS_PENDING and current_ended_at == 0:
            return current
        if current_status == "running" and current_ended_at == 0:
            raise RuntimeExecutionBusyError(
                f"current attempt 仍在运行，拒绝另排轮次: {agent_run_id}"
            )
        recovery_reason = _main_agent_recovery_reason(
            str(run["status"] or ""),
            current_status,
        )
        if recovery_reason:
            self._append_event_conn(
                conn,
                event_type="agent_attempt.queue_blocked",
                attempt_id=str(current["attempt_id"] or ""),
                agent_run_id=agent_run_id,
                task_run_id=str(run["task_run_id"] or ""),
                payload={"reason": recovery_reason, "source": source},
            )
            raise RuntimeConflictError(
                f"attempt 不可安全续接({recovery_reason})，拒绝排队: {agent_run_id}"
            )
        if current_status not in _ATTEMPT_TERMINAL_STATUSES:
            raise RuntimeConflictError(
                f"attempt 状态不可续接({current_status!r})，拒绝排队: {agent_run_id}"
            )
        lock = conn.execute(
            "SELECT attempt_id FROM resource_locks WHERE canonical_scope = ?",
            (scope,),
        ).fetchone()
        if lock is not None:
            raise RuntimeExecutionBusyError(
                f"执行权锁仍存在，拒绝排队新轮次: {scope}"
            )
        return None

    # LLM: RuntimeDB pending 插入与 current CAS 共用同一立即写事务；事件只描述已提交代次，不作为启动触发器。
    # attempt_id 由原统一生成器铸造，可在外层锁定新旧回合前分配；本事务才使其成为执行账事实。
    # 函数用途: 原子插入下一 pending attempt、切换 current pointer 并记录排队事件。
    def _insert_pending_attempt_conn(
        self,
        conn: sqlite3.Connection,
        *,
        run: sqlite3.Row,
        current: sqlite3.Row,
        agent_run_id: str,
        source: str,
        now: float,
        attempt_id: str,
    ) -> sqlite3.Row:
        current_attempt_id = str(current["attempt_id"] or "")
        current_status = str(current["status"] or "").strip().lower()
        previous_generation = int(run["current_attempt_generation"] or 0)
        generation = previous_generation + 1
        conn.execute(
            """
            INSERT INTO agent_attempts(attempt_id, agent_run_id, attempt_generation,
                                       status, started_at, metadata_json)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                attempt_id,
                agent_run_id,
                generation,
                ATTEMPT_STATUS_PENDING,
                now,
                json.dumps(
                    {
                        "lifecycle": ATTEMPT_STATUS_PENDING,
                        "source": source,
                        "takeover_generation": generation,
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        updated = conn.execute(
            """
            UPDATE agent_runs
            SET current_attempt_id = ?, current_attempt_generation = ?,
                status = 'created', updated_at = ?
            WHERE agent_run_id = ? AND current_attempt_id = ?
              AND current_attempt_generation = ? AND status = ?
            """,
            (
                attempt_id,
                generation,
                now,
                agent_run_id,
                current_attempt_id,
                previous_generation,
                str(run["status"] or ""),
            ),
        ).rowcount
        if updated != 1:
            raise RuntimeConflictError(
                f"pending attempt 排队 CAS 失败: {agent_run_id} "
                f"generation {previous_generation}->{generation}"
            )
        for event_type in ("agent_attempt.queued", "agent_run.queued"):
            self._append_event_conn(
                conn,
                event_type=event_type,
                attempt_id=attempt_id,
                agent_run_id=agent_run_id,
                task_run_id=str(run["task_run_id"] or ""),
                payload={
                    "previous_attempt_id": current_attempt_id,
                    "previous_status": current_status,
                    "status": ATTEMPT_STATUS_PENDING,
                    "attempt_generation": generation,
                    "source": source,
                },
            )
        self._reopen_task_run_for_attempt_conn(conn, run, agent_run_id, attempt_id, now)
        row = conn.execute(
            "SELECT * FROM agent_attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        assert row is not None
        return row

    # LLM: 创建 attempt 的事务闸与后台只读 recovery 投影必须共用
    # _main_agent_recovery_reason；只读 preflight 不能替代这里的最终 CAS。
    # 换代必须同时关闭所有非 current 的 active attempt，但不能把旧工具副作用
    # 猜成成功：未决工具仍转 UNKNOWN、未确认 mutation 仍转 DIRTY，已确认 STABLE 保留。
    # 合法恢复若复用已关闭 TaskRun，须在同一事务重开总账并留事件；不允许运行中的树仍展示旧 cancelled。
    # expected_pending_attempt_id 是宿主排队时冻结的身份；传入后只能激活该 pending，不能换领 current 或创建后继。
    # 函数用途: 原子取得执行权及阶段账、收掉旧运行态；准入拒绝不改变这些状态。
    def create_attempt(
        self,
        agent_run_id: str,
        *,
        reuse_pending: bool = False,
        reject_running: bool = False,
        expected_pending_attempt_id: str | None = None,
        authorized_failed_attempt_id: str | None = None,
        compact_predecessor_attempt_id: str = "",
        invocation_source: str = "",
        restart_predecessor: tuple[str, str] | None = None,
    ) -> sqlite3.Row:
        """单事务创建新 attempt + 原子取得执行权（R1-03 v5）。

        挂载闸（防线分层）：自喂循环（settle 置 done 后仍被每 cooldown 挂新
        running attempt，真机 agentrun-1786466638 被驱动 13 次实证）的根治在
        发现层——owner_wake_discovery 终态过滤（终态 run 一律不催，不调本函数）
        + 本函数执行权锁（活跃锁拒绝并发双挂载）。终态（done/failed/cancelled）
        挂载本身是合法显式调度：子代理 followup 打回重跑（capability grant/
        写授权后同 run 重挂）、policy due 周期轮换（run_id 稳定派生
        bg-main-{thread_id}，成功轮 settle done 后下次 due 仍同 run 重挂）、
        user-stop 恢复。任务级生命周期闸（子代理 _assert_runner_attempt_
        start_allowed / policy 只对 active 任务调度）才是「该不该重跑」的裁决
        者，run 级终态不拦截。未知状态（含历史 unfinished 遗留非法值）→
        fail-closed 拒绝 + status_conflict 诊断事件（不写 settled/completed）。
        '' 按 created 兼容映射（迁移红线）。

        执行权锁三态（scope=attempt-exec:{agent_run_id}，与 CAS 换代同事务）：
          - 缺失 → INSERT 锁（归属新 attempt）；
          - 本实例持有 → 换代（compact/账本续跑轮 = 同一 worker 续跑）；
          - 他人持有且进程存活 → RuntimeExecutionBusyError（并发双挂载恰一成功）；
          - PID/start token 确认持主死亡 → 立即接管（删旧锁建新锁）；
          - 无法确认持主死亡 → fail-closed 保留旧锁。
        锁释放四元组（scope+holder_instance+attempt_id+attempt_generation），
        settle 终态即释放；takeover/接管同事务删旧锁。

        CAS 换代（F.2/F.3）：0 行命中 = 并发冲突，fail-closed；旧 attempt
        的 ID/generation/执行证据不改写，但生命周期原子转 cancelled，追加
        agent_attempt.superseded 事件。历史版本遗留的其他非 current active
        attempt 也在同一事务收口，避免幽灵 RUNNING 累积。G4 takeover
        （G4-4）继续把旧 attempt 非终态 operation 统一转 UNKNOWN、未确认
        mutation 标 DIRTY，已确认 STABLE 和既有 DIRTY 证据保留；旧 worker
        即使还活着也由 current fence 拒绝，不能因资源稳定而继续执行。

        ``reuse_pending`` 只给真实 runner 启动路径使用：如果 current attempt
        仍是 pending，就原子激活 generation 1；``reject_running`` 同时阻止
        同一进程里的重复 dispatcher 偷偷轮换成 generation 2。
        """
        now = time.time()
        scope = exec_lock_scope(agent_run_id)
        with self._runtime_connection() as conn:
            if expected_pending_attempt_id is not None:
                if not expected_pending_attempt_id or not reuse_pending:
                    raise ValueError("精确激活必须提供非空 pending 身份并启用 reuse_pending")
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                "SELECT current_attempt_generation, current_attempt_id, "
                "status, task_run_id, workspace_epoch FROM agent_runs "
                "WHERE agent_run_id = ?",
                (agent_run_id,),
            ).fetchone()
            if run is None:
                raise KeyError(f"agent_run 不存在: {agent_run_id}")
            status = str(run["status"] or "")
            # 后台核实的授权只属于读取时的准确失败代次；若入事务前发生换代，旧许可不能复活它。
            if compact_predecessor_attempt_id:
                _require_background_compact_predecessor(conn, run, agent_run_id, compact_predecessor_attempt_id)
            elif status == "failed" and (authorized_failed_attempt_id is not None
                                         or invocation_source in BACKGROUND_INVOCATION_SOURCES):
                current_attempt = run["current_attempt_id"]
                exact_grant = bool(authorized_failed_attempt_id and current_attempt == authorized_failed_attempt_id)
                # 调度工具与宿主通知由其原入口准入；无需 Goal，仍须在本事务看见原代未停。
                host_admitted = authorized_failed_attempt_id is None and invocation_source != "background_main_agent"
                if not _failed_attempt_background_resumable(conn, current_attempt, require_origin=not (exact_grant or host_admitted)):
                    try:
                        require_unfenced_attempt(conn, current_attempt)
                    except RuntimeStopFenced as stopped:
                        raise BackgroundFailedRootAuthorityRequired(str(stopped)) from stopped
                    raise BackgroundFailedRootAuthorityRequired("前台执行已失败且没有当前代次的后台续作授权；请由用户新回合接手")
            latest_attempt = conn.execute(
                "SELECT attempt_id, agent_run_id, attempt_generation, status, ended_at, metadata_json "
                "FROM agent_attempts WHERE agent_run_id = ? "
                "ORDER BY attempt_generation DESC LIMIT 1",
                (agent_run_id,),
            ).fetchone()
            latest_attempt_status = (
                str(latest_attempt["status"] or "") if latest_attempt is not None else ""
            )
            if (latest_attempt_status == "cancelled"
                    and _json_object(latest_attempt["metadata_json"]).get("planning_outcome") == NEVER_STARTED):
                raise RuntimeConflictError("父回合已结束，原子代理未启动即已取消")
            if (latest_attempt is not None and latest_attempt["attempt_id"] == run["current_attempt_id"]
                    and (latest_attempt_status in {ATTEMPT_STATUS_PENDING, "running"}
                         or invocation_source in BACKGROUND_INVOCATION_SOURCES)):
                require_unfenced_attempt(conn, latest_attempt["attempt_id"])
            if invocation_source in BACKGROUND_INVOCATION_SOURCES and run["current_attempt_id"]:
                require_unfenced_attempt(conn, str(run["current_attempt_id"]))
            if expected_pending_attempt_id is not None and (
                latest_attempt is None
                or str(run["current_attempt_id"] or "") != expected_pending_attempt_id
                or str(latest_attempt["attempt_id"] or "") != expected_pending_attempt_id
                or latest_attempt_status != ATTEMPT_STATUS_PENDING
                or float(latest_attempt["ended_at"] or 0) != 0
            ):
                raise RuntimeConflictError("预留执行轮已失效，拒绝重新领取执行权")
            if (
                reuse_pending
                and latest_attempt is not None
                and str(latest_attempt["attempt_id"] or "")
                == str(run["current_attempt_id"] or "")
                and latest_attempt_status == ATTEMPT_STATUS_PENDING
                and float(latest_attempt["ended_at"] or 0) == 0
            ):
                activated = self._activate_pending_attempt_conn(
                    conn,
                    run=run,
                    attempt=latest_attempt,
                    now=now,
                    scope=scope,
                )
                self._reopen_task_run_for_attempt_conn(
                    conn,
                    run,
                    agent_run_id,
                    str(activated["attempt_id"] or ""),
                    now,
                )
                conn.commit()
                note_orphan_change(self.db_path.parent)
                return activated
            if (
                reject_running
                and latest_attempt is not None
                and str(latest_attempt["attempt_id"] or "")
                == str(run["current_attempt_id"] or "")
                and latest_attempt_status == "running"
                and float(latest_attempt["ended_at"] or 0) == 0
            ):
                raise RuntimeConflictError(
                    f"current attempt 仍在运行，拒绝重复启动: {agent_run_id}"
                )
            recovery_reason = _main_agent_recovery_reason(status, latest_attempt_status)
            # 终态（done/failed/cancelled）挂载放行：见 docstring 防线分层——
            # 自喂防护在发现层过滤 + 执行权锁，任务级生命周期闸裁决「该不该重跑」。
            # 合法状态 = 现役（''/created）+ 全部终态；其余（历史 unfinished 等
            # 非法值）→ fail-closed。
            if recovery_reason == "unknown_run_status":
                self._append_event_conn(
                    conn,
                    event_type="status_conflict",
                    attempt_id=str(run["current_attempt_id"] or ""),
                    agent_run_id=agent_run_id,
                    task_run_id=str(run["task_run_id"] or ""),
                    payload={"status": status, "action": "create_attempt_blocked",
                             "reason": "unknown_run_status"},
                )
                # 诊断事件先落库再拒绝：raise 会让 with 事务回滚，事件必须
                # 先行 commit（拒绝路径本身不产生其他写，回滚空事务无害）。
                conn.commit()
                raise RuntimeRecoveryRequiredError(
                    f"run 状态未知({status!r})，fail-closed 拒绝挂载: {agent_run_id}"
                )
            # 两处 unknown 闸都抛 RuntimeRecoveryRequiredError（RUN_RECOVERY_REQUIRED），
            # Gateway 据 error_code 提示用户 /recover；重试不会自行解除。
            # attempt 层 unknown 闸（2026-08-15 双席核对点3）：最新 attempt
            # 标 unknown（执行者死亡+结果未知）→ 自动挂载被拒——不能触发
            # 自动续跑；recover_attempt_unknown 人工核对后（→ recovered）
            # 才放行。锁保留在 _mark_attempt_unknown 时没有释放，即使此处
            # 误过闸，takeover 也不应发生——本闸是结构化第一道。
            if recovery_reason == "attempt_unknown_terminal":
                self._append_event_conn(
                    conn,
                    event_type="attempt_unknown_blocked",
                    attempt_id=str(latest_attempt["attempt_id"] or ""),
                    agent_run_id=agent_run_id,
                    task_run_id=str(run["task_run_id"] or ""),
                    payload={"status": ATTEMPT_STATUS_UNKNOWN,
                             "action": "create_attempt_blocked",
                             "reason": "attempt_unknown_terminal",
                             "hint": "执行者死亡且结果不可知, 自动拉起被拒; "
                                     "人工核对后 recover_attempt_unknown 显式恢复"},
                )
                conn.commit()
                raise RuntimeRecoveryRequiredError(
                    f"attempt 未知终态(unknown)，fail-closed 拒绝挂载: {agent_run_id}"
                )
            lock = conn.execute(
                "SELECT * FROM resource_locks WHERE canonical_scope = ?", (scope,)
            ).fetchone()
            if lock is not None:
                holder = str(lock["holder_instance"] or "")
                if holder != self.instance_id and not self._lock_is_takeoverable(lock, now):
                    raise RuntimeExecutionBusyError(
                        f"执行权锁被 {holder} 持有（活跃），拒绝并发挂载: {scope}"
                    )
                # 接管：删旧锁（同事务），新 attempt 成为唯一持锁者
                conn.execute(
                    "DELETE FROM resource_locks WHERE canonical_scope = ?", (scope,)
                )
            generation = int(run["current_attempt_generation"]) + 1
            old_attempt_id = str(run["current_attempt_id"] or "")
            attempt_id = new_id("attempt_id")
            # 账链关联(2026-08-15 双席边界①): 最新 attempt 为 recovered(人工
            # 核对后显式恢复)时, 新 attempt metadata 记 recovered_from_attempt_id
            # ——recovered → 新 attempt 的关联可追溯, 且可对照新 attempt 的
            # tool ledger 确认未重放原 UNKNOWN 工具。
            recovered_from = ""
            if latest_attempt is not None and \
                    str(latest_attempt["status"] or "") == ATTEMPT_STATUS_RECOVERED:
                recovered_from = str(latest_attempt["attempt_id"] or "")
            meta = _runner_identity_metadata(attempt_id=attempt_id)
            if invocation_source:
                meta["invocation_source"] = invocation_source
            if invocation_source in BACKGROUND_INVOCATION_SOURCES and latest_attempt is not None:
                prev_takeover = _json_object(latest_attempt["metadata_json"]).get("takeover_generation")
                if type(prev_takeover) is int and prev_takeover > 0:
                    meta["takeover_generation"] = prev_takeover
            else:
                meta["takeover_generation"] = generation
            if recovered_from:
                meta["recovered_from_attempt_id"] = recovered_from
            if invocation_source in BACKGROUND_INVOCATION_SOURCES and latest_attempt is not None:
                previous = _json_object(latest_attempt["metadata_json"])
                if recovered_from or previous.get("round_handed_back"):
                    # 同一轮被打断后重来：原样重复的调用取回上一次的回执，不再执行一遍。
                    meta["restart_predecessors"] = [*previous.get("restart_predecessors", []), latest_attempt["attempt_id"]]
            if restart_predecessor:
                current, bound = restart_predecessor
                if (invocation_source != "gateway" or old_attempt_id != current
                        or latest_attempt is None or latest_attempt["attempt_id"] != current):
                    raise RuntimeConflictError("原请求接班前执行代次已变化")
                source = latest_attempt if current == bound else conn.execute(
                    "SELECT metadata_json FROM agent_attempts WHERE agent_run_id=? AND attempt_id=?",
                    (agent_run_id, bound),
                ).fetchone()
                if source is None:
                    raise RuntimeConflictError("原请求绑定的执行代次不存在")
                previous = _json_object(source["metadata_json"])
                meta["restart_predecessors"] = [*previous.get("restart_predecessors", []), bound]
            meta_json = json.dumps(meta, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO agent_attempts(attempt_id, agent_run_id, attempt_generation,
                                           status, started_at, metadata_json)
                VALUES(?, ?, ?, 'running', ?, ?)
                """,
                (attempt_id, agent_run_id, generation, now, meta_json),
            )
            conn.execute(
                """
                INSERT INTO resource_locks(lock_id, canonical_scope, holder_instance,
                                           pid, start_token, attempt_id,
                                           attempt_generation, workspace_epoch,
                                           tool_operation_generation, lease_expires_at,
                                           created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (uuid.uuid4().hex, scope, self.instance_id, os.getpid(),
                 self._start_token(), attempt_id, generation,
                 int(run["workspace_epoch"] or 1) if "workspace_epoch" in run.keys()
                 else 1,
                 now + EXEC_LOCK_LEASE_SECONDS, now, now),
            )
            updated = conn.execute(
                """
                UPDATE agent_runs
                SET current_attempt_id = ?, current_attempt_generation = ?,
                    status = 'created', updated_at = ?
                WHERE agent_run_id = ? AND current_attempt_generation = ? AND status = ?
                """,
                (attempt_id, generation, now, agent_run_id, generation - 1, status),
            ).rowcount
            if updated != 1:
                raise RuntimeConflictError(
                    f"attempt CAS 失败: {agent_run_id} generation {generation - 1}->{generation}"
                )
            self._reopen_task_run_for_attempt_conn(conn, run, agent_run_id, attempt_id, now)
            self._append_event_conn(
                conn,
                event_type="agent_run.started",
                attempt_id=attempt_id,
                agent_run_id=agent_run_id,
                task_run_id=str(run["task_run_id"] or ""),
                payload={
                    "previous_status": status,
                    "status": "created",
                    "attempt_generation": generation,
                },
            )
            # current pointer 已成功换代：统一收掉旧 active attempt。正常只有
            # old_attempt_id；全量查询同时修复升级前遗留的幽灵 RUNNING/PENDING。
            self._supersede_noncurrent_attempts_conn(
                conn,
                agent_run_id=agent_run_id,
                current_attempt_id=attempt_id,
                current_generation=generation,
                task_run_id=str(run["task_run_id"] or ""),
                now=now,
                reason="takeover_recovery",
                extra_cleanup_attempt_ids=(old_attempt_id,),
            )
            conn.commit()
        note_orphan_change(self.db_path.parent)
        row = self.get_attempt(attempt_id)
        assert row is not None
        return row

    # LLM: 仅由已通过原执行锁和代次 CAS 的 create_attempt 调用，旧关闭事实保留在事件账；本方法不授予续跑权。
    # 函数用途: 显式恢复后把执行总账同步为进行中，避免新一轮运行乃至完成时仍挂着上次取消状态。
    def _reopen_task_run_for_attempt_conn(
        self, conn, run, agent_run_id: str, attempt_id: str, now: float,
    ) -> None:
        task_run_id = str(run["task_run_id"] or "")
        previous = conn.execute(
            "SELECT status, closed_at FROM task_runs WHERE task_run_id = ?", (task_run_id,),
        ).fetchone()
        if previous is None or float(previous["closed_at"] or 0) <= 0:
            return
        conn.execute(
            "UPDATE task_runs SET status = 'created', closed_at = 0, updated_at = ? WHERE task_run_id = ?",
            (now, task_run_id),
        )
        self._append_event_conn(
            conn, event_type="task_run.reopened", attempt_id=attempt_id,
            agent_run_id=agent_run_id, task_run_id=task_run_id,
            payload={"previous_status": previous["status"], "previous_closed_at": previous["closed_at"]},
        )

    # ------------------------------------------------------ R1-03 辅助
    # LLM: 锁记录的启动指纹必须与读端 holder_is_alive 同源（common.heartbeat 的跨平台字符串：
    #   Linux /proc ticks、macOS sysctl 秒.微秒）；旧实现只读 /proc 且用全文 split，comm 含空格时取错
    #   字段，与读端（rsplit）比较不等而误判死。读不到返回空串（空=不可核验，保守判活）。
    # 函数用途: 返回本进程的启动指纹，供执行权锁写入与 PID 复用核验。
    def _start_token(self) -> str:
        return _proc_start_time(os.getpid()) or ""

    # LLM: RuntimeDB 接管仅接受 holder_is_alive 的 PID/start 死亡判据，lease 年龄单独不足；now 保留稳定签名，修改须联查活持主反例。
    # 函数用途: 判断执行锁旧持主是否已经确定死亡，本函数不释放或转移锁。
    def _lock_is_takeoverable(self, lock: sqlite3.Row, now: float) -> bool:
        """R1-03 锁接管判定：持主已确认死亡即可立即接管。

        lease 不是进程死亡证明，不能单独触发接管；反过来，PID/start token 已明确
        证明旧 Gateway 死亡时也无需再白等 lease+grace。接管事务会把旧未完成工具
        标 UNKNOWN、mutation 标 DIRTY，避免未知副作用被静默重放。活进程即使模型
        调用长于 lease 仍继续持权；PID/start token 无法确认时一律保守拒绝。
        ``now`` 保留为稳定内部签名，孤儿扫描仍在查询层单独使用 lease+grace 节流。
        """
        return not holder_is_alive(
            int(lock["pid"] or 0),
            str(lock["start_token"] or ""),
        )

    # LLM: 只读原run唯一exec scope原行，不按TTL判死、不转换状态或授予释放/恢复；所有caller共享原连接与scope规范。
    # 函数用途: 为精确attempt核收读取原执行锁事实，区分旧锁与合法更高代新锁。
    def get_agent_run_exec_lock(self, agent_run_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute("SELECT * FROM resource_locks WHERE canonical_scope = ?",
                                (exec_lock_scope(agent_run_id),)).fetchone()

    # LLM: 活死判据仍原_lock_is_takeoverable和原now；与只读事实getter共用唯一读法，不改变异常或恢复权限。
    # 函数用途: 查询原run是否仍有活执行锁，缺锁返回False，读取失败仍交原调用者。
    def has_active_exec_lock(self, agent_run_id: str, *, now: float | None = None) -> bool:
        """R1-03 驱动链 lease 感知：run 是否被活跃执行权锁持有。

        活跃 = 锁存在且持主仍存活/无法证死 → worker 在跑，
        发现层不得重复催。判定与 create_attempt 同一把尺（_lock_is_takeoverable）。
        """
        lock = self.get_agent_run_exec_lock(agent_run_id)
        if lock is None:
            return False
        return not self._lock_is_takeoverable(
            lock, now if now is not None else time.time())

    # LLM: RuntimeDB 在调用方原事务中只追加 runtime_events，不自行提交；必须绑定准确 attempt/run，不能以事件文字驱动状态。
    # 函数用途: 将一次状态变化的结构化事实写入追加式事件账。
    def _append_event_conn(
        self,
        conn: sqlite3.Connection,
        *,
        event_type: str,
        attempt_id: str,
        agent_run_id: str,
        task_run_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        """事务内追加 runtime_events（A.3 append-only，调用方负责 commit）。"""
        conn.execute(
            """
            INSERT INTO runtime_events(event_id, event_type, attempt_id, agent_run_id,
                                      task_run_id, payload_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (uuid.uuid4().hex, event_type, attempt_id, agent_run_id, task_run_id,
             json.dumps(payload or {}, ensure_ascii=False), time.time()),
        )

    def failed_attempt_background_resumable(self, attempt_id: str) -> bool:
        """读取失败执行轮的宿主来源及停止记录，创建新代时会在写事务中重验。"""
        with self._runtime_connection() as conn:
            return _failed_attempt_background_resumable(conn, attempt_id)

    # LLM: RuntimeDB 精确读取 attempt 行，含历史代次；读取到记录不代表 current，执行或回写前仍须核指针。
    # 函数用途: 按 attempt_id 查一轮执行的状态和元数据。
    def get_attempt(self, attempt_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM agent_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()

    def attempt_invocation_source(self, attempt_id: str) -> str:
        """点查 attempt_id 的规范 invocation_source（从 agent_attempts.metadata_json 解码）。"""
        if not attempt_id:
            return ""
        return attempt_row_invocation_source(self.get_attempt(attempt_id))

    @staticmethod
    def _runner_exit_event_id(run_id: str, attempt_id: str, session_id: str) -> str:
        key = json.dumps([run_id, attempt_id, session_id], separators=(",", ":")).encode()
        return "runner-session-exit:" + hashlib.sha256(key).hexdigest()

    def remember_runner_session_exit(self, session: dict) -> bool:
        """原 worker 退场后，canonical 关闭写失败时保管首次真实退出观测。"""
        run_id, attempt_id, sid = (session[key] for key in ("run_id", "attempt_id", "session_id"))
        with self._runtime_connection() as conn:
            cursor = conn.execute(
                "INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,payload_json,created_at) "
                "SELECT ?, 'runner_session_exit', a.attempt_id, r.agent_run_id, r.task_run_id, ?, ? FROM agent_attempts a "
                "JOIN agent_runs r ON r.agent_run_id=a.agent_run_id WHERE a.attempt_id=? AND r.run_id=? "
                "ON CONFLICT(event_id) DO NOTHING",
                (self._runner_exit_event_id(run_id, attempt_id, sid), json.dumps(session), session["ended_at"], attempt_id, run_id),
            )
            conn.commit()
            if cursor.rowcount:
                note_orphan_change(self.db_path.parent)
            return bool(cursor.rowcount)

    def runner_session_exits(self, refs) -> list[dict]:
        """只点查该停止清单的原会话；冻结清单已有上限，无历史扫描。"""
        wanted = {self._runner_exit_event_id(*ref): ref for ref in refs if all(ref)}
        if not wanted:
            return []
        with self._read_leaf() as conn:
            rows = conn.execute(
                "SELECT event_id,attempt_id,event_type,payload_json FROM runtime_events "
                "WHERE event_id IN (SELECT value FROM json_each(?))", (json.dumps(list(wanted)),),
            ).fetchall()
        result = []
        for event_id, attempt_id, event_type, payload in rows:
            if event_type != "runner_session_exit":
                continue
            session = _json_object(payload)
            identity = (session.get("run_id"), session.get("attempt_id"), session.get("session_id"))
            if identity == wanted[event_id] and attempt_id == identity[1]:
                result.append(session)
        return result

    def runner_attempt_stop_status(self, run_id: str, attempt_id: str):
        """同一读快照核对执行指针、原代状态和已发表的会话停止栅栏。"""
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT r.current_attempt_id, a.status, EXISTS(SELECT 1 FROM thread_stop_fences f "
                "WHERE f.attempt_id=a.attempt_id) AS stop_requested FROM agent_runs r "
                "LEFT JOIN agent_attempts a ON a.agent_run_id=r.agent_run_id AND a.attempt_id=? WHERE r.run_id=?",
                (attempt_id, run_id),
            ).fetchone()

    def has_orphan_obligations(self) -> bool:
        with self._runtime_connection() as conn:
            return has_orphan_obligations(conn)

    def has_running_attempt(self, *, started_after: float) -> bool:
        with self._runtime_connection() as conn:
            return has_running_attempt(conn, started_after=started_after)

    def unfinished_child_page(self, *, after: str, limit: int):
        """按当前义务索引续读，不在每页重复跳过全部根或历史。"""
        with self._read_leaf() as conn:
            rows = conn.execute(
                "SELECT run_id,parent_agent_run_id FROM agent_runs INDEXED BY idx_agent_runs_current_run "
                f"WHERE {_RUN_OPEN} AND run_id>? ORDER BY run_id LIMIT ?", (after, limit + 1),
            ).fetchall()
        return ([row[0] for row in rows[:limit] if row[1]], rows[limit - 1][0] if len(rows) > limit else "")

    def quiet_child_status(self, binding: ChildBinding):
        with self._runtime_connection() as conn:
            conn.execute("BEGIN")
            return quiet_child_status(conn, binding)

    def open_subagent_attempt_run_ids(self, *, limit: int | None = None) -> tuple[frozenset[str], bool]:
        """只从非终态运行/尝试部分索引点查仍未结清的 run_id；不扫描已终态历史行。"""
        sql = (
            "SELECT DISTINCT run_id FROM ("
            "SELECT run_id FROM agent_runs INDEXED BY idx_agent_runs_current_run "
            f"WHERE {_RUN_OPEN} AND status IN ('', 'created') AND run_id != '' AND current_attempt_id != '' "
            "UNION "
            "SELECT r.run_id FROM agent_attempts a INDEXED BY idx_agent_attempts_open_time "
            "CROSS JOIN agent_runs r ON r.agent_run_id = a.agent_run_id "
            f"WHERE {open_attempt('a.')} AND a.status IN ('created', ?, 'running') AND r.run_id != ''"
            ") ORDER BY run_id"
        )
        params: list[object] = [ATTEMPT_STATUS_PENDING]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit) + 1)
        with self._runtime_connection() as conn:
            rows = [str(row[0]) for row in conn.execute(sql, params).fetchall() if row and row[0]]
        if limit is not None and len(rows) > int(limit):
            return frozenset(rows[: int(limit)]), False
        return frozenset(rows), True

    # LLM: RuntimeDB current 只由 agent_runs.current_attempt_id 的 JOIN 决定，不按时间选择最新 attempt；缺失保持 None。
    # 函数用途: 读取某个逻辑代理当前指向的准确执行轮。
    def current_attempt(self, agent_run_id: str) -> sqlite3.Row | None:
        """agent_runs.current_attempt_id 指向的 attempt 行（F.6 验证用）。"""
        with self._read_leaf() as conn:
            row = conn.execute(
                """
                SELECT a.* FROM agent_attempts a
                JOIN agent_runs r ON r.current_attempt_id = a.attempt_id
                WHERE r.agent_run_id = ?
                """,
                (agent_run_id,),
            ).fetchone()
        return row

    # LLM: RuntimeDB runner 结果回写须核准确 current、代次和结构化 run/attempt 状态；文件投影和模型正文不能授予提交权。
    # 函数用途: 查询某次子代理回写是否仍属于当前执行轮。
    def runner_result_commit_authority(
        self,
        *,
        run_id: str,
        attempt_id: str,
    ) -> dict[str, object] | None:
        """Return typed commit authority for one exact runner attempt."""
        normalized_run_id = str(run_id or "").strip()
        normalized_attempt_id = str(attempt_id or "").strip()
        if not normalized_run_id or not normalized_attempt_id:
            return None
        with self._read_leaf() as conn:
            row = conn.execute(
                """
                SELECT ar.current_attempt_id, ar.current_attempt_generation,
                       ar.status AS run_status,
                       at.attempt_generation, at.status AS attempt_status
                FROM agent_runs ar
                JOIN agent_attempts at ON at.agent_run_id = ar.agent_run_id
                WHERE ar.run_id = ? AND at.attempt_id = ?
                """,
                (normalized_run_id, normalized_attempt_id),
            ).fetchone()
        if row is None:
            return None
        current_attempt_id = str(row["current_attempt_id"] or "")
        current_generation = int(row["current_attempt_generation"] or 0)
        attempt_generation = int(row["attempt_generation"] or 0)
        return {
            "run_id": normalized_run_id,
            "attempt_id": normalized_attempt_id,
            "current_attempt_id": current_attempt_id,
            "current_attempt_generation": current_generation,
            "attempt_generation": attempt_generation,
            "run_status": str(row["run_status"] or ""),
            "attempt_status": str(row["attempt_status"] or ""),
            "is_current": (
                current_attempt_id == normalized_attempt_id
                and current_generation == attempt_generation
            ),
        }

    # LLM: RuntimeDB 全部历史 attempt 按 generation 排序返回，不过滤为可执行集合；恢复调用方必须再核 current 和副作用。
    # 函数用途: 列出一个逻辑代理的历次执行轮，供审计与对账。
    def attempts_for_run(self, agent_run_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_attempts WHERE agent_run_id = ? ORDER BY attempt_generation",
                (agent_run_id,),
            ).fetchall()
        return list(rows)

    # ----------------------------------------------------------- Delegation
    # LLM: RuntimeDB 委托写入前须 child_attempt_id 等于 child 的 current；插入不可变委托并更新 child 关联后提交，不在此生成子执行轮。
    # 函数用途: 为已登记执行轮的子代理保存父子委托关系和授予范围。
    def create_delegation(
        self,
        *,
        parent_agent_run_id: str,
        child_agent_run_id: str,
        child_attempt_id: str,
        granted_scope: dict[str, Any] | None = None,
    ) -> sqlite3.Row:
        """创建 immutable parent→child 委托（A.7）。

        强制 child 已建自己的 attempt（A.6：child 必须先创建 AgentAttempt
        才能被委托/执行工具）；child_attempt_id 必须是 child 的 current attempt。
        """
        with self._runtime_connection() as conn:
            child = conn.execute(
                "SELECT current_attempt_id, current_attempt_generation FROM agent_runs WHERE agent_run_id = ?",
                (child_agent_run_id,),
            ).fetchone()
            if child is None or str(child["current_attempt_id"] or "") != str(child_attempt_id):
                raise RuntimeConflictError(
                    f"委托失败: child {child_agent_run_id} 当前 attempt {child_attempt_id!r} "
                    f"不是其 current pointer"
                )
            delegation_id = new_id("delegation_id")
            conn.execute(
                """
                INSERT INTO delegations(delegation_id, parent_agent_run_id, child_agent_run_id,
                                        child_attempt_id, granted_scope_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (
                    delegation_id,
                    parent_agent_run_id,
                    child_agent_run_id,
                    child_attempt_id,
                    json.dumps(granted_scope or {}, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.execute(
                "UPDATE agent_runs SET delegation_id = ?, updated_at = ? WHERE agent_run_id = ?",
                (delegation_id, time.time(), child_agent_run_id),
            )
            conn.commit()
        row = self.get_delegation(delegation_id)
        assert row is not None
        return row

    # LLM: RuntimeDB 按准确 delegation_id 读取不可变委托，缺失不回退到父/子最新记录；调用方仍须核当前执行链。
    # 函数用途: 取得一条委托关系及其原始授权范围。
    def get_delegation(self, delegation_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?", (delegation_id,)
            ).fetchone()

    # LLM: RuntimeDB 仅按 child_agent_run_id 查原委托，不派生额外权限；修改须同步子代理授权链与 current 核验测试。
    # 函数用途: 查出某个子代理所属的父子委托记录。
    def delegation_for_child(self, child_agent_run_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM delegations WHERE child_agent_run_id = ?",
                (child_agent_run_id,),
            ).fetchone()

    # ------------------------------------------------------ WorkspaceBinding
    # LLM: RuntimeDB 同 owner、digest 及写根集合可复用 ACTIVE binding，否则插入并提交新绑定；此处不签发目录授权或迁移 claims。
    # 函数用途: 保存执行轮的工作区根集合与 epoch，供沙箱和授权门查询。
    def create_binding(
        self,
        *,
        agent_run_id: str,
        attempt_id: str,
        owner_id: str,
        root_path: str,
        readable_roots: list[str] | None = None,
        writable_roots: list[str] | None = None,
        extra_write_roots: list[str] | None = None,
        roots_digest: str = "",
        workspace_epoch: int = 1,
    ) -> sqlite3.Row:
        # D.6：相同规范化根集合 digest + 相同 writable 集合 → 复用同一 ACTIVE
        # binding（§5 测试 4：并发相同 root set 只得到一个 ACTIVE binding）。
        writable_json = _sorted_roots_json(writable_roots)
        if roots_digest:
            with self._runtime_connection() as conn:
                existing = conn.execute(
                    """
                    SELECT * FROM workspace_bindings
                    WHERE owner_id = ? AND status = 'ACTIVE'
                      AND roots_digest = ? AND writable_roots_json = ?
                    ORDER BY workspace_epoch DESC LIMIT 1
                    """,
                    (owner_id, roots_digest, writable_json),
                ).fetchone()
            if existing is not None:
                return existing
        binding_id = _binding_id()
        now = time.time()
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT INTO workspace_bindings(binding_id, owner_id, agent_run_id, attempt_id,
                                               workspace_epoch, root_path,
                                               readable_roots_json, writable_roots_json,
                                               extra_write_roots_json, roots_digest, status,
                                               created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    binding_id,
                    owner_id,
                    agent_run_id,
                    attempt_id,
                    int(workspace_epoch),
                    root_path,
                    _sorted_roots_json(readable_roots),
                    writable_json,
                    _sorted_roots_json(extra_write_roots),
                    roots_digest,
                    now,
                    now,
                ),
            )
            conn.commit()
        row = self.get_binding(binding_id)
        assert row is not None
        return row

    # LLM: RuntimeDB 精确读绑定行，含被替代记录；读到行不等于 ACTIVE，消费方仍须检查状态与 epoch。
    # 函数用途: 按 binding_id 取得工作区绑定详情。
    def get_binding(self, binding_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM workspace_bindings WHERE binding_id = ?", (binding_id,)
            ).fetchone()

    # LLM: RuntimeDB 查询原 AgentRun 的最高 epoch ACTIVE 绑定，不借其它 run 或旧绑定兜底，缺失保留 None。
    # 函数用途: 给授权检查读取当前有效的工作区绑定。
    def binding_for_run(self, agent_run_id: str) -> sqlite3.Row | None:
        """agent_run 当前 ACTIVE binding（B.5 授权查询用）。"""
        with self._read_leaf() as conn:
            return conn.execute(
                """
                SELECT * FROM workspace_bindings
                WHERE agent_run_id = ? AND status = 'ACTIVE'
                ORDER BY workspace_epoch DESC
                LIMIT 1
                """,
                (agent_run_id,),
            ).fetchone()

    # LLM: RuntimeDB 此查询故意不筛 ACTIVE，授权门用它区分从未绑定与已被替代；不得以最新绑定存在就放行。
    # 函数用途: 读取逻辑代理最后一次绑定，包括已撤销或迁移的记录。
    def latest_binding_for_run(self, agent_run_id: str) -> sqlite3.Row | None:
        """agent_run 最近一次 binding（不分状态）。

        授权门用它区分「从未建 binding（放行）」与「binding 已 SUPERSEDED
        （D.9 迁移后旧 run fail-closed）」。
        """
        with self._read_leaf() as conn:
            return conn.execute(
                """
                SELECT * FROM workspace_bindings
                WHERE agent_run_id = ?
                ORDER BY workspace_epoch DESC
                LIMIT 1
                """,
                (agent_run_id,),
            ).fetchone()

    # LLM: RuntimeDB 以 ACTIVE+expected_epoch CAS 替代旧绑定，并同事务递增关联 run 的 epoch 后提交；claims 迁移仍由外层沙箱编排。
    # 函数用途: 使旧工作区绑定失效并更新栅栏代次，阻止旧执行轮继续写入。
    def supersede_binding(
        self,
        *,
        binding_id: str,
        expected_epoch: int,
    ) -> int:
        """D.9：CAS 标记旧 binding SUPERSEDED 并递增 epoch，返回新 epoch。

        F.1：workspace_epoch 只在 binding 迁移/撤销/接管时变化；同一事务内
        联动 agent_runs.workspace_epoch（F.6 fence 校验基准）。迁移流程
        （锁 claims→证明无 active 操作→CAS epoch→标 SUPERSEDED→转移 claims→
        新 binding）由 R2 AttemptExecutionSandbox 编排，本方法只做原子表动作。
        """
        new_epoch = int(expected_epoch) + 1
        now = time.time()
        with self._runtime_connection() as conn:
            updated = conn.execute(
                """
                UPDATE workspace_bindings
                SET status = 'SUPERSEDED', workspace_epoch = ?, updated_at = ?
                WHERE binding_id = ? AND status = 'ACTIVE' AND workspace_epoch = ?
                """,
                (new_epoch, now, binding_id, int(expected_epoch)),
            ).rowcount
            if updated != 1:
                raise RuntimeConflictError(
                    f"binding 迁移 CAS 失败: {binding_id} epoch {expected_epoch}"
                )
            conn.execute(
                """
                UPDATE agent_runs
                SET workspace_epoch = ?, updated_at = ?
                WHERE agent_run_id = (SELECT agent_run_id FROM workspace_bindings
                                      WHERE binding_id = ?)
                """,
                (new_epoch, now, binding_id),
            )
            conn.commit()
        return new_epoch

    # ------------------------------------------------------------ RootClaims
    # LLM: RuntimeDB 写根声明先规范化并检查相等/父子/samefile 重叠，冲突统一抛 ROOT_CLAIM_CONFLICT；规范化可短暂创建卷探针，成功会提交声明。
    # 函数用途: 为绑定登记独占物理写根，防止两个执行链同时占用重叠目录。
    def claim_root(
        self,
        *,
        binding_id: str,
        agent_run_id: str,
        attempt_id: str,
        root_path: str,
    ) -> sqlite3.Row:
        """声明物理写根（D.5：同库内唯一）。冲突 → ROOT_CLAIM_CONFLICT。

        R2 起声明前规范化（§5 测试 5）：
        - realpath 归一：symlink 别名指向同一物理路径视为同根；
        - normcase 归一：大小写不敏感文件系统（macOS）别名视为同根；
        - 父子包含关系拒绝：/a 与 /a/b 是同一物理写根区，不能分属两个声明；
        - samefile 探测：既有声明的 mount/别名等价路径视为冲突。

        迁移时旧 claims 必须先被原子转移（D.9），否则新声明必然冲突。
        """
        canonical = _canonical_root_path(root_path)
        claim_id = uuid.uuid4().hex
        try:
            with self._runtime_connection() as conn:
                existing = conn.execute(
                    "SELECT root_path FROM root_claims"
                ).fetchall()
                for row in existing:
                    other = str(row["root_path"] or "")
                    if _roots_overlap(canonical, other):
                        raise RuntimeConflictError(
                            f"{ROOT_CLAIM_CONFLICT}: 物理写根与既有声明重叠: "
                            f"{canonical} vs {other}"
                        )
                conn.execute(
                    """
                    INSERT INTO root_claims(claim_id, binding_id, agent_run_id, attempt_id,
                                            root_path, created_at)
                    VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (claim_id, binding_id, agent_run_id, attempt_id, canonical, time.time()),
                )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            raise RuntimeConflictError(
                f"{ROOT_CLAIM_CONFLICT}: 物理写根已被声明: {canonical}"
            ) from exc
        row = self.get_claim(claim_id)
        assert row is not None
        return row

    # LLM: RuntimeDB 精确读取 root claim，缺失返回 None；声明记录不替代原 owner、attempt 和 binding 栅栏核验。
    # 函数用途: 按 claim_id 查询物理写根的占用登记。
    def get_claim(self, claim_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM root_claims WHERE claim_id = ?", (claim_id,)
            ).fetchone()

    # LLM: RuntimeDB 查询根声明复用写入时的物理规范化，可能创建/清理大小写探针；别名归一不扩大权限，修改须联查根冲突测试。
    # 函数用途: 用实际根路径查询它是否已被声明，支持符号链接和大小写别名。
    def claim_for_root(self, root_path: str) -> sqlite3.Row | None:
        # 与 claim_root 同一规范化：库里存 canonical，查询别名（大小写/
        # symlink 拼写）必须归一后才能命中自己刚写入的行。
        canonical = _canonical_root_path(root_path)
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM root_claims WHERE root_path = ?", (canonical,)
            ).fetchone()

    # LLM: RuntimeDB 只列指定 binding 的已有 claims，不转移或删除；迁移者必须在原事务边界核验活动操作和 epoch。
    # 函数用途: 读取一个工作区绑定持有的全部物理写根登记。
    def claims_for_binding(self, binding_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM root_claims WHERE binding_id = ?", (binding_id,)
            ).fetchall()
        return list(rows)

    # -------------------------------------------------------- Run 级终态
    # LLM: RuntimeDB 只关闭准确 current 执行片段、取消未启动工具并释放本轮执行锁，保持 AgentRun 可续；后续结构化 wake 必须经 create_attempt 重获权限。
    # 函数用途: 结束一次可续跑的执行片段，释放本轮工具权限但不宣告整个任务完成。
    def settle_agent_attempt(
        self,
        *,
        agent_run_id: str,
        attempt_id: str,
        payload: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Close one exact running attempt while leaving its AgentRun active."""
        normalized_attempt_id = str(attempt_id or "").strip()
        if not normalized_attempt_id:
            return {"settled": False, "reason": "missing_attempt_id"}
        now = time.time() if now is None else now
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT ar.task_run_id, ar.current_attempt_id, ar.status AS run_status, "
                "aa.status AS attempt_status, aa.ended_at "
                "FROM agent_runs ar JOIN agent_attempts aa "
                "ON aa.attempt_id = ? AND aa.agent_run_id = ar.agent_run_id "
                "WHERE ar.agent_run_id = ?",
                (normalized_attempt_id, agent_run_id),
            ).fetchone()
            if row is None:
                return {"settled": False, "reason": "no_such_attempt"}
            if str(row["current_attempt_id"] or "") != normalized_attempt_id:
                self._append_event_conn(
                    conn,
                    event_type="closeout_blocked",
                    attempt_id=normalized_attempt_id,
                    agent_run_id=agent_run_id,
                    task_run_id=str(row["task_run_id"] or ""),
                    payload={"reason": "stale_attempt", "scope": "attempt"},
                )
                return {"settled": False, "reason": "stale_attempt"}
            run_status = str(row["run_status"] or "")
            if run_status not in RUN_STATUS_LEGACY_CREATED:
                return {"settled": False, "reason": "run_not_active"}
            attempt_status = str(row["attempt_status"] or "")
            if attempt_status != "running" or float(row["ended_at"] or 0) > 0:
                return {"settled": False, "reason": "already_terminal"}
            active_operations = conn.execute(
                "SELECT COUNT(*) AS count FROM tool_operations "
                "WHERE attempt_id = ? AND status IN (?, ?) AND handler_started_at > 0",
                (normalized_attempt_id, OP_CLAIMED, OP_EXECUTING),
            ).fetchone()
            if int(active_operations["count"] or 0) > 0:
                self._append_event_conn(
                    conn,
                    event_type="closeout_blocked",
                    attempt_id=normalized_attempt_id,
                    agent_run_id=agent_run_id,
                    task_run_id=str(row["task_run_id"] or ""),
                    payload={"reason": "active_tool_operations", "scope": "attempt"},
                )
                return {"settled": False, "reason": "active_tool_operations"}
            _cancel_unstarted_tool_operations(
                conn,
                agent_run_id=agent_run_id,
                attempt_id=normalized_attempt_id,
                now=now,
            )
            updated = conn.execute(
                "UPDATE agent_attempts SET status = 'done', ended_at = ? "
                "WHERE attempt_id = ? AND status = 'running' AND ended_at = 0",
                (now, normalized_attempt_id),
            ).rowcount
            if updated != 1:
                return {"settled": False, "reason": "attempt_cas_conflict"}
            conn.execute(
                "DELETE FROM resource_locks WHERE canonical_scope = ? AND attempt_id = ?",
                (exec_lock_scope(agent_run_id), normalized_attempt_id),
            )
            self._append_event_conn(
                conn,
                event_type="agent_attempt.completed",
                attempt_id=normalized_attempt_id,
                agent_run_id=agent_run_id,
                task_run_id=str(row["task_run_id"] or ""),
                payload={"status": "done", "run_status": run_status, **(payload or {})},
            )
        self._note_orphan_change_after_commit()
        return {"settled": True, "attempt_id": normalized_attempt_id}

    # LLM: 终态与精确 attempt/status CAS 同事务；未启动回执另要求原 attempt 无 operation，UNKNOWN 锁不清除。
    # 函数用途: 收口选定执行轮，避免旧控制误停新轮或在工具已领取后写出未执行回执。
    def settle_agent_run(
        self,
        *,
        agent_run_id: str,
        status: str,
        payload: dict[str, Any] | None = None,
        now: float | None = None,
        attempt_id: str = "",
        expected_attempt_status: str = "",
        require_no_tool_operations: bool = False,
        runner_receipt: _RunnerCloseoutReceipt | None = None,
        quiet_child: ChildBinding | None = None,
    ) -> dict[str, Any]:
        """run 级终态收口（单事务 CAS，幂等，以第一次为准）。

        此前 /ask 路径 agent_runs.status 恒 'created'（生产 UPDATE 只写
        delegation_id/current_attempt_id/workspace_epoch），attempt 恒
        'running'（ended_at=0），runtime_events 无 run 级完成事件——「每次
        可审计」缺 run 级终态。本方法在 run 真实结束时落账：
          - agent_runs.status：'' / 'created' → 终态；已终态 → noop
            （并发/重复收口以第一次为准）；
          - 全部未结 attempt（ended_at=0）：status=终态、ended_at=now；
          - runtime_events 追加 'agent_run.completed'（payload 带终态
            字段），事件绑定 attempt（A.8：每事件追到具体 attempt）。

        R1-03 收口闸（v5）：
          - 终态集校验：status 必须 ∈ {done,failed,cancelled}（集中常量），
            其余（含 unfinished 等 runtime_status 透传）→ 拒 + status_conflict
            诊断事件——unfinished 是任务级可恢复语义，不是 agent_runs.status
            合法写点，历史遗留异常值不得继续由 settle 制造；
          - 死 runner 的 unknown 仅凭同轮持久结果、退出及工具效果证明收口；
            其它未知状态保留原 status_conflict 分支；
          - stale attempt 闸：传入 attempt_id 时校验其仍是 current
            attempt（takeover 换代后旧 worker 自称收口 → 拒 +
            closeout_blocked 事件）；
          - 取消 UNKNOWN 明确拒绝，不清除既有执行锁或恢复障碍；
          - expected_attempt_status 与 exact attempt 在同一写事务检查；
          - 终态即释放：收口成功同事务释放执行权锁（scope=attempt-exec:
            {agent_run_id}），锁不残留。
        """
        now = time.time() if now is None else now
        event_id = uuid.uuid4().hex
        if (expected_attempt_status or require_no_tool_operations) and not str(attempt_id or "").strip():
            return {"settled": False, "reason": "missing_attempt"}
        if str(status or "").strip() not in AGENT_RUN_TERMINAL_STATUSES:
            with self.transaction() as conn:
                self._append_event_conn(
                    conn, event_type="status_conflict", attempt_id=attempt_id,
                    agent_run_id=agent_run_id,
                    payload={"status": str(status or ""), "action": "settle_blocked",
                             "reason": "invalid_settle_status"},
                )
            return {"settled": False, "reason": "invalid_status"}
        # 旧库没有持久退出标记。进程身份查询必须在写事务外，提交再核对原元数据。
        exit_metadata = None
        if runner_receipt is not None and attempt_id:
            with self._runtime_connection() as conn:
                snapshot = _closeout_evidence_row(conn, agent_run_id)
            if (snapshot is not None and snapshot["run_status"] == ATTEMPT_STATUS_UNKNOWN
                    and snapshot["current_attempt_id"] == attempt_id
                    and _recorded_runner_exit(snapshot["metadata_json"])):
                exit_metadata = snapshot["metadata_json"]
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if quiet_child is not None:
                # 创建门外看到的空闲只是候选；同一写事务内才能排除换代和刚发布的唤醒。
                if (quiet_child.agent_run_id != agent_run_id or quiet_child.attempt_id != attempt_id
                        or quiet_child_status(conn, quiet_child) not in RUN_STATUS_LEGACY_CREATED):
                    return {"settled": False, "reason": "child_no_longer_quiescent"}
                if quiet_child.planning_metadata and (status != "cancelled" or expected_attempt_status != "pending"
                                                      or not require_no_tool_operations):
                    return {"settled": False, "reason": "invalid_planning_closeout"}
            row = conn.execute(
                "SELECT task_run_id, current_attempt_id, status AS run_status "
                "FROM agent_runs WHERE agent_run_id = ?",
                (agent_run_id,),
            ).fetchone()
            if row is None:
                return {"settled": False, "reason": "no_such_run"}
            cur_status = str(row["run_status"] or "")
            if str(attempt_id or "").strip() and row["current_attempt_id"] != attempt_id:
                self._append_event_conn(
                    conn, event_type="closeout_blocked", attempt_id=attempt_id,
                    agent_run_id=agent_run_id, task_run_id=str(row["task_run_id"] or ""),
                    payload={"status": status, "reason": "stale_attempt",
                             "current_attempt_id": str(row["current_attempt_id"] or "")},
                )
                return {"settled": False, "reason": "stale_attempt"}
            if (cur_status == ATTEMPT_STATUS_UNKNOWN and runner_receipt is not None and attempt_id
                    and not expected_attempt_status and not require_no_tool_operations
                    and (exit_metadata is not None or runner_receipt["bound"])):
                return self._settle_dead_runner_conn(
                    conn, agent_run_id=agent_run_id, attempt_id=attempt_id, status=status,
                    runner_receipt=runner_receipt, exit_metadata=exit_metadata,
                    now=now, event_id=event_id, payload=payload,
                )
            if cur_status not in RUN_STATUS_LEGACY_CREATED and \
                    cur_status not in AGENT_RUN_TERMINAL_STATUSES:
                # 未标识来源的历史未知状态仍按原身份去重诊断。
                existing = conn.execute(
                    "SELECT 1 FROM runtime_events WHERE event_type = 'status_conflict' "
                    "AND agent_run_id = ? AND attempt_id = ? AND payload_json LIKE ? LIMIT 1",
                    (agent_run_id, str(row["current_attempt_id"] or ""),
                     '%"reason": "unknown_run_status"%'),
                ).fetchone()
                if existing is None:
                    self._append_event_conn(
                        conn, event_type="status_conflict",
                        attempt_id=str(row["current_attempt_id"] or ""),
                        agent_run_id=agent_run_id,
                        task_run_id=str(row["task_run_id"] or ""),
                        payload={"status": cur_status, "action": "settle_blocked",
                                 "reason": "unknown_run_status"},
                    )
                return {"settled": False, "reason": "unknown_status"}
            if str(row["current_attempt_id"] or "").strip():
                attempt_id = str(row["current_attempt_id"])
            else:
                latest = conn.execute(
                    "SELECT attempt_id FROM agent_attempts "
                    "WHERE agent_run_id = ? ORDER BY started_at DESC LIMIT 1",
                    (agent_run_id,),
                ).fetchone()
                attempt_id = str(latest["attempt_id"]) if latest is not None else ""
            attempt = conn.execute(
                "SELECT status FROM agent_attempts WHERE attempt_id = ? AND agent_run_id = ?",
                (attempt_id, agent_run_id),
            ).fetchone()
            attempt_status = str(attempt["status"] or "") if attempt is not None else ""
            if expected_attempt_status and attempt_status != expected_attempt_status:
                return {"settled": False, "reason": "attempt_status_conflict", "attempt_id": attempt_id}
            if status == "cancelled" and attempt_status == ATTEMPT_STATUS_UNKNOWN:
                return {"settled": False, "reason": "attempt_unknown", "attempt_id": attempt_id}
            if require_no_tool_operations and conn.execute(
                "SELECT 1 FROM tool_operations WHERE attempt_id=? LIMIT 1", (attempt_id,),
            ).fetchone() is not None:
                return {"settled": False, "reason": "tool_operation_present", "attempt_id": attempt_id}
            task_run_id = str(row["task_run_id"])
            cur = conn.execute(
                "UPDATE agent_runs SET status = ?, updated_at = ? WHERE agent_run_id = ? "
                "AND status IN ('', 'created')",
                (status, now, agent_run_id),
            )
            if cur.rowcount == 0:
                return {"settled": False, "reason": "already_terminal"}
            if quiet_child is not None and quiet_child.planning_metadata:
                receipt = dict(json.loads(quiet_child.planning_metadata), planning_outcome=NEVER_STARTED)
                conn.execute("UPDATE agent_attempts SET metadata_json=? WHERE attempt_id=?",
                             (json.dumps(receipt, ensure_ascii=False), attempt_id))
            conn.execute(
                "UPDATE agent_attempts SET status = ?, ended_at = ? "
                "WHERE agent_run_id = ? AND ended_at = 0",
                (status, now, agent_run_id),
            )
            # 未启动占位与运行终态同事务结束；公共入口保留原领取事实，保证取消后可精确回读。
            _cancel_unstarted_tool_operations(
                conn,
                agent_run_id=agent_run_id,
                now=now,
            )
            # R1-03：终态即释放执行权锁（不残留，同事务）
            conn.execute(
                "DELETE FROM resource_locks WHERE canonical_scope = ?",
                (exec_lock_scope(agent_run_id),),
            )
            conn.execute(
                """
                INSERT INTO runtime_events(event_id, event_type, attempt_id, agent_run_id,
                                          task_run_id, payload_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, "agent_run.completed", attempt_id, agent_run_id, task_run_id,
                 json.dumps(payload or {}, ensure_ascii=False), now),
            )
        self._note_orphan_change_after_commit()
        return {"settled": True, "event_id": event_id, "attempt_id": attempt_id}

    def _note_orphan_change_after_commit(self) -> None:
        """并在别人的写事务里时，等最外层提交后再叫醒巡检；早叫会读到旧状态。"""
        from ..user_space import kept_files

        home = self.db_path.parent
        kept_files.after_commit(home, lambda: note_orphan_change(home), scope="user")

    def runner_closeout_evidence_revision(
        self, *, agent_run_id: str, kind: str, ref: str, file_revision: tuple[int, ...],
    ) -> int | None:
        """只读同一 run 的当前指针和阻塞证据。原运行行缺失时保留等待。"""
        with self._runtime_connection() as conn:
            row = _closeout_evidence_row(conn, agent_run_id)
            if row is None:
                return None
            exit_proven = (
                row["run_status"] == ATTEMPT_STATUS_UNKNOWN and kind == "executor_exit"
                and _recorded_runner_exit(row["metadata_json"])
            )
            return _closeout_evidence_revision(
                conn, row, kind=kind, ref=ref, file_revision=file_revision, exit_proven=exit_proven,
            )

    def _settle_dead_runner_conn(
        self, conn, *, agent_run_id: str, attempt_id: str, status: str,
        runner_receipt: _RunnerCloseoutReceipt, exit_metadata: str | None, now: float,
        event_id: str, payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """在原事务内核证据与代次，只变更原 run/attempt 的状态。"""
        row = _closeout_evidence_row(conn, agent_run_id)
        if row is None or row["current_attempt_id"] != attempt_id or (
            row["current_attempt_generation"] != row["attempt_generation"]
        ):
            return {"settled": False, "reason": "stale_attempt"}
        exit_proven = exit_metadata is not None and exit_metadata == row["metadata_json"]
        if (runner_receipt["run_id"] != row["run_id"] or runner_receipt["attempt_id"] != attempt_id
                or runner_receipt["status"] != status or runner_receipt["created_at"] < row["started_at"]):
            blocker = ("runner_result", "")
        elif row["attempt_status"] != ATTEMPT_STATUS_UNKNOWN or row["ended_at"] <= 0 or not exit_proven:
            blocker = ("executor_exit", "")
        else:
            blocker = _attempt_effect_blocker(conn, agent_run_id, row["current_attempt_id"], row["attempt_generation"])
        if blocker is not None:
            kind, ref = blocker
            revision = _closeout_evidence_revision(
                conn, row, kind=kind, ref=ref, file_revision=runner_receipt["file_revision"],
                exit_proven=exit_proven,
            )
            return {"settled": False, "reason": "waiting_for_evidence", "evidence_revision": revision,
                    "evidence_kind": kind, "evidence_ref": ref}

        generation = row["attempt_generation"]
        changed = conn.execute(
            "UPDATE agent_runs SET status=? WHERE agent_run_id=? AND status='unknown' "
            "AND current_attempt_id=? AND current_attempt_generation=?",
            (status, agent_run_id, attempt_id, generation),
        ).rowcount
        if changed != 1:
            return {"settled": False, "reason": "stale_attempt"}
        changed = conn.execute(
            "UPDATE agent_attempts SET status=? WHERE attempt_id=? AND agent_run_id=? "
            "AND attempt_generation=? AND status='unknown'",
            (status, attempt_id, agent_run_id, generation),
        ).rowcount
        if changed != 1:
            raise RuntimeConflictError("退出 runner 的 attempt 状态已改变，整笔收口将回滚")
        _cancel_unstarted_tool_operations(conn, agent_run_id=agent_run_id, attempt_id=attempt_id, now=now)
        conn.execute(
            "DELETE FROM resource_locks WHERE canonical_scope=? AND attempt_id=?",
            (exec_lock_scope(agent_run_id), attempt_id),
        )
        conn.execute(
            "INSERT INTO runtime_events(event_id, event_type, attempt_id, agent_run_id, "
            "task_run_id, payload_json, created_at) VALUES(?, 'agent_run.completed', ?, ?, ?, ?, ?)",
            (event_id, attempt_id, agent_run_id, row["task_run_id"],
             json.dumps({**(payload or {}), "settled_from": "unknown", "settled_status": status},
                        ensure_ascii=False), now),
        )
        return {"settled": True, "event_id": event_id, "attempt_id": attempt_id}

    # LLM: 此入口只结束一次 TaskRun 的执行生命周期；不得顺带关闭长期 Task，
    # 也不得从模型正文、验收文案或产物质量推导机器终态。
    # 函数用途: 把已由执行层确认的运行结果幂等写入 TaskRun，并留下关闭事件。
    def settle_task_run_terminal(
        self,
        *,
        task_run_id: str,
        task_id: str = "",
        status: str = "cancelled",
        operator: str = "",
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, object]:
        """将一次 TaskRun 执行投影到终态，供发现层账本自愈。

        Task 是可长期续做的工作身份，本方法只结束当前 TaskRun；它不关闭
        Task，也不读取模型正文、验收清单或产物质量。closed_at=0 才写
        （CAS 幂等，并发/重放以第一次为准）；同时写 task_run.closed 事件，
        与 agent_run.completed 对称可审计。
        """
        if str(status or "").strip() not in AGENT_RUN_TERMINAL_STATUSES:
            return {"settled": False, "reason": "invalid_status"}
        now = time.time() if now is None else now
        with self.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE task_runs SET status = ?, closed_at = ?, updated_at = ? "
                "WHERE task_run_id = ? AND closed_at = 0",
                (status, now, now, task_run_id),
            )
            if cur.rowcount == 0:
                return {"settled": False, "reason": "already_terminal"}
            self._append_event_conn(
                conn,
                event_type="task_run.closed",
                attempt_id="",
                agent_run_id="",
                task_run_id=task_run_id,
                payload={
                    "status": status,
                    "task_id": task_id,
                    "operator": str(operator or ""),
                    "reason": str(reason or ""),
                },
            )
        return {"settled": True, "closed_at": now}

    # LLM: RuntimeDB 仅在主根终态且整树终态/静止后关闭 TaskRun；静止只取 attempt 与锁事实，可由后续 create_attempt 重开，禁止读取模型正文判结案。
    # Conversation completion may close a TaskRun only after every AgentRun in its
    # exact tree is terminal or quiescent; the root AgentRun status supplies the execution
    # outcome and must itself be terminal. Quiescence is decided by
    # _quiescent_nonterminal_agent_runs from runtime facts only (attempt terminal, no exec
    # lock) and is reversible: a later create_attempt reopens the TaskRun via
    # _reopen_task_run_for_attempt_conn. Never inspect canonical links, model prose or task quality here.
    # 函数用途: 在普通会话任务已经结构化结束后，确认整棵代理树都已结束或静止，再原子关闭本次执行并留下静止子 run 证据。
    def settle_task_run_if_agent_tree_terminal(
        self,
        *,
        task_run_id: str,
        task_id: str = "",
        operator: str = "",
        reason: str = "",
        now: float | None = None,
        try_commit_guard: Callable[[], AbstractContextManager[bool]] | None = None,
        require_latest_terminal_main: bool = False,
    ) -> dict[str, object]:
        """可选提交门只尝试取锁，核对外部事实，持锁到本次事务提交。"""
        selected_run = str(task_run_id or "").strip()
        if not selected_run:
            return {"settled": False, "reason": "missing_task_run"}
        now = time.time() if now is None else now
        with self.transaction() as conn:
            if try_commit_guard is None:
                conn.execute("BEGIN IMMEDIATE")
            else:
                try:
                    with sqlite_attempt_busy_timeout(conn, 0):
                        conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    if classify_sqlite_operational_error(error) != "bounded_backoff":
                        raise
                    return {"settled": False, "reason": "task_run_writer_busy"}
            task_run = conn.execute(
                "SELECT task_id, closed_at FROM task_runs WHERE task_run_id = ?",
                (selected_run,),
            ).fetchone()
            if task_run is None:
                return {"settled": False, "reason": "no_such_task_run"}
            recorded_task_id = str(task_run["task_id"] or "")
            if str(task_id or "").strip() not in {"", recorded_task_id}:
                return {"settled": False, "reason": "task_mismatch"}
            if float(task_run["closed_at"] or 0.0) > 0:
                return {"settled": False, "reason": "already_terminal"}
            if require_latest_terminal_main:
                main = self._main_agent_run_for_task_conn(conn, recorded_task_id)
                if main is None or main["status"] not in AGENT_RUN_TERMINAL_STATUSES:
                    return {"settled": False, "reason": "latest_main_not_terminal"}
            agents = conn.execute(
                "SELECT ar.agent_run_id, ar.parent_agent_run_id, ar.status, aa.status AS attempt_status "
                "FROM agent_runs ar LEFT JOIN agent_attempts aa ON aa.attempt_id = ar.current_attempt_id "
                "WHERE ar.task_run_id = ? ORDER BY ar.created_at, ar.agent_run_id",
                (selected_run,),
            ).fetchall()
            if not agents:
                return {"settled": False, "reason": "no_agent_runs"}
            if _task_tree_has_unsettled_effects(conn, selected_run):
                return {"settled": False, "reason": "execution_effect_unknown"}
            if any(str(row["attempt_status"] or "") == "unknown" for row in agents):
                return {"settled": False, "reason": "agent_tree_active"}
            quiescent = _quiescent_nonterminal_agent_runs(conn, agents)
            if quiescent is None:
                return {"settled": False, "reason": "agent_tree_active"}
            roots = [row for row in agents if not str(row["parent_agent_run_id"] or "")]
            if len(roots) != 1:
                return {"settled": False, "reason": "invalid_agent_tree"}
            root_status = str(roots[0]["status"] or "")
            with (nullcontext(True) if try_commit_guard is None else try_commit_guard()) as verified:
                if not verified:
                    conn.rollback()
                    return {"settled": False, "reason": "task_run_commit_guard_unavailable"}
                cur = conn.execute(
                    "UPDATE task_runs SET status = ?, closed_at = ?, updated_at = ? "
                    "WHERE task_run_id = ? AND closed_at = 0",
                    (root_status, now, now, selected_run),
                )
                if cur.rowcount == 0:
                    return {"settled": False, "reason": "already_terminal"}
                self._append_event_conn(
                    conn,
                    event_type="task_run.closed",
                    attempt_id="",
                    agent_run_id="",
                    task_run_id=selected_run,
                    payload={
                        "status": root_status,
                        "task_id": recorded_task_id,
                        "operator": str(operator or ""),
                        "reason": str(reason or ""),
                        "root_agent_run_id": str(roots[0]["agent_run_id"] or ""),
                        "agent_run_count": len(agents),
                        # 结构化证据：靠“attempt 终态且无执行锁”而不是 run 终态被算作结束的子 run。
                        "quiescent_agent_run_count": len(quiescent),
                        "quiescent_agent_run_ids": list(quiescent),
                    },
                )
                if try_commit_guard is not None:
                    conn.commit()
        return {"settled": True, "closed_at": now, "status": root_status}

    # ------------------------------------------- R1-03 收口矩阵 + 孤儿兜底
    # LLM: 这里只依据 tool operation 的结构化执行事实分类；UNKNOWN/EXECUTING
    # 必须停手，业务完成度和最终答复由模型主链处理。
    # 函数用途: 判断一次尝试能否安全归为完成、失败、取消或暂不裁决。
    def classify_attempt_closeout(self, attempt_id: str) -> str | None:
        """R1-03 收口矩阵五档（v5，纯结构化 op 状态分类）。

          - 无 op 痕迹          → 'cancelled'（纯账本收口，无副作用可证明）
          - 全 SUCCEEDED/CANCELLED → 'done'
          - 效果均已确定且含 FAILED → 'failed'
          - 含未决效果           → None（停手，绝不自动裁决——可能已生效，
            结果不可知，无法证明零副作用）
          - CLAIMED 且 handler_started_at=0 → 未启动（not_started，G.5
            CANCELLED 语义：副作用可证明未发生）→ 不阻塞收口
        2026-08-15 真机根因（3×3 cell2 两轮同构）：模型输出未闭合
        [TOOL_CALL] 坏块（TOOL_CALL_UNCLOSED）→ 整轮零执行（J.5 安全设计）
        → 该轮 op 停在 CLAIMED 且从未启动（45/45 实证 handler_started_at=0）
        → 旧逻辑把它与可能已生效的 EXECUTING/UNKNOWN 同等判 None → 收口
        标 TOOL_OPERATION_OUTCOME_UNKNOWN → 任务 failed。未启动 op 的
        副作用可证明未发生，不该拖死可续跑任务。
        这里只裁决 attempt 的客观执行痕迹；最终回复和投递走各自现有主链，
        不再经过已退休的机器验收合同。
        """
        with self._runtime_connection() as conn:
            attempt = conn.execute(
                "SELECT * FROM agent_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if attempt is None:
                return None
            rows = conn.execute(
                "SELECT status, handler_started_at, outcome_json FROM tool_operations "
                "WHERE attempt_id = ?", (attempt_id,),
            ).fetchall()
        if not rows:
            return "cancelled"
        terminal = "done"
        for op in rows:
            effect = _operation_effect(op)
            if effect in {SETTLEMENT_UNKNOWN, SETTLEMENT_PARTIAL}:
                return None
            if op["status"] == OP_FAILED or effect == SETTLEMENT_FAILED:
                terminal = "failed"
        return terminal

    # LLM: RuntimeDB 只将 running attempt CAS 为 unknown 并追加事件，不释放执行锁、不改 run/task，也不触发续跑；写入失败返回 False 仍保守停手。
    # 函数用途: 为执行者死亡且结果不明的单轮执行记录未知终态，等待显式恢复。
    def _mark_attempt_unknown(
        self, attempt_id: str, agent_run_id: str, *, reason: str, operator: str
    ) -> bool:
        """attempt 标结构化 unknown 终态（CAS 幂等，单事务）。

        2026-08-15 双席核对点3/证据4: 执行者死亡 + 结果不可知 → attempt
        层终态标记 (status='unknown' + ended_at), 绝不等同 failed(已知失败),
        也绝不触发自动续跑(执行权锁保留 + create_attempt 的 unknown 闸
        fail-closed 拒绝——recovered 前任何自动拉起都会撞 RuntimeConflictError)。
        四层保持分开: 只动 agent_attempts, run/task 层状态不落账。
        """
        now = time.time()
        try:
            with self.transaction() as conn:
                cur = conn.execute(
                    "UPDATE agent_attempts SET status = ?, ended_at = ? "
                    "WHERE attempt_id = ? AND status = 'running'",
                    (ATTEMPT_STATUS_UNKNOWN, now, attempt_id),
                )
                if cur.rowcount == 0:
                    return False  # 已被其他路径终态化, 幂等跳过
                self._append_event_conn(
                    conn,
                    event_type="attempt_unknown_terminal",
                    attempt_id=attempt_id,
                    agent_run_id=agent_run_id,
                    payload={
                        "status": ATTEMPT_STATUS_UNKNOWN,
                        "reason": str(reason or ""),
                        "operator": str(operator or ""),
                        "hint": "执行者死亡且结果不可知, 自动回收停手; 执行权锁保留, "
                                "恢复器须显式 recover_attempt_unknown 核对后释放",
                    },
                )
            return True
        except Exception:  # noqa: BLE001 标记尽力而为, 不改变 fail-closed 语义
            return False

    # LLM: RuntimeDB 孤儿候选需锁超宽限、run 合法非终态且 PID/start 持主死亡；查询不回收，调用回收入口时仍须复核。
    # 函数用途: 列出可能遗留的执行锁，供恢复器逐条核对，不把租约过期当死亡。
    def find_orphaned_attempts(
        self,
        *,
        now: float | None = None,
        grace_seconds: int | None = None,
    ) -> list[sqlite3.Row]:
        """R1-03 孤儿 attempt 兜底：执行权锁过期超出宽限期且 run 非终态。

        判据（v5 四件套之 1/3）：锁 lease_expires_at < now-grace（grace 默认
        2×lease）、PID/start token 明确证明持主已死，且 run status ∈
        {''/created}。lease 过期但进程仍活不是孤儿；run 已终态的残留锁也不
        重复收口。
        """
        from ..settings.defaults import default_config_int

        now = time.time() if now is None else now
        limit = default_config_int("retention_scan_slice_entries")
        orphans: list[sqlite3.Row] = []
        after = ""
        while after is not None:
            page, after = self.find_orphaned_attempts_page(
                now=now, after=after, limit=limit, deadline=None, grace_seconds=grace_seconds,
            )
            orphans.extend(page)
        return orphans

    def find_orphaned_attempts_page(
        self, *, now: float, after: str, limit: int, deadline: float | None,
        grace_seconds: int | None = None,
    ) -> tuple[list[sqlite3.Row], str | None]:
        """按执行锁的唯一 scope 有界寻址，续点覆盖已核对但无需回收的锁。"""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit 必须为正整数")
        if deadline is not None and time.monotonic() >= deadline:
            return [], after
        grace = max(0, int(grace_seconds or EXEC_LOCK_GRACE_SECONDS))
        prefix = EXEC_LOCK_SCOPE_PREFIX
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        orphans: list[sqlite3.Row] = []
        with self._runtime_connection() as conn:
            with closing(conn.execute(
                "SELECT * FROM resource_locks WHERE canonical_scope>? AND canonical_scope<? "
                "ORDER BY canonical_scope LIMIT ?",
                (max(prefix, after), upper, limit + 1),
            )) as cursor:
                for index, lock in enumerate(cursor):
                    if index >= limit or (deadline is not None and time.monotonic() >= deadline):
                        return orphans, after
                    after = lock["canonical_scope"]
                    if lock["lease_expires_at"] >= now - grace:
                        continue
                    run = conn.execute(
                        "SELECT status FROM agent_runs WHERE agent_run_id = ?",
                        (after.removeprefix(prefix),),
                    ).fetchone()
                    if run is None or str(run["status"] or "") not in RUN_STATUS_LEGACY_CREATED:
                        continue
                    if not holder_is_alive(int(lock["pid"] or 0), str(lock["start_token"] or "")):
                        orphans.append(lock)
        return orphans, None

    # LLM: RuntimeDB 显式孤儿回收重复核持主死亡；未知外部副作用或工具结果只追加阻塞事件并标 unknown 保锁，已知终态才复用 settle_agent_run 收口。
    # 函数用途: 安全处理一轮孤儿执行，结果不可核实时停止自动回收而保留恢复证据。
    def reclaim_orphaned_attempt(
        self,
        attempt_id: str,
        *,
        operator: str,
        reason: str = "orphan_reclaim",
    ) -> dict[str, Any]:
        """R1-03 显式回收孤儿 attempt（人工/恢复器入口，普通 wake 不构成）。

        判 failed 前置副作用门（v5 四件套之 4）：attempt 有外部副作用 op
        且无 effect_key（无法验证幂等）→ 拒自动判 failed，交人工
        （fail-closed——外部副作用结果不可知时绝不自动收口）。

        回收动作 = settle_agent_run（终态集校验 + stale 闸 + 终态释放锁
        全部复用；run 非终态才可能成功——CAS 以第一次为准）。
        """
        now = time.time()
        with self._runtime_connection() as conn:
            lock = conn.execute(
                "SELECT * FROM resource_locks WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if lock is None:
                return {"reclaimed": False, "reason": "no_exec_lock"}
            # LLM: 扫描与回收入口必须重复同一双条件，避免扫描后 holder 仍活
            # 却因 lease 单独过期被收口。显式调用也不能绕过死亡证明。
            # 函数用途: 只有超宽限期并确认进程死亡的锁才进入孤儿裁决。
            if not self._lock_is_takeoverable(lock, now):
                return {"reclaimed": False, "reason": "lock_active"}
            # 幂等闭环(2026-08-15): attempt 已标 unknown/recovered 终态 →
            # 不再重复扫描/重复标/重复写事件(孤儿回收每 ~5 分钟一趟)。
            attempt_row = conn.execute(
                "SELECT status FROM agent_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if attempt_row is not None and \
                    str(attempt_row["status"] or "") in _ATTEMPT_TERMINAL_STATUSES:
                return {"reclaimed": False, "reason": "already_terminal"}
            rows = conn.execute(
                "SELECT outcome_json FROM tool_operations WHERE attempt_id = ? "
                "AND status IN ('EXECUTING', 'CLAIMED', 'UNKNOWN')",
                (attempt_id,),
            ).fetchall()
        for op in rows:
            try:
                payload = json.loads(op["outcome_json"])
            except (TypeError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict) and payload.get("side_effect") is True \
                    and not str(payload.get("effect_key") or "").strip():
                # 问题C(2026-08-14 真机实证): 副作用门拦截曾是静默的——attempt
                # 永卡 running 且无任何可见信号(第3轮复刻任务卡死 30 分钟无感知)。
                # 拦截转可见: 写 runtime_events 审计事件, owner/恢复器可发现并
                # 人工处理; 不改 fail-closed 语义(外部副作用结果不可知时绝不
                # 自动收口, 安全意图保持)。
                # 幂等(双席复核 seq1947): 同 attempt+reason 只写一次, 防
                # 每 ~5 分钟扫描周期重复刷事件。
                try:
                    with self._runtime_connection() as reader:
                        already = reader.execute(
                            "SELECT 1 FROM runtime_events WHERE event_type = 'orphan_reclaim_blocked' "
                            "AND attempt_id = ? AND payload_json LIKE ? LIMIT 1",
                            (attempt_id, "%\"reason\": \"side_effect_gate\"%"),
                        ).fetchone()
                    if already is None:
                        self.append_event(
                            event_type="orphan_reclaim_blocked",
                            attempt_id=attempt_id,
                            agent_run_id=str(lock["canonical_scope"] or "").removeprefix(
                                EXEC_LOCK_SCOPE_PREFIX
                            ),
                            payload={
                                "reason": "side_effect_gate",
                                "operator": str(operator or ""),
                                "hint": "attempt 有外部副作用且无 effect_key, 自动回收被拒; "
                                        "请人工核对后处理",
                            },
                        )
                except Exception:
                    pass  # 事件写入尽力而为, 不改变拦截语义
                # 2026-08-15 双席核对点3: 拦截转结构化终态——attempt 标 unknown
                # + 执行权锁保留(外部副作用未核实, 锁防并发写; create_attempt
                # 的 unknown 闸拦自动接管), 人工 recover 核对副作用后才释放。
                marked = self._mark_attempt_unknown(
                    attempt_id,
                    str(lock["canonical_scope"] or "").removeprefix(EXEC_LOCK_SCOPE_PREFIX),
                    reason="side_effect_gate",
                    operator=operator,
                )
                return {"reclaimed": False, "reason": "side_effect_gate",
                        "marked_unknown": marked}
        run = self.get_attempt(attempt_id)
        if run is None:
            return {"reclaimed": False, "reason": "no_such_attempt"}
        closeout = self.classify_attempt_closeout(attempt_id)
        if closeout is None:
            # 2026-08-15 真机(verify-mr4 attempt-10 僵尸坐实): UNKNOWN op
            # fail-closed 拒自动裁决是安全设计(结果不可知绝不盲判), 但此前
            # 此路径静默返回——attempt 永久 running 且无任何可见信号(问题C
            # 只补了 side_effect_gate 的可见性, 漏了 nonterminal_ops)。
            # 补可见: 写 runtime_events 审计事件, owner/恢复器可发现并人工
            # 处理(长期助手 同款 unknown 语义: 执行者死亡、副作用是否发生
            # 未知——诚实标注而非永久 running)。
            # 幂等(双席复核 seq1947 核对点2): 同 attempt+reason 的 blocked
            # 事件只写一次——孤儿回收每 ~5 分钟一趟, 不幂等会每周期刷一条
            # 重复事件污染账本。已有同型事件 → 跳过本次写入。
            try:
                with self._runtime_connection() as reader:
                    already = reader.execute(
                        "SELECT 1 FROM runtime_events WHERE event_type = 'orphan_reclaim_blocked' "
                        "AND attempt_id = ? AND payload_json LIKE ? LIMIT 1",
                        (attempt_id, "%\"reason\": \"nonterminal_ops\"%"),
                    ).fetchone()
                if already is None:
                    self.append_event(
                        event_type="orphan_reclaim_blocked",
                        attempt_id=attempt_id,
                        agent_run_id=str(lock["canonical_scope"] or "").removeprefix(
                            EXEC_LOCK_SCOPE_PREFIX
                        ),
                        payload={
                            "reason": "nonterminal_ops",
                            "operator": str(operator or ""),
                            "hint": "attempt 含结果未知(UNKNOWN)工具操作, 自动回收被拒; "
                                    "执行者可能已消失但副作用状态不可知——请人工核对后处理",
                        },
                    )
            except Exception:
                pass  # 事件写入尽力而为, 不改变拦截语义
            # 2026-08-15 双席核对点3: 拦截转结构化终态——attempt 标 unknown
            # + 执行权锁保留(UNKNOWN op 结果不可知; create_attempt 的 unknown
            # 闸拦自动接管——recovered 前该 run 不会被自动拉起续跑)。
            marked = self._mark_attempt_unknown(
                attempt_id,
                str(run["agent_run_id"] or ""),
                reason="nonterminal_ops",
                operator=operator,
            )
            return {"reclaimed": False, "reason": "nonterminal_ops",
                    "marked_unknown": marked}
        result = self.settle_agent_run(
            agent_run_id=str(run["agent_run_id"]),
            status=closeout,
            attempt_id=attempt_id,
            payload={"status": closeout, "reason": reason,
                     "operator": str(operator or "")},
        )
        if not result.get("settled"):
            return {"reclaimed": False, "reason": result.get("reason", "settle_failed")}
        return {"reclaimed": True, "status": closeout, "attempt_id": attempt_id}

    # LLM: 这是 unknown 执行权的唯一人工出口（会话里由 /recover 调用，处置值取 ATTEMPT_EFFECT_DISPOSITIONS）；恢复 current attempt 时必须同时
    # 恢复 startup recovery 写入的 unknown run，并只释放该 attempt 自己的锁。
    # 函数用途: 人工核对副作用处置后恢复同一主链，使保留的事件可以重新调度。
    def recover_attempt_unknown(
        self,
        attempt_id: str,
        *,
        operator: str,
        effect_disposition: str = "confirmed_noop",
        reason: str = "",
    ) -> dict[str, Any]:
        """人工核对后的显式恢复（2026-08-15 双席证据4）：unknown → recovered。

        UNKNOWN 终态的 attempt 只有这一条出口：恢复器（人/监督者）核对外部
        副作用处置后显式调用——事务内 CAS（status='unknown' → 'recovered'）
        成功才释放执行权锁（UNIQUE scope 允许新 attempt 挂载）+ 写
        attempt_recovered 审计事件（含 operator/effect_disposition/reason）。
        非 unknown 状态/已 recovered → 拒绝（幂等，不重复删锁/写事件）。
        effect_disposition 结构化值：confirmed_noop(已核实无副作用) /
        recorded(副作用已人工入账) / abandoned(副作用丢弃接受)。禁 NL 判定。
        """
        if str(effect_disposition or "") not in ATTEMPT_EFFECT_DISPOSITIONS:
            return {"recovered": False, "reason": "invalid_effect_disposition"}
        with self.transaction() as conn:
            return _recover_unknown_attempt_conn(
                self,
                conn,
                attempt_id=attempt_id,
                operator=operator,
                effect_disposition=effect_disposition,
                reason=reason,
            )

    # LLM: /recover 的只读投影；只列结构化状态可能已生效的操作（EXECUTING/UNKNOWN，或已启动的
    # CLAIMED），不读 outcome 正文、不改任何行。结果顺序按创建时间，供用户核对后再显式恢复。
    # 函数用途: 列出某个执行轮里结果尚未确认的工具操作（工具名、状态、开始时间）。
    def unsettled_attempt_operations(self, attempt_id: str) -> list[dict[str, Any]]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT operation_id, operation_type, status, handler_started_at, created_at "
                "FROM tool_operations WHERE attempt_id = ? AND (status IN (?, ?) "
                "OR (status = ? AND handler_started_at > 0)) ORDER BY created_at",
                (str(attempt_id or ""), OP_EXECUTING, OP_UNKNOWN, OP_CLAIMED),
            ).fetchall()
        return [
            {
                "operation_id": str(row["operation_id"] or ""),
                "operation_type": str(row["operation_type"] or ""),
                "status": str(row["status"] or ""),
                "handler_started_at": float(row["handler_started_at"] or 0),
            }
            for row in rows
        ]

    def attempt_has_uncertain_operation_effects(self, attempt_id: str) -> bool:
        """旧终态操作也可能保存未知或部分效果；用原效果解释器核当前 attempt。"""
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT status, handler_started_at, outcome_json FROM tool_operations "
                "WHERE attempt_id=? AND status IN (?,?)",
                (attempt_id, OP_SUCCEEDED, OP_FAILED),
            )
            return any(_operation_effect(row) in {SETTLEMENT_UNKNOWN, SETTLEMENT_PARTIAL} for row in rows)

    # -------------------------------------------------------- wake_queue
    # LLM: 调度唤醒字条(2026-08-17 扫描治理 owner 拍板)——"任务自己留的闹钟"。
    # 每任务一行待醒字条(upsert 幂等); hot tick 只 pop 到期行(索引查询);
    # 事件(用户消息/子代理完成)可提前置醒; woke 后由消费者核任务档案再拉
    # 起, 档案证明已终结 → 清行(僵尸即清, 不累积)。
    # LLM: 同id重排claimed字条显式撤回旧lease并回pending；旧消费者必须整行CAS complete/release，不能删新责任。
    # 函数用途: 保存任务原唯一唤醒字条，使新安排不用等待旧消费者lease。
    @_notify_wake_writer
    def upsert_wake(
        self,
        *,
        root_task_id: str,
        next_due_at: float,
        kind: str = "sleep",
        root_run_id: str = "",
        root_thread_id: str = "",
    ) -> sqlite3.Row:
        """写/更新一个任务的唤醒字条(同一任务只保留一条待醒行)。"""
        now = time.time()
        with self._runtime_connection() as conn:
            row = conn.execute(
                "SELECT wake_id FROM wake_queue WHERE root_task_id = ? "
                "AND status != 'woke' ORDER BY created_at DESC LIMIT 1",
                (str(root_task_id),),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE wake_queue SET next_due_at = ?, kind = ?, "
                    "root_run_id = ?, root_thread_id = ?, updated_at = ?, "
                    "status = CASE WHEN status='claimed' THEN 'pending' ELSE status END, "
                    "lease_until = CASE WHEN status='claimed' THEN 0 ELSE lease_until END "
                    "WHERE wake_id = ?",
                    (
                        float(next_due_at), str(kind), str(root_run_id),
                        str(root_thread_id), now, str(row["wake_id"]),
                    ),
                )
                conn.commit()
                return conn.execute(
                    "SELECT * FROM wake_queue WHERE wake_id = ?",
                    (str(row["wake_id"]),),
                ).fetchone()
            wake_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO wake_queue(wake_id, root_task_id, root_run_id, "
                "root_thread_id, kind, next_due_at, status, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    wake_id, str(root_task_id), str(root_run_id),
                    str(root_thread_id), str(kind), float(next_due_at), now, now,
                ),
            )
            conn.commit()
            return conn.execute(
                "SELECT * FROM wake_queue WHERE wake_id = ?", (wake_id,)
            ).fetchone()

    # LLM: RuntimeDB 在原连接事务中选 due pending 并标 claimed、写五分钟租约后提交；不是删除，也不代表 runner 已启动，修改须联查消费失败重试。
    # 函数用途: 领取一批到期唤醒字条，留在库中直到完成或释放。
    @_notify_wake_writer
    def pop_due_wakes(self, *, now: float, limit: int = 64) -> list[dict[str, Any]]:
        """取出到期的待醒字条(CAS 标 claimed, 防双叫); 只索引查询不翻目录。

        WK-INT(2026-08-20): 一次性闹钟 → 持久化状态机。到期行置 claimed 并
        带 lease_until(消费方在 lease 内执行, 失败 release 回 pending 重试,
        进程崩溃后 lease 过期由 reclaim_expired_wakes 回收)——wake 不再
        "pop 即没", 失败可重试、崩溃可恢复。选+标在同一事务内完成。"""
        current = float(now)
        lease_until = current + 300.0  # 5 分钟执行窗(与调度 tick 周期匹配)
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM wake_queue WHERE status = 'pending' "
                "AND next_due_at <= ? AND retry_after <= ? "
                "ORDER BY next_due_at LIMIT ?",
                (current, current, int(limit)),
            ).fetchall()
            if rows:
                ids = [str(row["wake_id"]) for row in rows]
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE wake_queue SET status = 'claimed', woke_at = ?, "
                    f"lease_until = ? WHERE wake_id IN ({placeholders}) "
                    f"AND status = 'pending'",
                    (current, lease_until, *ids),
                )
                conn.commit()
            popped = [dict(row) for row in rows]
            for item in popped:
                item["status"] = "claimed"
                item["woke_at"] = current
                item["lease_until"] = lease_until
            return popped

    # LLM: RuntimeDB 完成 wake 会按 ID 删除并提交，调用方先证明已启动/确认终结；删除结果不等于任务成功。
    # 函数用途: 移除已处理的持久唤醒字条，返回是否实际删除。
    @_notify_wake_writer
    def complete_wake(self, wake_id: str) -> bool:
        """字条处理完毕(任务已拉起/已确认终结)——删除该行(终态无保留价值)。"""
        with self._runtime_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM wake_queue WHERE wake_id = ?", (str(wake_id),)
            )
            conn.commit()
            return cursor.rowcount > 0

    # LLM: RuntimeDB 仅将 claimed wake 退回 pending，持久化重试点、次数与截断错误后提交；不丢字条，不自动调度本次执行。
    # 函数用途: 处理失败或限流后归还唤醒字条，供后续按退避时间重试。
    @_notify_wake_writer
    def release_wake(
        self,
        wake_id: str,
        *,
        retry_after: float,
        last_error: str = "",
    ) -> bool:
        """WK-INT: 执行失败/429 限流 → 回 pending 并设重试点(带退避)。

        不丢 wake: 失败保留记录, retry_after 之后重新 due。attempt_count
        累计供审计/退避升级。"""
        current = time.time()
        with self._runtime_connection() as conn:
            cursor = conn.execute(
                "UPDATE wake_queue SET status = 'pending', retry_after = ?, "
                "attempt_count = attempt_count + 1, last_error = ?, "
                "updated_at = ? WHERE wake_id = ? AND status = 'claimed'",
                (float(retry_after), str(last_error)[:500], current, str(wake_id)),
            )
            conn.commit()
            return cursor.rowcount > 0

    # LLM: RuntimeDB 回收已过租约 claimed wake，写 pending、次数和一秒后重试点并提交；无候选不写，不重放模型或工具。
    # 函数用途: 将崩溃消费者遗留的唤醒字条重新放回等待队列。
    @_notify_wake_writer
    def reclaim_expired_wakes(self, *, now: float) -> int:
        """WK-INT: 崩溃/卡死回收——claimed 但 lease 过期的行回 pending 重试。"""
        current = float(now)
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT wake_id FROM wake_queue WHERE status = 'claimed' "
                "AND lease_until < ?",
                (current,),
            ).fetchall()
            if not rows:
                return 0
            ids = [str(row["wake_id"]) for row in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE wake_queue SET status = 'pending', retry_after = ?, "
                f"attempt_count = attempt_count + 1, "
                f"last_error = 'lease_expired_reclaim', updated_at = ? "
                f"WHERE wake_id IN ({placeholders}) AND status = 'claimed'",
                (current + 1.0, current, *ids),
            )
            conn.commit()
            return len(ids)

    # LLM: 一期候选①的便宜判据：一条只读连接 + 一条合并 EXISTS 查询，两个 EXISTS 的条件与
    #   reclaim_expired_wakes / pop_due_wakes 的 WHERE 逐字相同（改 WHERE 必须同步这里，
    #   一致性由 tests/test_background_tick_cheap_checks.py 锁住）。为假 ⇒ 两个写操作的
    #   SELECT 都不可能选出行 ⇒ 两步都可安全跳过；为真或报错 ⇒ 调用方照常执行原两步
    #   （宁多查不漏查）。只读：不 BEGIN IMMEDIATE、不写、不 commit，不改变任何状态。
    # 函数用途: 判断 wake_queue 里有没有需要回收或消费的行，供后台拍省掉两个写事务。
    def wakes_need_attention(self, *, now: float) -> bool:
        current = float(now)
        with self._read_leaf() as conn:
            row = conn.execute(
                "SELECT (EXISTS(SELECT 1 FROM wake_queue WHERE status = 'claimed' AND lease_until < ?)) "
                "OR (EXISTS(SELECT 1 FROM wake_queue WHERE status = 'pending' "
                "AND next_due_at <= ? AND retry_after <= ?))",
                (current, current, current),
            ).fetchone()
        return bool(row[0]) if row is not None else True

    # LLM: RuntimeDB 按 root_task_id 删除该任务全部 wake 并提交，不区分 pending/claimed；调用方须先通过终止或接管准入。
    # 函数用途: 清掉已终止任务的后续唤醒字条，返回实际删除行数。
    @_notify_wake_writer
    def cancel_wakes_for_task(self, root_task_id: str) -> int:
        """任务终止/接管时清掉它的全部字条, 返回删除行数。"""
        with self._runtime_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM wake_queue WHERE root_task_id = ?",
                (str(root_task_id),),
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    # LLM: RuntimeDB 对账查询只投影 pending 行并受 limit 限制，不证明均已到期、也不领取；消费应走原 due 入口。
    # 函数用途: 读取待唤醒字条清单，供等待名单与任务档案对账。
    def list_pending_wakes(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        """当前待醒字条清单(对账用: 同步"等待者名单"与任务档案)。"""
        with self._read_leaf() as conn:
            rows = conn.execute(
                "SELECT * FROM wake_queue WHERE status = 'pending' LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(row) for row in rows]

    # LLM: RuntimeDB 按 claimed 与 woke_at 超时投影候选，不自行删除或证明任务死亡；消费者仍须查准确任务状态。
    # 函数用途: 找出领取后长时间未完成的唤醒字条，供对账修复检查。
    def stale_wakes(self, *, now: float, woke_timeout_seconds: float) -> list[dict[str, Any]]:
        """claimed 超过超时仍未 complete 的字条(叫了没人干完)——僵尸候补,
        消费者逐条核任务档案后清行。WK-INT: 状态机化后 claimed 取代 woke。"""
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM wake_queue WHERE status = 'claimed' AND woke_at > 0 "
                "AND woke_at <= ?",
                (float(now) - float(woke_timeout_seconds),),
            ).fetchall()
            return [dict(row) for row in rows]

    # -------------------------------------------------------- RuntimeEvents
    # LLM: RuntimeDB 公共事件入口独立插入并提交 append-only 事件，再回读结构化结果；必须由调用方提供真实 attempt/run 绑定，正文不驱动状态。
    # 函数用途: 保存一条可追溯到执行轮的运行事件，并返回事件投影。
    def append_conflict_once(self, *, agent_run_id: str, attempt_id: str,
                             source_generation: str, reason: str, task_id: str) -> None:
        """原事件表确定性身份去重；代次变化后允许记录新诊断。"""
        import hashlib

        payload = {"reason": "ledger_stale_after_terminal", "reason_code": reason,
                   "task_id": task_id, "source": "unfinished_task_ids",
                   "source_generation": source_generation}
        identity = json.dumps([agent_run_id, attempt_id, reason, source_generation], separators=(",", ":"))
        event_id = "ledger-conflict-" + hashlib.sha256(identity.encode()).hexdigest()
        with self._runtime_connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,"
                "task_run_id,payload_json,created_at) VALUES (?,'status_conflict',?,?, '',?,?)",
                (event_id, attempt_id, agent_run_id, json.dumps(payload), time.time()))
            conn.commit()

    def append_event(
        self,
        *,
        event_type: str,
        attempt_id: str,
        agent_run_id: str,
        task_run_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> sqlite3.Row:
        """append-only 权威事件（A.3/A.8：每事件追到具体 attempt）。"""
        event_id = uuid.uuid4().hex
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT INTO runtime_events(event_id, event_type, attempt_id, agent_run_id,
                                          task_run_id, payload_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    event_type,
                    attempt_id,
                    agent_run_id,
                    task_run_id,
                    json.dumps(payload or {}, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.commit()
        return conn_row_to_event(self._fetch_event(event_id))

    # LLM: RuntimeDB 只按准确 event_id 读取事件行，缺失保持 None；与 append_event 的提交后回读配套，不自行补写。
    # 函数用途: 取得已保存的单条权威事件原始数据库行。
    def _fetch_event(self, event_id: str) -> sqlite3.Row | None:
        with self._read_leaf() as conn:
            return conn.execute(
                "SELECT * FROM runtime_events WHERE event_id = ?", (event_id,)
            ).fetchone()

    # LLM: 只读同一 agent_run 下的事件（跨 attempt 共享），event_type 为空时不过滤。窗口取**最新的** limit 条再按 seq 升序返回：
    #   每次工具完成都会追加事件，长运行超过窗口时丢掉最旧的，最新事实（新鲜度、收尾事件）永远在窗口内。
    # 函数用途: 列出一个权威 AgentRun 的最近事件流（升序）。
    def events_for_agent_run(self, agent_run_id: str, *, event_type: str = "", limit: int = 2000) -> list[dict[str, Any]]:
        with self._read_leaf() as conn:
            if event_type:
                rows = conn.execute(
                    "SELECT * FROM (SELECT * FROM runtime_events WHERE agent_run_id = ? AND event_type = ? "
                    "ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
                    (agent_run_id, event_type, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM (SELECT * FROM runtime_events WHERE agent_run_id = ? ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
                    (agent_run_id, int(limit)),
                ).fetchall()
        return [conn_row_to_event(row) for row in rows]

    # LLM: 同上，窗口取最新的 limit 条再升序：读者按 reversed() 找最后的收尾事件（如 agent_run.completed）时，不会因为工具事件
    #   变多而把它挤出窗口。
    # 函数用途: 列出一个 attempt 的最近事件流（升序）。
    def events_for_attempt(self, attempt_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
        with self._read_leaf() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (SELECT * FROM runtime_events WHERE attempt_id = ?
                ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC
                """,
                (attempt_id, int(limit)),
            ).fetchall()
        return [conn_row_to_event(row) for row in rows]

    # LLM: 只读投影：payload 白名单只取设计第 9 节字段（message 等键绝不外泄），owner 隔离由本库自身保证
    #   （一 owner 一库）；按 seq 倒序取最近 limit 条（seq 单调，等价时间倒序）。改字段集合时联测 B6 展示合同测试。
    # 函数用途: 取某个插件最近的收紧决定，供 /plugins info 展示；默认 10 条。
    def plugin_gate_decisions(self, plugin_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT seq, payload_json, created_at FROM runtime_events "
                f"WHERE event_type = 'plugin_gate.decided' AND {rare_event()} "
                "AND json_extract(payload_json, '$.plugin_id') = ? "
                "ORDER BY seq DESC LIMIT ?",
                (str(plugin_id), max(1, int(limit))),
            ).fetchall()
        return [_plugin_gate_decision(row) for row in rows]

    # LLM: “无法审批”计数不设窗口：被插件挡住而无人能批是安全事实，最近 10 条窗口外的也不能漏；
    #   与 plugin_gate_decisions 共用同一事件类型和插件匹配口径，不读消息或其它 payload 键。
    # 函数用途: 统计某个插件累计“无法审批”的收紧决定条数（final_status = PLUGIN_GATE_APPROVAL_UNAVAILABLE）。
    def plugin_gate_unavailable_count(self, plugin_id: str) -> int:
        with self._runtime_connection() as conn:
            row = conn.execute(
                f"SELECT count(*) FROM runtime_events WHERE event_type = 'plugin_gate.decided' AND {rare_event()} "
                "AND json_extract(payload_json, '$.plugin_id') = ? "
                "AND json_extract(payload_json, '$.final_status') = ?",
                (str(plugin_id), PLUGIN_GATE_APPROVAL_UNAVAILABLE),
            ).fetchone()
        return int(row[0] or 0)

    # LLM: 恢复游标只决定扫描顺序，不代表消费；消费由同 agent_run/attempt 的独立回执决定。
    # 每页在未消费集合内按 seq 前进，到尾部再绕回，坏记录不会饿死后面的记录；不删除事件。
    # 函数用途: 分页轮转读取待恢复事实，并持久化下一次扫描位置；同一身份只返回最新事实。
    def pending_events_page(
        self, event_type: str, *, consumed_event_type: str, consumer: str, limit: int = 50,
    ) -> list[dict[str, Any]]:
        key = f"event_recovery_cursor:{consumer}:{event_type}"
        with self.transaction() as conn:
            saved = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
            cursor = int(saved["value"]) if saved is not None else 0
            query = f"""
                SELECT e.* FROM runtime_events e
                WHERE e.event_type = ? AND {rare_event('e.')} AND e.seq > ?
                  AND NOT EXISTS (
                    SELECT 1 FROM runtime_events c WHERE c.event_type = ? AND {rare_event('c.')}
                    AND c.agent_run_id = e.agent_run_id AND c.attempt_id = e.attempt_id
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM runtime_events n WHERE n.event_type = e.event_type AND {rare_event('n.')}
                    AND n.agent_run_id = e.agent_run_id AND n.attempt_id = e.attempt_id
                    AND n.seq > e.seq
                  )
                ORDER BY e.seq ASC LIMIT ?
            """
            rows = conn.execute(
                query, (event_type, cursor, consumed_event_type, max(1, int(limit))),
            ).fetchall()
            if not rows and cursor:
                rows = conn.execute(
                    query, (event_type, 0, consumed_event_type, max(1, int(limit))),
                ).fetchall()
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(rows[-1]["seq"] if rows else 0)),
            )
        return [conn_row_to_event(row) for row in rows]


# LLM: 白名单投影只在数据层做一次：字段缺失保持 None（由展示层兜底），绝不把 payload 原文（含 message）交给调用方；
#   created_at 取事件行自身的写入时间，不从 payload 里的任何字段推断。改白名单时同步设计第 9 节与 B6 测试。
# 函数用途: 把一条 plugin_gate.decided 行投影成设计第 9 节列出的结构化字段。
def _plugin_gate_decision(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    decision = {field: payload.get(field) for field in _PLUGIN_GATE_DECISION_FIELDS}
    decision["created_at"] = float(row["created_at"] or 0.0)
    return decision


# LLM: RuntimeDB binding 不属于框架七类 ID，使用无前缀随机 UUID；只生成标识，不创建绑定或授予目录权。
# 函数用途: 为新工作区绑定生成独立 ID，避免与执行链 ID 混淆。
def _binding_id() -> str:
    # binding 不在 B.1 七类内（B.1 只列 run/task/taskrun/agentrun/attempt/session/
    # delegation），用无前缀 uuid 防与框架 ID 混淆。
    return uuid.uuid4().hex


# LLM: RuntimeDB 根集合序列化只去空白、滤空与排序，不解析物理路径、不去重；修改须同步 binding digest/复用比较合同。
# 函数用途: 将可读写根列表转换为稳定顺序的 JSON 文本。
def _sorted_roots_json(roots: list[str] | None) -> str:
    """根集合规范化 JSON：排序后序列化（D.6 digest 比较与顺序无关）。"""
    return json.dumps(sorted(str(r).strip() for r in (roots or []) if str(r).strip()), ensure_ascii=False)


# LLM: RuntimeDB 根声明规范化解析物理路径并实测卷大小写语义，探测可创建临时文件；失败保持保守拼写，不可替代路径授权核验。
# 函数用途: 把同一物理写根的路径别名归一，供占用冲突比较。
def _canonical_root_path(root_path: str) -> str:
    """root claim 规范化：realpath（symlink 别名）+ 大小写别名归一。

    normcase 在 POSIX 是 no-op（大小写折叠只在 Windows），macOS 的
    大小写不敏感须按文件系统实测：目标父目录大小写不敏感（探测同文件
    大小写拼写等价）→ 路径转小写；Linux 大小写敏感 → 保持原样
    （/A 与 /a 是真实不同路径，不得归一）。
    """
    try:
        path = Path(str(root_path or "")).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        path = Path(str(root_path or ""))
    if _fs_is_case_insensitive(path):
        return str(path).lower()
    return str(path)


# LLM: RuntimeDB 在最近现存祖先写入随机探针并用大写别名检测，finally 尽力删除；写入失败返回 False，修改须联查跨平台根别名测试。
# 函数用途: 实测目标所在卷是否忽略大小写，不以操作系统名称猜测。
def _fs_is_case_insensitive(path: Path) -> bool:
    """实测 path 所在文件系统是否大小写不敏感（macOS 默认卷 / Windows）。

    大小写敏感性是卷属性、与具体目录无关；path 的父目录可能尚未创建
    （claim 的子根），此时向上找最近的存在祖先探测，保证同一卷上所有
    路径的归一结果一致。
    """
    parent = path.parent
    while parent and not parent.exists():
        parent = parent.parent
    if not parent:
        return False
    probe = parent / f".caseprobe-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    try:
        probe.write_text("x", encoding="utf-8")
        upper = parent / probe.name.upper()
        same = upper.exists() if upper != probe else False
    except OSError:
        return False
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
    return same


# LLM: RuntimeDB 对已规范化根检查相等、父子与 samefile 别名；文件系统探测失败只放弃 samefile 项，不从字符串推导额外写权。
# 函数用途: 判断两个物理写根是否占用同一片目录区域。
def _roots_overlap(canonical: str, other: str) -> bool:
    """两规范化写根是否重叠（测试 5）：相等/父子包含/samefile 别名。"""
    if not other:
        return False
    if canonical == other:
        return True
    left = canonical.rstrip("/")
    right = other.rstrip("/")
    if left.startswith(right + "/") or right.startswith(left + "/"):
        return True
    try:
        # mount/绑定别名：不同路径字符串同一物理文件/目录。
        if os.path.exists(canonical) and os.path.exists(other) and os.path.samefile(canonical, other):
            return True
    except OSError:
        pass
    return False


def confirm_publications(repo, binding, owner, thread, facts, check) -> list[str]:
    """只补精确 current 主执行轮丢失的文件回执。任何不明结果、资源变化、接管或停机围栏均不放行。"""
    from ..local_storage.tool_operations import tool_operation_host_id
    from .managed_operation_store import (
        _checked_operation_payload,
        _publication_identity,
        verified_publication_result,
    )

    attempt = binding["attempt_id"]
    with repo.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        run = _exact_active_turn_run(conn, binding["task_id"], binding["run_id"])
        if (run is None or run["current_attempt_id"] != attempt or run["agent_run_id"] != binding["agent_run_id"]
                or _uncertain_attempt_mutation_ids(conn, attempt)):
            return []
        require_unfenced_attempt(conn, attempt)
        rows = conn.execute(
            "SELECT o.*,r.workspace_epoch FROM tool_operations o "
            "JOIN agent_runs r ON r.agent_run_id=o.agent_run_id AND r.current_attempt_id=o.attempt_id "
            "AND r.current_attempt_generation=o.attempt_generation JOIN task_runs s ON s.task_run_id=r.task_run_id "
            "JOIN tasks t ON t.task_id=s.task_id WHERE o.attempt_id=? AND r.agent_run_id=? "
            "AND t.owner_id=? AND t.thread_id=? AND s.status NOT IN ('done','failed','cancelled') "
            "AND o.operation_type='write_file' AND o.handler_started_at>0 "
            "AND o.status IN ('EXECUTING','UNKNOWN','SUCCEEDED')",
            (attempt, binding["agent_run_id"], owner, thread),
        ).fetchall()
        verified, pending = [], []
        for row in rows:
            operation = row["operation_id"]
            if operation in facts:
                continue
            payload = _checked_operation_payload(row["outcome_json"])
            publication = payload.get("atomic_publication")
            if (not isinstance(publication, dict) or publication.get("identity") != _publication_identity(row, payload)
                    or payload["workspace_epoch"] != row["workspace_epoch"] or payload.get("resource_scopes") != []
                    or payload.get("reconciliation_claim") or payload.get("reconciliation_only")
                    or payload.get("task_id") != binding["task_id"] or not check(publication)):
                return []
            metadata = _json_object(run["metadata_json"])
            if (not metadata.get("runner_start_time") or metadata.get("runner_pid") != payload["holder"]["pid"]
                    or metadata["runner_start_time"] != payload["holder"]["process_start_token"]
                    or payload["holder"]["host"] != tool_operation_host_id()
                    or metadata.get("invocation_source") != "gateway"):
                return []
            if row["status"] != "SUCCEEDED":
                if (row["settled_at"] or payload.get("result") or payload.get("unknown_reason")
                        or not verified_publication_result(payload, row, owner)):
                    return []
                pending.append((row, payload))
            elif not row["settled_at"] or not payload.get("result", {}).get("ok"):
                return []
            verified.append(operation)
        if pending:
            # 仅在完整旧进程死亡证明和原子发布双重成立时补账；不能使用旧 holder 执行或发起重试。
            now = time.time()
            if not ((run["attempt_status"] == "unknown" and _recorded_runner_exit(run["metadata_json"]))
                    or (run["attempt_status"] == "running" and _mark_dead_runner_attempt_unknown(conn, run, now))):
                return []
            for row, payload in pending:
                written = conn.execute(
                    "UPDATE tool_operations SET status='SUCCEEDED',settled_at=?,updated_at=?,outcome_json=? "
                    "WHERE operation_id=? AND attempt_id=? AND tool_operation_generation=? "
                    "AND status=? AND settled_at=0 AND outcome_json=?",
                    (now, now, json.dumps(payload, ensure_ascii=False), row["operation_id"], attempt,
                     row["tool_operation_generation"], row["status"], row["outcome_json"]),
                )
                if written.rowcount != 1:
                    raise RuntimeError("原操作回执已变化，不能自动恢复。")
                repo._append_event_conn(conn, event_type="tool_operation_verified", attempt_id=attempt,
                                        agent_run_id=binding["agent_run_id"],
                                        payload={"operation_id": row["operation_id"], "source": "atomic_publication"})
    facts.update({item: {"operation_type": "write_file", "status": "SUCCEEDED"} for item in verified})
    return verified
