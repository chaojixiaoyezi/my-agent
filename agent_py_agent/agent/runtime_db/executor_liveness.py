# LLM: 文件短事务改由common运输原平台端口，仍先原T/P3/P5再业务锁；未结typed事件不得吞，Count0不增I/O。
# LLM: 执行器身份属于exact attempt元数据；ASK未决及HCM缺来源typed原样透传，内存登记只证明原执行区间。
# 不按心跳、token 速度或 lease 年龄判死；状态投影和通知仍由子代理收口服务负责。
#   启动指纹统一取自 common.heartbeat.process_start_time（跨平台字符串），比较走 start_time_matches
#   （旧数字记录与字符串指纹双口径，不可核验不报替换）。
# 模块用途: 记录真实执行边界，识别进程退出和同宿主执行器退出，避免把活着的 Gateway 当成活着的子代理。
from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.heartbeat import process_start_time, start_time_matches
from ..scheduler.repository import _process_state
from .identity import runtime_db_identity
from .operations import RuntimeConflictError

_EPOCH = uuid.uuid4().hex


# LLM: 本进程一个执行区间的登记：线程用来判断区间是否还活着，repo/run_id/attempt_id 只给停机打记号时找到它自己的 attempt。
# 类用途: 记住本进程里正在执行的一个子代理执行区间。
@dataclass(frozen=True)
class _ExecutorScope:
    thread: threading.Thread
    repo: Any
    run_id: str
    attempt_id: str
    db_path: Path | None
    db_identity: tuple[int, int] | None

    def can_reopen(self) -> bool:
        path = self.db_path
        if path is None or self.db_identity is None or path != self.repo.db_path:
            return False
        try:
            info = path.lstat()
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and (info.st_dev, info.st_ino) == self.db_identity
                    and path.resolve(strict=True) == path
                    and runtime_db_identity(path) == self.db_identity)
        except (OSError, RuntimeError):
            return False


_ACTIVE: dict[str, _ExecutorScope] = {}
_LOCK = threading.RLock()
# 12-22 实测：已结束的执行轮写不下原结果，执行器随即退出。仅未写成的交接占位，正常结果不进表。
_UNWRITTEN_RESULTS: dict[tuple[int, Path], dict] = {}
_SCHEMA = "attempt-executor.v1"
_LOGGER = logging.getLogger(__name__)


def unwritten_attempts(workspace):
    """快照只含该工作区的未交结果；正常巡检不取登记锁或扫描其他使用者。"""
    if not _UNWRITTEN_RESULTS:
        return {}
    with _LOCK:
        return _UNWRITTEN_RESULTS.get((os.getpid(), workspace), {}).copy()


def attempt_result_owed(workspace, run_id, attempt_id):
    return (run_id, attempt_id) in _UNWRITTEN_RESULTS.get((os.getpid(), workspace), {})


def retain_attempt_result(workspace, params, finished_at):
    with _LOCK:
        owner = _UNWRITTEN_RESULTS.setdefault((os.getpid(), workspace), {})
        return owner.setdefault((params.run_id, params.attempt_id), (params, finished_at))


def retire_attempt_result(workspace, record):
    key = (os.getpid(), workspace)
    with _LOCK:
        owner = _UNWRITTEN_RESULTS[key]
        del owner[record[0].run_id, record[0].attempt_id]
        if not owner:
            del _UNWRITTEN_RESULTS[key]


# LLM: 登记先于执行；finally退出事实仍消费同source，ASK/HCM来源拒绝须typed透传，不能用日志吞掉撤权。
# 函数用途: 记录原执行区间的出生和退出；来源丢失时保留责任并向上传播。
@contextmanager
def attempt_executor(repo: Any, run_id: str, attempt_id: str):
    if repo is None:
        yield
        return
    token = uuid.uuid4().hex
    executor = {
        "schema_version": _SCHEMA, "token": token, "process_epoch": _EPOCH,
        "pid": os.getpid(), "start_time": process_start_time(os.getpid()),
        "status": "running", "started_at": time.time(),
    }
    # 只给停机诊断保留原物理库身份；观察失败不改变正常执行，也不在登记锁内做 I/O。
    path = getattr(repo, "db_path", None)
    try:
        identity = runtime_db_identity(path) if isinstance(path, Path) and path.is_absolute() else None
    except OSError:
        identity = None
    with _LOCK:
        _ACTIVE[token] = _ExecutorScope(threading.current_thread(), repo, run_id, attempt_id, path, identity)
    try:
        _write_executor(repo, run_id, attempt_id, executor, starting=True)
        try:
            yield
        finally:
            with _LOCK:
                _ACTIVE.pop(token, None)
            try:
                _write_executor(repo, run_id, attempt_id,
                                {**executor, "status": "exited", "ended_at": time.time()}, starting=False)
            except Exception:
                _LOGGER.exception("执行器退出事实写入失败: run_id=%s attempt_id=%s", run_id, attempt_id)
    finally:
        with _LOCK:
            _ACTIVE.pop(token, None)


def _write_executor(repo, run_id: str, attempt_id: str, executor: dict, *, starting: bool) -> None:
    with repo.transaction() as conn:
        row = conn.execute(
            "SELECT a.metadata_json, a.status, a.agent_run_id FROM agent_attempts a "
            "JOIN agent_runs r ON r.agent_run_id=a.agent_run_id "
            "WHERE r.run_id=? AND r.current_attempt_id=a.attempt_id AND a.attempt_id=?",
            (run_id, attempt_id),
        ).fetchone()
        if row is None:
            if starting:
                raise RuntimeConflictError("执行器登记的 attempt 已不是 current")
            return
        metadata = json.loads(row["metadata_json"] or "{}")
        previous = metadata.get("executor") or {}
        if starting:
            if row["status"] != "running" or (previous and not executor_exit_reason(metadata)):
                raise RuntimeConflictError("执行器重复登记或 attempt 已结束")
        elif previous.get("token") != executor["token"]:
            return
        metadata["executor"] = executor
        conn.execute("UPDATE agent_attempts SET metadata_json=? WHERE attempt_id=?",
                     (json.dumps(metadata, ensure_ascii=False), attempt_id))


# LLM: 只接受持久退出、同进程注册区间结束、OS 死亡或 PID 复用；外部活进程内的未知线程保持保守。
# 函数用途: 返回可核验的执行器退出原因；空串表示仍活着或证据不足。
def executor_exit_reason(metadata: dict[str, Any]) -> str:
    executor = metadata.get("executor")
    if isinstance(executor, dict) and executor.get("schema_version") == _SCHEMA:
        if executor.get("status") == "exited" and float(executor.get("ended_at") or 0) > 0:
            return "executor_returned_without_result"
        pid = int(executor.get("pid") or 0)
        start_time = executor.get("start_time")
        if pid == os.getpid() and executor.get("process_epoch") == _EPOCH:
            token = str(executor.get("token") or "")
            if not token:
                return ""
            with _LOCK:
                scope = _ACTIVE.get(token)
                return "" if scope is not None and scope.thread.is_alive() else "executor_scope_exited"
    else:
        pid = int(metadata.get("runner_pid") or 0)
        start_time = metadata.get("runner_start_time")
    if pid <= 0:
        return ""
    state = _process_state(pid)
    if state == "dead":
        return "executor_process_died"
    if state == "alive" and start_time is not None:
        current = process_start_time(pid)
        if not start_time_matches(start_time, current):
            return "executor_process_replaced"
    return ""


# LLM: 扫描必须重复核对 current pointer；未登记、正常等待、旧 attempt 和状态未知都不是无结果退出。
# 函数用途: 读取退出证据与未决工具副作用；不会改状态，也不会读模型文本。
def exited_attempt_facts(repo: Any, run_id: str, attempt_id: str) -> dict[str, Any] | None:
    if repo is None or not attempt_id:
        return None
    with repo._runtime_connection() as conn:
        row = conn.execute(
            "SELECT a.metadata_json, a.status, a.agent_run_id, r.status AS run_status "
            "FROM agent_attempts a JOIN agent_runs r ON r.agent_run_id=a.agent_run_id "
            "WHERE r.run_id=? AND r.current_attempt_id=a.attempt_id AND a.attempt_id=?",
            (run_id, attempt_id),
        ).fetchone()
        if row is None or row["status"] not in {"running", "done", "unknown"}:
            return None
        if row["run_status"] not in {"", "created", "unknown"}:
            return None
        metadata = json.loads(row["metadata_json"] or "{}")
        reason = executor_exit_reason(metadata)
        if not reason:
            return None
        uncertain = conn.execute(
            "SELECT 1 FROM tool_operations WHERE attempt_id=? AND "
            "(status IN ('EXECUTING','UNKNOWN') OR (status='CLAIMED' AND handler_started_at>0)) LIMIT 1",
            (attempt_id,),
        ).fetchone() is not None
        return {"reason": reason, "run_id": run_id, "attempt_id": attempt_id,
                "agent_run_id": str(row["agent_run_id"]), "uncertain_effects": uncertain,
                "host_shutdown": _host_shutdown_marked(metadata)}


# LLM: 宿主优雅停机时调用（Gateway 收尾，关闭模型调用准入之后）：给本进程仍在执行区间里的每个执行器，在它自己的 attempt
#   元数据上按 token CAS 记 executor.host_shutdown（pid + 时间）。不改 status、不判死：线程若还来得及自己收尾，照常写退出与结果；
#   进程退出把它带走时，重启收尾（exited_attempt_facts → recover_exited_runner）凭这笔事实按“宿主停机中断”收口。
#   只覆盖本进程的执行器（子进程 runner 不在 _ACTIVE 里，不受影响）；kill -9 这类非正常退出不会走到这里，没有记号。
#   单个写入失败只记日志、继续下一个，不能卡住停机。改动同步 test_executor_exit_recovery。
# 函数用途: 停机时给本进程在跑的子代理执行器打上“被宿主停机中断”的记号，返回打上记号的个数（写库副作用）。
def mark_in_process_executors_host_shutdown(*, deadline: float | None = None) -> int:
    with _LOCK:
        scopes = list(_ACTIVE.items())
    marked = 0
    for token, scope in scopes:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            marked += (_mark_host_shutdown(token, scope) if deadline is None
                       else _mark_host_shutdown(token, scope, deadline=deadline))
        except Exception:
            _LOGGER.exception("执行器停机记号写入失败: run_id=%s attempt_id=%s", scope.run_id, scope.attempt_id)
    return marked


# LLM: 只改仍是 current attempt、token 仍是这个执行区间、状态仍为 running 的记录；别的执行器或已退出的记录不动。
# 函数用途: 在一个执行区间自己的 attempt 元数据上写停机记号，写了返回 1，否则 0。
def _mark_host_shutdown(token: str, scope: _ExecutorScope, *, deadline=None) -> int:
    repo = scope.repo
    if deadline is not None:
        # 只对原库做零等待诊断。重开前核查路径和身份，进入原代次门后再核一次。
        if not scope.can_reopen() or time.monotonic() >= deadline:
            return 0
        repo = type(repo)(scope.db_path, existing_only=True, existing_write_busy_timeout_ms=0)
    with repo.transaction() as conn:
        if deadline is not None and (time.monotonic() >= deadline or not scope.can_reopen()):
            return 0
        row = conn.execute(
            "SELECT a.metadata_json FROM agent_attempts a JOIN agent_runs r ON r.agent_run_id=a.agent_run_id "
            "WHERE r.run_id=? AND r.current_attempt_id=a.attempt_id AND a.attempt_id=?",
            (scope.run_id, scope.attempt_id),
        ).fetchone()
        metadata = json.loads(row["metadata_json"] or "{}") if row is not None else {}
        executor = metadata.get("executor")
        if not isinstance(executor, dict) or executor.get("token") != token or executor.get("status") != "running":
            return 0
        if deadline is not None and time.monotonic() >= deadline:
            return 0
        metadata["executor"] = {**executor, "host_shutdown": {"pid": os.getpid(), "marked_at": time.time()}}
        conn.execute("UPDATE agent_attempts SET metadata_json=? WHERE attempt_id=?",
                     (json.dumps(metadata, ensure_ascii=False), scope.attempt_id))
    return 1


# LLM: 只认 mark_in_process_executors_host_shutdown 写下的结构化字段，不读任何文本。
# 函数用途: 判断一条 attempt 的执行器是不是在宿主优雅停机时被打过记号。
def _host_shutdown_marked(metadata: dict[str, Any]) -> bool:
    executor = metadata.get("executor")
    return isinstance(executor, dict) and isinstance(executor.get("host_shutdown"), dict)


# LLM: 执行器已退出也不能猜工具副作用；unknown 保留执行锁并阻止自动重跑，通知由正式结果链补齐。
# 函数用途: 精确封存有未决工具的退出轮，避免重新执行可能已生效的动作。
def mark_exited_attempt_unknown(repo: Any, facts: dict[str, Any]) -> None:
    with repo.transaction() as conn:
        changed = conn.execute(
            "UPDATE agent_attempts SET status='unknown', ended_at=? WHERE attempt_id=? "
            "AND status IN ('running','done') AND EXISTS (SELECT 1 FROM agent_runs "
            "WHERE agent_run_id=? AND current_attempt_id=?)",
            (time.time(), facts["attempt_id"], facts["agent_run_id"], facts["attempt_id"]),
        ).rowcount
        if changed:
            repo._append_event_conn(
                conn, event_type="attempt_unknown_terminal", attempt_id=facts["attempt_id"],
                agent_run_id=facts["agent_run_id"], payload={**facts, "status": "unknown"},
            )
        conn.execute(
            "UPDATE agent_runs SET status='unknown', updated_at=? WHERE agent_run_id=? "
            "AND current_attempt_id=? AND status IN ('','created')",
            (time.time(), facts["agent_run_id"], facts["attempt_id"]),
        )
