# LLM: 会话间派活的唯一权威存储。SessionTaskStore 只存派活记录（发送方、接收方、正文引用、dedupe_key、
#   body_dedupe_key、origin_task_id）和指向目标执行的链接；任务正文只存一份（作为 guidance 条目），
#   这里只存它的 id 与队列键。
#   accepted 由目标会话确认消费正文，或宿主沿真实 G1 创建回执把正文交给准确孩子后写入，同时把该回合的
#   request id 绑成 conversation_request_id；done/failed/cancelled 只由目标请求的终态事件写入。
#   禁止出现"这里说 done、目标请求其实 failed"的双账。
# 模块用途: 保存派活状态及宿主typed原输入快照；正文仍仅guidance一份，模型不能改写原输入。
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ..common.json_io import check_io_deadline, locked_json_path
from ..common.nofollow_fs import read_bytes_beneath
from ..gateway_parts.io import (
    GatewayJsonReadReport,
    update_json_file_atomic,
    write_json_file_atomic,
)
from ..user_space import kept_files
from .business_contracts import BusinessContextIntent, BusinessExecutionContext
from .models import new_id
from .store_io import safe_file_stem

if TYPE_CHECKING:
    from ..capability.task_learning_bridge import TaskLearningEvidence
    from .business_contracts import TrustedTaskCompletion

# 状态机（唯一权威定义）：queued → accepted → done | failed | cancelled。
SESSION_TASK_QUEUED = "queued"
SESSION_TASK_ACCEPTED = "accepted"
SESSION_TASK_DONE = "done"
SESSION_TASK_FAILED = "failed"
SESSION_TASK_CANCELLED = "cancelled"
SESSION_TASK_STATUSES = frozenset(
    {SESSION_TASK_QUEUED, SESSION_TASK_ACCEPTED, SESSION_TASK_DONE, SESSION_TASK_FAILED, SESSION_TASK_CANCELLED}
)
# 终态：写入后不再被普通生命周期改写（取消只能从非终态发起）。
SESSION_TASK_TERMINAL_STATUSES = frozenset({SESSION_TASK_DONE, SESSION_TASK_FAILED, SESSION_TASK_CANCELLED})


class SessionTaskCoverageUnknown(RuntimeError):
    """当前分页链不完整；不能把已读前缀当作完整责任范围。"""


# LLM: 原游标绑定同一索引修订；只逐页读取canonical，不跨失效/partial页拼接快照。
# 函数用途: 有界读取一份完整任务分页链，覆盖不明时显式中止。
def session_task_pages(task_store, *, target_thread_id=None, read_only: bool = False):
    cursor, seen = None, set()
    while True:
        try:
            page = task_store.list_page(
                limit=100, cursor=cursor, target_thread_id=target_thread_id, read_only=read_only,
            )
            if page["coverage"] != "complete" or page["load_errors"]:
                raise SessionTaskCoverageUnknown("SESSION_TASK_COVERAGE_UNKNOWN")
            following = page["next_cursor"]
            cursor_key = json.dumps(following, sort_keys=True) if isinstance(following, dict) else following
            if following and cursor_key in seen:
                raise SessionTaskCoverageUnknown("SESSION_TASK_CURSOR_CYCLE")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SessionTaskCoverageUnknown("SESSION_TASK_COVERAGE_UNKNOWN") from exc
        yield page["items"]
        if not following:
            return
        seen.add(cursor_key)
        cursor = following


def _open_obligation(record: Mapping[str, object], *, terminal, status_key="status") -> bool:
    """未知状态或未结引用始终保留责任，终态展示值不能清掉证据。"""
    state = record.get(status_key)
    control = record.get("cancellation_control")
    return (
        not isinstance(state, str) or state not in terminal
        or bool(record.get("outstanding_refs"))
        or isinstance(control, Mapping) and (bool(control.get("outstanding_refs")) or control.get("state") == "unknown")
        or record.get("effect_state") == "unknown"
        or record.get("effect_outcome") in ("unknown", "partial")
    )


def has_open_obligation(record: Mapping[str, object]) -> bool:
    if _open_obligation(record, terminal=SESSION_TASK_TERMINAL_STATUSES):
        return True
    metadata = record.get("metadata", {})
    if not isinstance(metadata, Mapping):
        return True
    learning = metadata.get("task_learning_enqueue")
    return (_open_obligation({**metadata, "status": record["status"]}, terminal=SESSION_TASK_TERMINAL_STATUSES)
            or isinstance(learning, Mapping) and learning.get("status") == "pending")


# LLM: 只读 canonical 使用原子替换快照；不创建 sidecar，不改变被监听目录，保持1MiB上限及坏账显式报告。
# 函数用途: 读取一个任务 JSON，文件变化、链接和解析失败都交给原调用方处理。
def read_json_file_report(path, *, context):
    from ..runtime_errors import runtime_error_report

    path_obj = Path(path)
    try:
        if kept_files.active_ref(path_obj) is not None:
            try:
                raw: bytes | None = kept_files.read(path_obj)
            except FileNotFoundError:  # absent: kept session task record does not exist
                raw = None
            if raw is not None and len(raw) > 1024 * 1024:
                raise ValueError("session task JSON exceeds 1 MiB limit")
        else:
            raw = read_bytes_beneath(path_obj.parent, (path_obj.name,), max_bytes=1024 * 1024)
        payload = json.loads(raw) if raw is not None else {}
        if not isinstance(payload, dict):
            raise ValueError("session task JSON root must be an object")
        return GatewayJsonReadReport(payload)
    except (OSError, ValueError, UnicodeError) as exc:
        return GatewayJsonReadReport({}, {**runtime_error_report(exc, context=context), "path": str(path)})


_LEARNING_REPAIR_DEADLINE: ContextVar[float | None] = ContextVar("learning_repair_deadline", default=None)


def _completion_execution(host, run_id, attempt_id):
    repo = host.subagents.runtime_db
    if repo is None:
        raise ValueError("COMPLETION_AUTHORITY_REQUIRED")
    deadline = _LEARNING_REPAIR_DEADLINE.get()
    if deadline is not None:
        from ..runtime_db.repository import RuntimeRepository

        # 核验只读同一 owner 权威库，避免规划拍借用普通请求的 30 秒 SQLite 锁等待。
        check_io_deadline(deadline)
        repo = RuntimeRepository(repo.db_path, read_only=True, existing_only=True)
    owner = str(host.home_paths.owner_id)
    ref = repo.parent_execution_ref(owner_id=owner, run_id=run_id, attempt_id=attempt_id)
    check_io_deadline(deadline)
    context = repo.business_context_for_execution(owner_id=owner, run_id=run_id, attempt_id=attempt_id)
    check_io_deadline(deadline)
    if context is None:
        return None
    task = host.conversation_store.session_tasks.require(context.task_id)
    if (task.task_run_id != ref.task_run_id or BusinessExecutionContext.from_dict(task.metadata.get("business_context")) != context
            or any(host.conversation_store.threads.require(t).owner_id != owner for t in (task.sender_thread_id, task.target_thread_id))):
        raise PermissionError("COMPLETION_CONTEXT_MISMATCH")
    return repo, ref, context, task


def _live_completion_claim(host, ref, task):
    from .claim_execution_binding import current_claim_execution

    binding = current_claim_execution()
    if binding is None or binding.thread_id != task.target_thread_id or binding.claims is not host.conversation_store.claims:
        raise PermissionError("COMPLETION_CLAIM_REQUIRED")
    claim, error = binding.claims.load_report(binding.thread_id, claim_scope_id=binding.claim_scope_id)
    authority = claim.get("runtime_authority") or {}
    if (error or claim.get("claim_id") != binding.claim_id or claim.get("status") != "running"
            or claim.get("cancel_requested") is True or float(claim.get("expires_at") or 0) <= time.time()
            or claim.get("thread_id") != task.target_thread_id or authority.get("run_id") != ref.run_id
            or authority.get("agent_run_id") != ref.agent_run_id or authority.get("attempt_id") != ref.observed_attempt_id):
        raise PermissionError("COMPLETION_CLAIM_MISMATCH")
    return {"claim_ref": binding.claim_id, "thread_id": binding.thread_id,
            "run_id": ref.run_id, "attempt_id": ref.observed_attempt_id, "task_run_id": ref.task_run_id}


# LLM: 原 canonical CAS 提交后同步 owed 投影；重读原文件，不能按过期返回值复活责任。
# 函数用途: 保存完成材料和学习交接状态，并同步学习待办定位。
def _write_completion_metadata(host, task, updater, *, deadline=None):
    def update(payload):
        current = SessionTask.from_dict(payload)
        if (current.task_id != task.task_id or current.task_run_id != task.task_run_id
                or current.target_thread_id != task.target_thread_id or current.metadata.get("business_context") != task.metadata.get("business_context")):
            raise ValueError("COMPLETION_CONTEXT_MISMATCH")
        return replace(current, metadata=updater(current)).to_dict()
    store = host.conversation_store.session_tasks
    path = store._path(task.task_id)
    options = {} if deadline is None else {"blocking": False}
    return SessionTask.from_dict(store._update_task(
        task.task_id, update, deadline=deadline,
        after_write=lambda _: store._learning_index().publish(path, **options),
    ))


# LLM: 仅原执行和活 claim 可暂存脱敏材料；同身份重放复用首次快照，不授予完成或学习资格。
# 函数用途: 将可重启恢复的有界学习材料随原候选同笔写入 SessionTask。
def stage_background_learning_candidate(host, *, params, candidate):
    """W5真实finalize返回后保存候选；不宣告completed、不入队、不调用学习模型。"""
    from ..capability.skill_learning_request import _learning_request_material

    if not isinstance(getattr(params, "business_context", None), BusinessExecutionContext) or params.source != "background_main_agent":
        return
    execution = _completion_execution(host, params.run_id, params.attempt_id)
    if execution is None:
        raise ValueError("COMPLETION_CONTEXT_REQUIRED")
    _repo, ref, context, task = execution
    if context != params.business_context or candidate.source != "background_main_agent":
        raise PermissionError("COMPLETION_CONTEXT_MISMATCH")
    if "workflow_execution_profile" in task.metadata:
        return
    proof = _live_completion_claim(host, ref, task)
    if type(candidate.tool_rounds) is not int or candidate.tool_rounds < 0:
        raise ValueError("COMPLETION_TOOL_ROUNDS_INVALID")
    trajectory = json.dumps(candidate.archive_tool_calls, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    value = {**proof, "tool_rounds": candidate.tool_rounds, "source_kind": "background_main_agent",
             "trajectory_digest": hashlib.sha256(trajectory.encode()).hexdigest()}
    material = _learning_request_material(candidate)
    if material is None:
        raise TaskLearningEvidenceUnavailable("TASK_LEARNING_MATERIAL_UNAVAILABLE")
    # FinalizeContext 不保证有 trajectory_digest；出处仍按原 raw 轨迹算法冻结，不改变完成身份。
    material["trajectory_digest"] = value["trajectory_digest"]
    material["context_scope"] = str(getattr(candidate, "context_scope", "") or "")

    def update(current):
        if current.status in {SESSION_TASK_CANCELLED, SESSION_TASK_FAILED}:
            return current.metadata
        old = current.metadata.get("task_learning_candidate")
        if old and old.get("attempt_id") == value["attempt_id"]:
            if any(old.get(key) != item for key, item in value.items()):
                raise ValueError("COMPLETION_CANDIDATE_CONFLICT")
            # created_at、投影正文均以第一次为准；也不借同 attempt 给旧记录追补材料。
            return current.metadata
        return {**current.metadata, "task_learning_candidate": {
            **value, "request_material_version": 1, "request_material": material}}
    _write_completion_metadata(host, task, update)


def confirm_background_task_completion(host, *, run_id: str, attempt_id: str):
    """只在原SessionTask终态+准确执行终态已落盘后铸造运输DTO；同claim原文件持久确认。"""
    from .business_contracts import TrustedTaskCompletion

    execution = _completion_execution(host, run_id, attempt_id)
    if execution is None:
        return None
    repo, ref, context, task = execution
    proof = _live_completion_claim(host, ref, task)
    if task.status != SESSION_TASK_DONE:
        return None
    agent_run, attempt = repo.get_agent_run(ref.agent_run_id), repo.get_attempt(attempt_id)
    if agent_run["status"] != "done" or attempt["status"] != "done" or not attempt["ended_at"]:
        return None
    candidate = task.metadata.get("task_learning_candidate")
    if not isinstance(candidate, dict) or any(candidate.get(key) != value for key, value in proof.items()):
        return None
    digest = hashlib.sha256(json.dumps([context.owner_id, task.task_id, run_id, attempt_id,
        proof["claim_ref"], candidate["trajectory_digest"]], separators=(",", ":")).encode()).hexdigest()
    completion = TrustedTaskCompletion(context.owner_id, task.target_thread_id, task.task_id, run_id, attempt_id,
        "completed", proof["claim_ref"], "completion-" + digest, context.space_id, context.project_ref,
        candidate["source_kind"], candidate["tool_rounds"], task.result_refs, candidate["trajectory_digest"])

    def update(current):
        if current.status != SESSION_TASK_DONE or current.metadata.get("task_learning_candidate") != candidate:
            raise ValueError("COMPLETION_STATE_CONFLICT")
        previous = current.metadata.get("trusted_task_completion")
        if previous is not None and previous != completion.to_dict():
            raise ValueError("COMPLETION_IDENTITY_CONFLICT")
        return {**current.metadata, "trusted_task_completion": completion.to_dict(), "task_completion_proof": proof,
                "task_learning_enqueue": current.metadata.get("task_learning_enqueue", {"status": "pending", "reason": "awaiting_queue"})}
    _write_completion_metadata(host, task, update)
    repair_completed_task_learning_wake(host, task.task_id)
    return completion


def repair_completed_task_learning_wake(host, task_id, *, deadline: float | None = None):
    """proof已落原task，只有原wake发布失败时补同一completion键；不重新铸证、不进入模型。"""
    from .business_contracts import TrustedTaskCompletion

    task = host.conversation_store.session_tasks.require(task_id)
    raw = task.metadata.get("trusted_task_completion")
    if raw is None or task.metadata.get("task_learning_enqueue", {}).get("status") != "pending":
        return None
    completion = TrustedTaskCompletion.from_dict(raw)
    if not verify_trusted_task_completion(host, completion):
        raise PermissionError("COMPLETION_PROOF_INVALID")
    check_io_deadline(deadline)
    options = {} if deadline is None else {"blocking": False}
    wake = host.conversation_store.wakes.raise_signal({
        "thread_id": task.target_thread_id, "reason": "task_learning_completion", "urgency": "normal",
        "summary": "原已完成任务的方法学习入队待确认", "dedupe_key": completion.completion_ref, "retain_handled": True,
        "metadata": {"session_task_id": task.task_id, "completion_ref": completion.completion_ref}}, **options)
    _write_completion_metadata(host, task, lambda current: {**current.metadata,
                               "task_learning_wake_id": wake.wake_signal_id}, deadline=deadline)
    return wake


def _learning_root_stamp(store):
    root = getattr(getattr(store, "storage", None), "session_tasks_dir", None)
    if not isinstance(root, Path):
        return None
    tok = kept_files.change_token(root)
    if tok is not None:
        return ("kept", str(root), int(tok))
    try:
        info = root.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return root, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: 库里的任务记录只有一个写入口，每写一次计数就变：计数没变，查空的结论就一直成立。隔这么久再看一遍只是兜底，和安静的人同一个间隔。
# measured: 12-24 逐条账单里，每个在线的人每分钟为它查一遍，一遍 95–139 次文件调用；有过任务的人是每 5 秒一遍
_KEPT_EMPTY_RECHECK_SECONDS = 1800.0


def _learning_empty_recheck(stamp):
    if isinstance(stamp, tuple) and stamp and stamp[0] == "kept":
        return _KEPT_EMPTY_RECHECK_SECONDS
    # 仅目录物理为空时没有旧文件可被原位改写；探一项即可。其余沿用原五秒索引复核。
    try:
        with os.scandir(stamp[0]) as entries:
            if next(entries, None) is None:
                return 60.0
    except OSError:
        pass
    return 5.0


def completed_learning_repair_due(host):
    """只跳过已经完整查空的第一页，分页、欠账、未知状态始终进入原工位。"""
    proof = getattr(host, "_completion_empty_page", None)
    if not proof or getattr(host, "_completion_repair_pending", None) or getattr(
            host, "_completion_bounded_repair_cursor", None) is not None:
        return True
    stamp, expires = proof
    return time.monotonic() >= expires or stamp != _learning_root_stamp(host.conversation_store)


# LLM: 只取 owed 索引的一页；canonical 重核及原 wake 去重保持，失效从第一页恢复。
# 函数用途: 修原学习 wake，并为已处理 wake 的旧无材料记录补明确 legacy 结案。
def repair_pending_completed_task_learning_wakes(host, *, deadline: float | None = None):
    """沿原学习欠账页和页内续点修复，单条状态仍从原任务复核。"""
    from collections import deque

    from ..gateway_parts.io import gateway_terminal_cleanup_scope

    store = getattr(host, "conversation_store", None)
    repo = getattr(getattr(host, "subagents", None), "runtime_db", None)
    if repo is None or not callable(getattr(getattr(store, "session_tasks", None), "list_page", None)):
        return
    pending = getattr(host, "_completion_repair_pending", None) if deadline is not None else None
    if deadline is not None:
        host._completion_empty_page = None
    if not pending:
        if deadline is not None and time.monotonic() >= deadline:
            return
        options = {} if deadline is None else {"deadline": deadline, "config": getattr(host, "config", None)}
        cursor_attr = "_completion_bounded_repair_cursor" if deadline is not None else "_completion_repair_cursor"
        cursor = getattr(host, cursor_attr, None)
        stamp = _learning_root_stamp(store) if deadline is not None and cursor is None else None
        page = store.session_tasks.pending_learning_page(limit=16, cursor=cursor, **options)
        if page["coverage"] == "unavailable":
            return
        setattr(host, cursor_attr, page["next_cursor"] if page["coverage"] != "expired" else None)
        pending = deque(page["items"])
        if deadline is not None:
            host._completion_repair_pending = pending
            if (stamp and not pending and page["coverage"] == "complete" and page.get("load_errors") == []
                    and page["next_cursor"] is None and stamp == _learning_root_stamp(store)):
                # 规范任务原子替换会改变目录戳。旧写者原位修改仍由原索引双条探测自愈。
                pause = _learning_empty_recheck(stamp)
                if stamp == _learning_root_stamp(store):
                    host._completion_empty_page = (stamp, time.monotonic() + pause)
    while pending and (deadline is None or time.monotonic() < deadline):
        task = pending[0]
        try:
            scope = gateway_terminal_cleanup_scope(deadline=deadline) if deadline is not None else nullcontext()
            token = _LEARNING_REPAIR_DEADLINE.set(deadline)
            try:
                with scope:
                    _repair_learning_completion_entry(host, task, deadline=deadline)
            finally:
                _LEARNING_REPAIR_DEADLINE.reset(token)
        except BlockingIOError:
            if deadline is None:
                raise
            return
        except Exception as exc:
            if deadline is None:
                raise
            import logging

            from ..runtime_db.recovery_guard import classify_sqlite_operational_error
            from ..user_space.owner_quota import OwnerQuotaUnavailable

            if isinstance(exc, OwnerQuotaUnavailable) or classify_sqlite_operational_error(exc) == "bounded_backoff":
                return
            logging.getLogger(__name__).warning("TASK_LEARNING_REPAIR_DEFERRED task=%s", task.task_id, exc_info=True)
        pending.popleft()


def _repair_learning_completion_entry(host, task, *, deadline):
    if task.status != SESSION_TASK_DONE:
        return
    enqueue = task.metadata.get("task_learning_enqueue", {})
    options = {} if deadline is None else {"deadline": deadline}
    if enqueue.get("status") == "pending":
        repair_completed_task_learning_wake(host, task.task_id, **options)
    elif enqueue.get("status") == "ineligible" and enqueue.get("reason") == "canonical_completion_reader_unbound":
        # 原 wake 已 handled，仍须重核原完成证明。
        retry_completed_task_learning(host, task.task_id, **options)


def verify_trusted_task_completion(host, completion) -> bool:
    """W6消费时重核原证明及准确DB链；claim已换到别的任务也不能借最新claim替换原完成出处。"""
    from .business_contracts import TrustedTaskCompletion

    if not isinstance(completion, TrustedTaskCompletion) or completion.owner_id != str(host.home_paths.owner_id):
        return False
    try:
        execution = _completion_execution(host, completion.run_id, completion.attempt_id)
        if execution is None:
            return False
        repo, ref, context, task = execution
        proof = task.metadata.get("task_completion_proof") or {}
        return (task.status == SESSION_TASK_DONE and task.task_id == completion.task_id
            and task.target_thread_id == completion.thread_id and context.space_id == completion.space_id
            and context.project_ref == completion.project_ref and task.metadata.get("trusted_task_completion") == completion.to_dict()
            and proof == {"claim_ref": completion.claim_ref, "thread_id": completion.thread_id, "run_id": ref.run_id,
                          "attempt_id": completion.attempt_id, "task_run_id": ref.task_run_id}
            and repo.get_agent_run(ref.agent_run_id)["status"] == "done" and repo.get_attempt(completion.attempt_id)["status"] == "done")
    except (ValueError, TypeError, KeyError, PermissionError, FileNotFoundError):
        return False


class TaskLearningEvidenceUnavailable(ValueError):
    """当前版本的交接材料不可读或不完整；调用方保留原 pending/wake 后重试。"""


class LegacyTaskLearningMaterialMissing(TaskLearningEvidenceUnavailable):
    """旧候选从未保存过可恢复材料；明确结案，不补造轨迹或无限重试。"""


def _validated_learning_material(candidate, completion, runtime_task_id):
    """只验证原 builder 投影的形状和出处，不把 tool_trace 再投影成空参数。"""
    from ..capability.skill_learning_request import TEXT_LIMIT_CHARS, TRACE_ARGS_CHARS, TRACE_COUNT
    from ..capability.skill_learning_store import REQUEST_SCHEMA_VERSION

    if "request_material" not in candidate and "request_material_version" not in candidate:
        raise LegacyTaskLearningMaterialMissing("LEGACY_TASK_LEARNING_MATERIAL_MISSING")
    material = candidate.get("request_material")
    if not isinstance(material, dict) or candidate.get("request_material_version") != 1:
        raise TaskLearningEvidenceUnavailable("TASK_LEARNING_MATERIAL_INVALID")
    expected = {"schema_version": REQUEST_SCHEMA_VERSION, "run_id": completion.run_id,
                "task_id": runtime_task_id, "thread_id": completion.thread_id,
                "source": completion.source_kind, "tool_rounds": completion.tool_rounds,
                "trajectory_digest": completion.trajectory_digest}
    if any(material.get(key) != value for key, value in expected.items()):
        raise TaskLearningEvidenceUnavailable("TASK_LEARNING_MATERIAL_BINDING_MISMATCH")
    trace = material.get("tool_trace")
    if (any(type(material.get(key)) is not str or len(material[key]) > TEXT_LIMIT_CHARS
            for key in ("user_prompt", "final_response"))
            or type(material.get("context_scope")) is not str
            or not isinstance(material.get("created_at"), str) or not material["created_at"]
            or type(material.get("tool_rounds")) is not int
            or type(material.get("tool_calls_total")) is not int
            or type(trace) is not list or len(trace) > TRACE_COUNT
            or material["tool_calls_total"] < len(trace)):
        raise TaskLearningEvidenceUnavailable("TASK_LEARNING_MATERIAL_INVALID")
    for row in trace:
        if (type(row) is not dict or set(row) != {"round", "tool", "ok", "error_code", "args", "evidence_refs"}
                or type(row["round"]) is not int or type(row["ok"]) is not bool
                or any(type(row[key]) is not str or len(row[key]) > limit
                       for key, limit in (("tool", 80), ("error_code", 80), ("args", TRACE_ARGS_CHARS)))
                or type(row["evidence_refs"]) is not list or len(row["evidence_refs"]) > 8):
            raise TaskLearningEvidenceUnavailable("TASK_LEARNING_MATERIAL_INVALID")
    return deepcopy(material)


# LLM: 只从原 SessionTask/SQLite 完成证明恢复；DTO、最新运行和当前 claim 均不授予出处。
# 函数用途: 为原学习桥接读回精确完成身份及持久化有界材料，不创建任何运行或队列。
def load_task_learning_evidence(
    host: object,
    completion: TrustedTaskCompletion,
) -> TaskLearningEvidence | None:
    from ..capability.task_learning_bridge import TaskLearningEvidence

    if not verify_trusted_task_completion(host, completion):
        return None
    execution = _completion_execution(host, completion.run_id, completion.attempt_id)
    if execution is None:
        return None
    repo, ref, context, task = execution
    candidate = task.metadata.get("task_learning_candidate")
    proof = task.metadata.get("task_completion_proof")
    if (not isinstance(candidate, dict) or not isinstance(proof, dict)
            or any(candidate.get(key) != value for key, value in proof.items())
            or candidate.get("trajectory_digest") != completion.trajectory_digest
            or candidate.get("source_kind") != completion.source_kind
            or candidate.get("tool_rounds") != completion.tool_rounds
            or task.result_refs != completion.result_refs
            or not repo.get_attempt(completion.attempt_id)["ended_at"]):
        return None
    digest = hashlib.sha256(json.dumps([context.owner_id, task.task_id, completion.run_id, completion.attempt_id,
        completion.claim_ref, candidate["trajectory_digest"]], separators=(",", ":")).encode()).hexdigest()
    if completion.completion_ref != "completion-" + digest:
        return None
    task_run = repo.get_task_run(ref.task_run_id)
    if task_run is None:
        raise TaskLearningEvidenceUnavailable("TASK_LEARNING_EXECUTION_UNAVAILABLE")
    material = _validated_learning_material(candidate, completion, task_run["task_id"])
    ctx = SimpleNamespace(run_id=completion.run_id, attempt_id=completion.attempt_id,
        task_id=material["task_id"], source=completion.source_kind, tool_rounds=completion.tool_rounds,
        trajectory_digest=completion.trajectory_digest, context_scope=material["context_scope"], do_save=False,
        task_attributes={"conversation_thread_id": task.target_thread_id, "session_task_ref": task.task_id})
    return TaskLearningEvidence(completion, ctx, context, request_material=material)


# LLM: 缺读取器/材料及存储异常不能终结学习责任；旧无材料有独立终态，不重跑原任务。
# 函数用途: 补原 FIFO 的精确入队，并在持久确认后才处理原学习 wake。
def retry_completed_task_learning(host, task_id, *, deadline: float | None = None):
    """只补原queue；原文件记本地重试责任，队列身份去重仍由W6原队列决定。"""
    from .business_contracts import TrustedTaskCompletion

    store = host.conversation_store.session_tasks
    kept_learning_lock = store._dir() / "transitions" / f"learning-{safe_file_stem(str(task_id or ''))}.transition"
    learning_lock_target = (
        kept_learning_lock
        if kept_files.will_use_kept(kept_learning_lock)
        else store._path(task_id).with_suffix(".learning")
    )
    with locked_json_path(learning_lock_target, deadline_s=deadline):
        task = store.require(task_id)
        raw = task.metadata.get("trusted_task_completion")
        if raw is None:
            return {"status": "ineligible", "reason": "canonical_completion_missing"}
        completion = TrustedTaskCompletion.from_dict(raw)
        if not verify_trusted_task_completion(host, completion):
            raise PermissionError("COMPLETION_PROOF_INVALID")
        previous = task.metadata.get("task_learning_enqueue") or {}
        unresolved = {"canonical_completion_reader_unbound", "canonical_completion_unconfirmed", "trajectory_required", "queue_full"}
        if (previous.get("status") in {"enqueued", "duplicate", "ineligible", "conflict"}
                and not (previous.get("status") == "ineligible" and previous.get("reason") in unresolved)):
            if task.metadata.get("task_learning_wake_id"):
                host.conversation_store.wakes.mark_handled(task.metadata["task_learning_wake_id"])
            return dict(previous)
        try:
            from ..capability.task_learning_bridge import enqueue_completed_task_learning
        except ModuleNotFoundError as exc:
            if exc.name != "agent_py_agent.agent.capability.task_learning_bridge":
                raise
            return {"status": "pending", "reason": "TASK_LEARNING_BRIDGE_UNAVAILABLE"}
        check_io_deadline(deadline)
        try:
            options = {} if deadline is None else {"deadline": deadline}
            result = enqueue_completed_task_learning(completion=completion, host=host, **options)
        except LegacyTaskLearningMaterialMissing:
            result = {"status": "ineligible", "reason": "legacy_request_material_missing"}
        if not isinstance(result, dict) or result.get("status") not in {"enqueued", "duplicate", "ineligible", "conflict"}:
            raise ValueError("TASK_LEARNING_BRIDGE_INVALID_RESULT")
        if result.get("status") == "ineligible" and result.get("reason") in unresolved:
            raise TaskLearningEvidenceUnavailable("TASK_LEARNING_HANDOFF_UNRESOLVED")
        _write_completion_metadata(host, task, lambda current: {**current.metadata,
                                   "task_learning_enqueue": dict(result)}, deadline=deadline)
        if task.metadata.get("task_learning_wake_id"):
            host.conversation_store.wakes.mark_handled(task.metadata["task_learning_wake_id"])
        return result


# LLM: 冻结值对象；正文只以 body_guidance_id 引用既有的 guidance 条目，不在这里复制第二份正文。
# 类用途: 保存一条会话间派活任务的结构化记录。
@dataclass(frozen=True)
class SessionTask:
    task_id: str
    sender_thread_id: str
    target_thread_id: str
    goal: str
    # 任务正文只存一份：作为目标 thread 的 guidance 条目，这里只存它的 id。
    body_guidance_id: str = ""
    # 任务正文在目标 guidance 队列里的幂等键：撤队列（取消未开始的任务）按它定位那一条正文。
    body_dedupe_key: str = ""
    status: str = SESSION_TASK_QUEUED
    dedupe_key: str = ""
    # 防循环：由对端 task 触发的 task 记下上级 task；链深按这个字段结构化计算。
    origin_task_id: str = ""
    # 指向目标执行的链接（结构化，不猜）。
    conversation_request_id: str = ""
    task_run_id: str = ""
    result_refs: tuple[str, ...] = ()
    summary: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    # 宿主判定任务失败时的结构化原因码（登记在 ERROR_CONTRACTS），例如唤醒被毒丸结案；模型自己报的失败不填。
    #   读旧记录缺这个字段按空串处理；旧版读新记录会忽略这个多出的键（from_dict 只取已知字段）。
    failure_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "session_task.v1",
            "task_id": self.task_id,
            "sender_thread_id": self.sender_thread_id,
            "target_thread_id": self.target_thread_id,
            "goal": self.goal,
            "body_guidance_id": self.body_guidance_id,
            "body_dedupe_key": self.body_dedupe_key,
            "status": self.status,
            "dedupe_key": self.dedupe_key,
            "origin_task_id": self.origin_task_id,
            "conversation_request_id": self.conversation_request_id,
            "task_run_id": self.task_run_id,
            "result_refs": list(self.result_refs),
            "summary": self.summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata or {}),
            "failure_code": self.failure_code,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionTask:
        refs = data.get("result_refs")
        metadata = data.get("metadata")
        return cls(
            task_id=str(data.get("task_id") or ""),
            sender_thread_id=str(data.get("sender_thread_id") or ""),
            target_thread_id=str(data.get("target_thread_id") or ""),
            goal=str(data.get("goal") or ""),
            body_guidance_id=str(data.get("body_guidance_id") or ""),
            body_dedupe_key=str(data.get("body_dedupe_key") or ""),
            status=str(data.get("status") or SESSION_TASK_QUEUED),
            dedupe_key=str(data.get("dedupe_key") or ""),
            origin_task_id=str(data.get("origin_task_id") or ""),
            conversation_request_id=str(data.get("conversation_request_id") or ""),
            task_run_id=str(data.get("task_run_id") or ""),
            result_refs=tuple(str(item) for item in (refs if isinstance(refs, list) else [])),
            summary=str(data.get("summary") or ""),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            metadata=metadata if isinstance(metadata, dict) else {},
            failure_code=str(data.get("failure_code") or ""),
        )


# LLM: 冻结值对象，承载新建一条会话任务所需的全部结构化输入；字段与 SessionTask 一一对应。
#   用具名对象替代 8 个关键字参数，避免参数表随字段增长。
# 类用途: 保存一次会话任务创建请求的输入。
@dataclass(frozen=True)
class SessionTaskDraft:
    sender_thread_id: str
    target_thread_id: str
    goal: str
    body_guidance_id: str = ""
    body_dedupe_key: str = ""
    dedupe_key: str = ""
    origin_task_id: str = ""


# LLM: 冻结值对象，承载一次状态推进的全部结构化输入；用具名对象替代 6 个关键字参数。
#   字段语义与 SessionTask 一一对应，空值表示"不改这个字段"（沿用旧值）。
# 类用途: 保存一次会话任务状态推进请求。
@dataclass(frozen=True)
class SessionTaskUpdate:
    status: str
    summary: str = ""
    result_refs: tuple[str, ...] = ()
    conversation_request_id: str = ""
    task_run_id: str = ""
    failure_code: str = ""
    # 结果交付项的稳定身份（path/artifact_id/sha256/size_bytes），只来自本回合已持久的交付项；
    #   仅在推进到终态时随同一原子更新写入 metadata，内部 result_refs 路径保持不变。
    result_artifacts: tuple[dict[str, Any], ...] = ()
    delivery_artifact_diagnostics: tuple[dict[str, Any], ...] = ()


# 交付项身份在 SessionTask.metadata 中的键；公开投影据此把内部路径换成产物登记 ID。
SESSION_TASK_RESULT_ARTIFACTS_KEY = "result_artifacts"


DELIVERY_ARTIFACT_DIAGNOSTICS_KEY = "delivery_artifact_diagnostics"


def public_delivery_artifact_diagnostics(raw):
    """交付观察诊断仅投影有界宿主错误码与安全run ref；不携路径、正文或授权。"""
    rows = []
    for item in (raw[:8] if isinstance(raw, (list, tuple)) else ()):
        code = item.get('error_code') if isinstance(item, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r'CHILD_DELIVERY_[A-Z_]{1,80}', code):
            continue
        row = {'error_code': code, 'coverage': 'partial', 'stage': 'delivery_observation',
               'effect_outcome': 'not_started', 'source_effect_outcome': 'unknown',
               'next_action': '查看原会话任务及现有产物，未核实的部分保留原状态。'}
        run_id = item.get('run_id')
        if isinstance(run_id, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', run_id):
            row['run_id'] = run_id
        exception_type = item.get('exception_type')
        if isinstance(exception_type, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', exception_type):
            row['exception_type'] = exception_type
        rows.append(row)
    return rows


# LLM: 只保留四个稳定字段；路径或 ID 不是非空字符串的项丢弃（投影再计为未解析），不截断、不补造 ID。
# 函数用途: 规范化一条交付项身份，供终态推进写入。
def _result_artifact_item(item: object) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    path, artifact_id = item.get("path"), item.get("artifact_id")
    if not isinstance(path, str) or not path or not isinstance(artifact_id, str) or not artifact_id:
        return None
    size = item.get("size_bytes")
    return {"path": path, "artifact_id": artifact_id, "sha256": str(item.get("sha256") or ""),
            "size_bytes": size if type(size) is int and size >= 0 else None,
            **{key: item[key] for key in ('task_id', 'run_id')
               if isinstance(item.get(key), str) and item[key].strip()}}


# LLM: 幂等判定只比结构化身份字段（发送方/目标/正文），不比对时间戳等派生值。
# 函数用途: 判断同键重放是否是同一份输入。
def _draft_matches(existing: SessionTask, draft: SessionTaskDraft) -> bool:
    # 退役只移除正文，原输入摘要仍是同键重放的证明，不能把空正文当作新输入。
    retired = existing.metadata.get("payload_retired")
    goal_matches = existing.goal == draft.goal
    if isinstance(retired, dict) and isinstance(retired.get("goal_sha256"), str):
        goal_matches = hashlib.sha256(str(draft.goal or "").encode("utf-8")).hexdigest() == retired["goal_sha256"]
    pairs = (
        (existing.sender_thread_id, draft.sender_thread_id),
        (existing.target_thread_id, draft.target_thread_id),
    )
    return goal_matches and all(left == right for left, right in pairs)


# LLM: 索引文件只是查找用，权威仍是每任务文件；调用方保证键非空，本函数不做语义判断。
# 函数用途: 写一个任务索引文件。
def _write_index(path: Path, schema_version: str, task_id: str) -> None:
    write_json_file_atomic(path, {"schema_version": schema_version, "task_id": task_id})


# 原claim终态只认ClaimStore.finish的协议值；invalid_status等不是可替代取消观察的结束证明。
_TERMINAL_CLAIM_STATUSES = frozenset({"finished", "failed", "cancelled"})


# LLM: 仅终态、带结构化执行身份且有结束时间的旧claim才有可保存证明；未终态/普通回合保持原未知，不推断。
# 函数用途: 从旧claim取原SessionTask直达定位，不扫描任务目录，也不读新请求或previous_claim摘要。
def _terminal_claim_locator(claim: object) -> str:
    if not isinstance(claim, dict):
        return ""
    authority, status, finished_at = claim.get("runtime_authority"), claim.get("status"), claim.get("finished_at")
    locator = authority.get("invocation_run_id") if isinstance(authority, dict) else None
    if (type(locator) is not str or not locator or type(status) is not str or status not in _TERMINAL_CLAIM_STATUSES
            or type(finished_at) not in (int, float) or not finished_at > 0):
        return ""
    return locator


# LLM: 只认原取消账里同一claim ID且仍有未结引用的执行取消；无claim_ref、他人claim或已结清的取消都不需要本证明。
# 函数用途: 返回需要本终态claim证明的原取消控制，不判断物理退出或资源清理。
def _claim_cancellation_control(task: SessionTask, claim: dict[str, Any]) -> dict[str, Any] | None:
    control, claim_id = task.metadata.get("cancellation_control"), claim.get("claim_id")
    if not isinstance(control, dict) or type(claim_id) is not str or not claim_id:
        return None
    claim_ref = control.get("claim_ref")
    if (not isinstance(claim_ref, dict) or claim_ref.get("claim_id") != claim_id
            or not control.get("execution_ref") or not control.get("outstanding_refs")):
        return None
    return control


# LLM: 同claim ID的原取消账须与整份旧claim、原执行引用、业务owner/task、请求及线程完全一致；冲突上抛，不能吞掉后替换证据。
# 函数用途: 在原SessionTask锁内核对终态claim证明只属于这一条取消，不读RuntimeDB或当前claim。
def _require_claim_proof_identity(task: SessionTask, control: dict[str, Any], claim: dict[str, Any]) -> None:
    from .business_contracts import HostParentExecutionRef

    try:
        context = BusinessExecutionContext.from_dict(task.metadata.get("business_context"))
        ref = HostParentExecutionRef.from_dict(control.get("execution_ref"))
    except (TypeError, ValueError) as exc:
        raise ValueError("SESSION_TASK_CLAIM_PROOF_CONFLICT") from exc
    authority = claim["runtime_authority"]
    if (context.task_id != task.task_id or context.owner_id != ref.owner_id
            or not task.task_run_id or task.task_run_id != ref.task_run_id
            or not task.conversation_request_id or authority.get("invocation_run_id") != task.conversation_request_id
            or claim.get("schema_version") != "background_run_claim.v1"
            or claim.get("thread_id") != task.target_thread_id or claim.get("claim_scope_id") != task.target_thread_id
            or control.get("claim_ref") != {"claim_id": claim.get("claim_id"), "authority": authority,
                                            "task_id": claim.get("task_id")}
            or authority.get("schema_version") != "conversation_claim_execution.v1"
            or authority.get("claim_id") != claim.get("claim_id")
            or (authority.get("run_id"), authority.get("agent_run_id"), authority.get("attempt_id"))
            != (ref.run_id, ref.agent_run_id, ref.observed_attempt_id)):
        raise ValueError("SESSION_TASK_CLAIM_PROOF_CONFLICT")


# PTY清理证明的结构版本；只有原注册表在完整树退役或正面未启动后才铸造。
_PTY_CLEANUP_PROOF_SCHEMA = "pty_cleanup_proof.v1"


# LLM: 只认同一会话ID、执行范围匹配原选择的PTY证明：退役须带已确认、非already_exited的整树回执及出生身份，
#   正面未启动只适用于选中时尚未出生的预留。缺行、poll、closed或聚合布尔都不是证明；JSON规范化后再比较。
# 函数用途: 规范并核对一条资源清理证明与原已选资源引用的身份，返回可落盘的副本。
def _validated_resource_cleanup_proof(resource_ref: object, proof: object) -> tuple[dict, dict]:
    from ..tooling.process_scope import ProcessExecutionScope

    try:
        ref, item = json.loads(json.dumps(resource_ref)), json.loads(json.dumps(proof))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid resource cleanup proof") from exc
    if (type(ref) is not dict or ref.get("kind") != "pty" or type(ref.get("id")) is not str or not ref["id"]
            or type(ref.get("scope")) is not dict or type(item) is not dict
            or item.get("schema") != _PTY_CLEANUP_PROOF_SCHEMA or item.get("session_id") != ref["id"]
            or item.get("outcome") not in {"retired", "not_started"} or type(item.get("scope")) is not dict):
        raise ValueError("invalid resource cleanup proof")
    try:
        selected, observed = ProcessExecutionScope(**ref["scope"]), ProcessExecutionScope(**item["scope"])
    except TypeError as exc:
        raise ValueError("invalid resource cleanup proof") from exc
    identity, termination = item.get("identity"), item.get("termination")
    if not observed.matches(selected):
        raise ValueError("SESSION_TASK_RESOURCE_CONFLICT")
    if item["outcome"] == "not_started":
        if identity is not None or termination is not None or ref.get("identity") is not None:
            raise ValueError("SESSION_TASK_RESOURCE_CONFLICT")
    elif (type(identity) is not dict or identity.get("scope") != item["scope"]
            or type(termination) is not dict or termination.get("confirmed") is not True
            or termination.get("method") in (None, "", "already_exited")
            or ref.get("identity") is not None and ref["identity"] != identity):
        raise ValueError("SESSION_TASK_RESOURCE_CONFLICT")
    return ref, item


# LLM: 存储只落 canonical 目录下的每任务一个 JSON 文件；状态变更走 update_json_file_atomic（锁内重读），
#   避免两个写入方互相覆盖。读取坏文件必须显式报错，不能当成"不存在"。
# 类用途: 保存、读取与推进会话间派活任务的状态。
class SessionTaskStore:
    has_open_obligation = staticmethod(has_open_obligation)

    # LLM: 只接收 storage；不注册调度、不发模型请求、不持有目标执行对象。
    # 函数用途: 绑定 canonical 存储目录。
    def __init__(self, storage: Any) -> None:
        self.storage = storage

    # LLM: 列表、回填及逐条重核共享无副作用读取器；canonical 写者仍用原 per-path 锁和原子替换。
    # 函数用途: 取得不扰动任务目录 stamp 的列表投影。
    def _list_index(self):
        from .session_list_index import SessionListIndex

        def read(path):
            report = read_json_file_report(path, context="conversation.session_task.read")
            if report.load_error is not None:
                return {}, {"code": "SESSION_TASK_READ_FAILED", "path": str(path)}
            try:
                task = SessionTask.from_dict(report.payload or {})
                if not task.task_id or self._path(task.task_id) != path:
                    raise ValueError("task identity mismatch")
                return task.to_dict(), None
            except (ValueError, TypeError, KeyError):
                return {}, {"code": "SESSION_TASK_INVALID", "path": str(path)}
        return SessionListIndex(self._dir(), kind="session_task", reader=read)

    def _update_task(self, task_id, updater, *, after_write=None, deadline=None):
        path = self._path(task_id)
        index = self._list_index()
        with ExitStack() as locks:
            def prepare(payload):
                updated = updater(payload)
                # Acquire the publication lock only after the canonical read and validation.
                options = {} if deadline is None else {"deadline": deadline}
                locks.enter_context(index.track_task_change(path, **options))
                return updated

            options = {} if deadline is None else {"deadline": deadline}
            saved = update_json_file_atomic(path, prepare, require_existing=True, **options)
        # 放开任务列表的锁再通知别的索引：它们有自己的锁，两把互相等就谁也走不了。
        if after_write is not None:
            after_write(saved)
        return saved

    def _update_task_if_present(self, task_id, updater) -> SessionTask | None:
        try:
            saved = self._update_task(task_id, updater)
        except FileNotFoundError:
            return None
        return SessionTask.from_dict(saved)

    def reconcile_legacy_retirement(self, expected: SessionTask) -> SessionTask | None:
        """归档后沿原任务 CAS 封住未确认效果，供旧版读取同一终态。"""
        from ..concurrency.lock_order import LockLevel, path_category
        from ..user_space.owner_epoch import check_store_terminal_epoch
        from .retired_business import LEGACY_ASSIGNMENT_EFFECT_UNKNOWN, legacy_business_assignment

        def reconcile(data):
            latest = SessionTask.from_dict(data)
            if latest.status in SESSION_TASK_TERMINAL_STATUSES:
                return data
            if not legacy_business_assignment(latest) or latest != expected:
                raise ValueError("BUSINESS_RETIREMENT_TASK_CHANGED")
            check_store_terminal_epoch(self.storage, None)
            return replace(latest, status=SESSION_TASK_FAILED,
                           failure_code=LEGACY_ASSIGNMENT_EFFECT_UNKNOWN,
                           metadata={**latest.metadata, "effect_outcome": "unknown"}).to_dict()

        with path_category(self._path(expected.task_id), LockLevel.TASK_STORE):
            return self._update_task_if_present(expected.task_id, reconcile)

    def obligation_change_page(self, epoch, after, *, limit):
        return self._list_index().task_change_page(epoch, after, limit=limit)

    def obligation_source_version(self):
        """原任务原子替换会改变目录版本，供一次分页链与最终决策复核。"""
        tok = kept_files.change_token(self._dir())
        if tok is not None:
            return (0, 0, int(tok), int(tok))
        try:
            info = self._dir().stat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns

    # LLM: 与逐个 list_page(target_thread_id=..., limit=limit) 首页同义，只是共用一次索引连接与刷新。
    # 函数用途: 批量取多个目标会话的首个任务页，返回 {thread_id: 页}。
    def list_first_pages(self, target_thread_ids, *, limit: int = 50, projection_only: bool = False) -> dict:
        index = self._list_index()
        pages = (index.first_pages(target_thread_ids, limit=limit, projection_only=True) if projection_only
                 else index.first_pages(target_thread_ids, limit=limit))
        return {key: {**page, "items": [SessionTask.from_dict(item) for item in page["items"]]}
                for key, page in pages.items()}

    def active_sent_tasks(self, sender_thread_id: str, *, limit: int) -> dict:
        report = self._list_index().active_sent_tasks(sender_thread_id, limit=limit)
        return {**report, "items": [SessionTask.from_dict(item) for item in report["items"]]}

    def refresh_list_index(self, *, budget) -> dict:
        return self._list_index().refresh_page(budget=budget)

    def list_page(self, *, limit: int = 50, cursor: str | dict | None = None,
                  target_thread_id: str | None = None, read_only: bool = False,
                  projection_only: bool = False) -> dict:
        if read_only and projection_only:
            raise ValueError("canonical and projection pagination cannot be combined")
        if not read_only:
            index = self._list_index()
            page = (index.page(limit=limit, cursor=cursor, filter_key=target_thread_id, projection_only=True)
                    if projection_only else index.page(limit=limit, cursor=cursor, filter_key=target_thread_id))
            return {**page, "items": [SessionTask.from_dict(item) for item in page["items"]]}
        if type(limit) is not int or not 1 <= limit <= 100 or (cursor is not None and not isinstance(cursor, dict)):
            raise ValueError("invalid read-only session task page")
        if kept_files.active_dir(self._dir()) is not None:
            after = str((cursor or {}).get("kept_after") or "")
            names, next_after, complete = kept_files.listing_page(self._dir(), "*.json", after=after, limit=limit)
            position = {"kept_after": next_after, "last_scanned": len(names)}
        else:
            from ..user_space.directory_paging import directory_page

            names, position, complete = directory_page(
                self.storage.root, ("session_tasks",), cursor or {}, limit, require_dir_fd=False,
            )
        reader = self._list_index().reader
        items, errors = [], []
        for name in names:
            if not name.endswith(".json"):
                continue
            row, error = reader(self._dir() / name)
            if error is not None:
                errors.append(error)
            elif target_thread_id is None or row.get("target_thread_id") == target_thread_id:
                items.append(SessionTask.from_dict(row))
        return {"items": items, "next_cursor": None if complete else position,
                "coverage": "partial" if errors else "complete", "load_errors": errors,
                "read_count": position.get("last_scanned", 0)}

    # LLM: 共享原 canonical 读取器与校验，独立投影只筛责任，不认证完成事实。
    # 函数用途: 取得可重建的学习待办索引。
    def _learning_index(self):
        from .session_task_pending_index import SessionTaskPendingIndex

        return SessionTaskPendingIndex(self._dir(), reader=self._list_index().reader)

    # 函数用途: 网关启动后替这个人先把派活名单和学习待办建好。
    def take_over_older(self) -> None:
        self._list_index().take_over_older()
        self._learning_index().take_over_older()

    # LLM: 每次最多回填128条；热页SQL候选含分页探路行合计至多16条，未追平明确 partial。
    # 函数用途: 向维护者返回学习欠账及原分页覆盖状态。
    def pending_learning_page(self, *, limit=16, cursor=None, deadline=None, config=None):
        from .session_task_pending_index import learning_repair_owed

        # 原分页会多读一行判断后续游标；将它纳入预算，不改通用列表的分页协议。
        index = self._learning_index()
        if deadline is None:
            page = index.page(limit=min(limit, 15), cursor=cursor)
        else:
            from ..memory_store.retention_scan_budget import RetentionScanBudget

            budget = RetentionScanBudget.default(config)
            budget.deadline = min(budget.deadline, deadline)
            if cursor is None and not budget.exhausted():
                index.refresh_page(budget=budget)
            if time.monotonic() >= deadline:
                return {"items": [], "next_cursor": cursor, "coverage": "unavailable", "load_errors": []}
            page = index.page(limit=min(limit, 15), cursor=cursor, projection_only=True, deadline=deadline)
        return {**page, "items": [SessionTask.from_dict(item) for item in page["items"] if learning_repair_owed(item)]}

    def find_by_dedupe_key(self, key: str) -> SessionTask | None:
        return self._find_by_dedupe_key(key)

    def require(self, task_id: str) -> SessionTask:
        task = self.load(task_id)
        if task is None:
            raise FileNotFoundError("SessionTask not found")
        return task

    # LLM: 只在原记录锁内重核终态和版本；保留身份、结果引用、时间及全部责任元数据，不持有转录锁。
    # 函数用途: 把已结清任务的正文退役为摘要证明，保留原去重入口并发布列表投影。
    def retire_payload(self, task_id: str, *, expected_updated_at: float, now: float) -> bool:
        import math

        from ..user_space.storage_lanes import _real_directory
        from .session_task_retention import _task_keep_reason

        changed = False

        def updater(data):
            nonlocal changed
            if data.get("schema_version") != "session_task.v1" or type(data.get("updated_at")) not in (int, float):
                return data
            if "metadata" in data and not isinstance(data["metadata"], dict):
                return data
            try:
                task = SessionTask.from_dict(data)
            except (TypeError, ValueError, OverflowError):
                return data
            if (not math.isfinite(task.updated_at) or task.updated_at <= 0
                    or task.task_id != task_id or task.status not in SESSION_TASK_TERMINAL_STATUSES
                    or task.updated_at != expected_updated_at or "payload_retired" in task.metadata
                    or _task_keep_reason(self.storage, task)):
                return data
            goal, summary = task.goal.encode("utf-8"), task.summary.encode("utf-8")
            changed = True
            return {**data, "goal": "", "summary": "", "metadata": {**task.metadata, "payload_retired": {
                "schema": "session_task_payload_retired.v1", "at": now,
                "goal_sha256": hashlib.sha256(goal).hexdigest(), "summary_sha256": hashlib.sha256(summary).hexdigest(),
                "goal_bytes": len(goal), "summary_bytes": len(summary)}}}

        def retire(saved):
            if not changed:
                return
            task = SessionTask.from_dict(saved)
            if not task.body_dedupe_key:
                return
            body_index = self._body_index_path(task.body_dedupe_key)
            if kept_files.active_ref(body_index) is not None:
                with locked_json_path(body_index):
                    report = read_json_file_report(body_index, context="session_task.retire.body_index")
                    if report.load_error is None and report.payload.get("task_id") == task_id:
                        kept_files.remove(body_index, missing_ok=True, durable=False)
                return
            if _real_directory(self.storage.root, ("session_tasks", "body")):
                with locked_json_path(body_index):
                    report = read_json_file_report(body_index, context="session_task.retire.body_index")
                    if report.load_error is None and report.payload.get("task_id") == task_id:
                        body_index.unlink(missing_ok=True)

        self._update_task(task_id, updater, after_write=retire)
        return changed

    # LLM: 原任务元数据是唯一取消账；同一执行/claim CAS，不能以新current覆写原责任，更新后发布原索引。
    # 函数用途: 在发停止副作用前保留精确执行、原claim和未确认引用。
    def record_execution_cancellation_control(self, task_id: str, *, execution_ref, outstanding_refs: list[str],
                                               claim_ref: dict | None = None, resources_confirmed: bool | None = None,
                                               model_worker_exit_unknown: bool = False, claim_finished: bool = False,
                                               resource_refs: list[dict] | None = None,
                                               resources_prepared: bool | None = None) -> SessionTask:
        from .business_contracts import HostParentExecutionRef

        if (not isinstance(execution_ref, HostParentExecutionRef) or not execution_ref.observed_attempt_id
                or len(outstanding_refs) > 100 or any(type(ref) is not str or not ref for ref in outstanding_refs)
                or type(model_worker_exit_unknown) is not bool
                or type(claim_finished) is not bool
                or resources_prepared is not None and type(resources_prepared) is not bool
                or resource_refs is not None and (type(resource_refs) is not list or len(resource_refs) > 1000
                    or any(type(item) is not dict or item.get("kind") not in {"background", "pty", "execution"}
                           or type(item.get("id")) is not str or not item["id"] for item in resource_refs))
                or resources_confirmed is not None and type(resources_confirmed) is not bool):
            raise ValueError("invalid execution cancellation references")

        def update(payload):
            task = SessionTask.from_dict(payload)
            context = BusinessExecutionContext.from_dict(task.metadata.get("business_context"))
            if task.task_id != task_id or task.task_run_id != execution_ref.task_run_id or context.owner_id != execution_ref.owner_id:
                raise ValueError("SESSION_TASK_EXECUTION_CONFLICT")
            previous = task.metadata.get("cancellation_control", {})
            if previous.get("execution_ref") not in (None, execution_ref.to_dict()):
                raise ValueError("SESSION_TASK_EXECUTION_CONFLICT")
            if claim_ref is not None and previous.get("claim_ref") not in (None, claim_ref):
                raise ValueError("SESSION_TASK_CLAIM_CONFLICT")
            own = previous.get("execution_outstanding_refs", [])
            if previous.get("execution_ref") and "execution_outstanding_refs" not in previous:
                own = previous.get("outstanding_refs", [])
            own = list(dict.fromkeys([*own, *outstanding_refs]))
            refs = list(dict.fromkeys([*previous.get("outstanding_refs", []), *outstanding_refs]))
            if len(refs) > 100:
                raise ValueError("cancellation reference limit")
            resources = {(item["kind"], item["id"]): item for item in previous.get("resource_refs", [])}
            for item in resource_refs or []:
                # 重试不丢原资源身份；观察只回读唯一资源账，不把这里的副本作为资源状态。
                resources.setdefault((item["kind"], item["id"]), json.loads(json.dumps(item)))
            if len(resources) > 1000:
                raise ValueError("cancellation resource reference limit")
            return replace(task, metadata={**task.metadata, "cancellation_control": {
                **previous, "outstanding_refs": refs, "execution_outstanding_refs": own,
                "execution_ref": execution_ref.to_dict(),
                **({"claim_ref": dict(claim_ref)} if claim_ref is not None else {}),
                # False 不抹旧未知；无原 worker/进程退出证据就仍保留原取消责任。
                **({"model_worker_exit_unknown": True} if model_worker_exit_unknown else {}),
                **({"claim_finished": True} if claim_finished else {}),
                **({"resource_refs": list(resources.values())} if resource_refs is not None else {}),
                **({"resources_prepared": resources_prepared} if resources_prepared is not None else {}),
                **({"resources_confirmed": resources_confirmed} if resources_confirmed is not None else {})}}).to_dict()

        saved = SessionTask.from_dict(self._update_task(task_id, update))
        return saved

    # LLM: 原claim被替换/归档前调用；只按其invocation_run_id直达原SessionTask，同锁CAS补claim_finished，不新建取消权威或运行身份。
    #   物理worker/操作/资源仍由原取消观察独立核收；读写或身份失败上抛，让调用方保留旧claim原证据重试。
    # 函数用途: 保存准确未结取消所需的原终态claim证明；True表示已有耐久证明，False表示无相关未结取消。
    def preserve_terminal_cancellation_claim(self, claim: dict[str, Any]) -> bool:
        locator = _terminal_claim_locator(claim)
        if not locator:
            return False
        current = self.load(locator)
        if current is None or current.task_id != locator or _claim_cancellation_control(current, claim) is None:
            # 普通回合的请求号可能不是任务ID；缺失、他人记录或已结清的取消都不是本claim的证明对象。
            return False
        proven = False

        def update(payload):
            nonlocal proven
            task = SessionTask.from_dict(payload)
            if task.task_id != locator:
                raise ValueError("SESSION_TASK_CLAIM_PROOF_CONFLICT")
            control = _claim_cancellation_control(task, claim)
            if control is None:
                return payload
            _require_claim_proof_identity(task, control, claim)
            proven = True
            if control.get("claim_finished") is True:
                return payload
            # 只补原取消账的claim_finished；执行/后代/资源引用与其它字段原样保留，claim结束不代表物理退出。
            return {**payload, "metadata": {**task.metadata,
                                            "cancellation_control": {**control, "claim_finished": True}}}

        self._update_task(locator, update)
        return proven

    # LLM: 只有准确执行的确认可解除其引用；普通会话取消不能清独立执行或后代责任，终态结果及其它元数据不变。
    # 函数用途: 原子核收已经确认的原执行责任，并发布同一任务的列表定位。
    def record_cancellation_control(self, task_id: str, *, outstanding_refs: list[str], execution_ref=None,
                                    confirmed_refs: tuple[str, ...] = (),
                                    expected_resource_refs: list[dict] | None = None) -> SessionTask:
        if len(outstanding_refs) > 100 or any(type(ref) is not str or not ref for ref in outstanding_refs):
            raise ValueError("invalid cancellation references")

        def update(payload):
            task = SessionTask.from_dict(payload)
            if task.task_id != task_id or (execution_ref is None and task.status != SESSION_TASK_CANCELLED):
                raise ValueError("SESSION_TASK_CANCEL_CONFLICT")
            previous = task.metadata.get("cancellation_control", {})
            held = list(previous.get("execution_outstanding_refs", previous.get("outstanding_refs", []))) if previous.get("execution_ref") else []
            if execution_ref is not None:
                if (previous.get("execution_ref") != execution_ref.to_dict() or task.task_run_id != execution_ref.task_run_id
                        or task.metadata.get("business_context", {}).get("owner_id") != execution_ref.owner_id):
                    raise ValueError("SESSION_TASK_EXECUTION_CONFLICT")
                if expected_resource_refs is not None and (previous.get("resource_refs") != expected_resource_refs
                        or previous.get("resources_prepared") is not True):
                    raise ValueError("SESSION_TASK_RESOURCE_CONFLICT")
                if previous.get("model_worker_exit_unknown"):
                    # 不能绕过原停止观察，单凭当前无在途模型就核收旧未跟踪 worker。
                    raise ValueError("SESSION_TASK_MODEL_WORKER_EXIT_UNCONFIRMED")
                resolved = set(confirmed_refs)
                own = [ref for ref in held if ref not in resolved]
                refs = list(dict.fromkeys([*(ref for ref in previous.get("outstanding_refs", []) if ref not in resolved),
                                          *outstanding_refs]))
                control = {**previous, "outstanding_refs": refs, "execution_outstanding_refs": own,
                    "session_task_outstanding_refs": [ref for ref in previous.get("session_task_outstanding_refs", [])
                                                      if ref not in resolved]}
            else:
                control = {**previous, "conversation_request_id": task.conversation_request_id,
                    "outstanding_refs": list(dict.fromkeys([*held, *outstanding_refs]))}
            metadata = {**task.metadata, "cancellation_control": control}
            return replace(task, metadata=metadata).to_dict()

        saved = SessionTask.from_dict(self._update_task(task_id, update))
        return saved

    # LLM: 与原取消账同一canonical写者：锁内核任务/业务owner/任务运行/原执行attempt、主范围线程，以及已冻结选中的
    #   准确资源引用；证明只追加，同引用重放须逐字一致，不改状态、未结引用、资源清单或其它控制字段。锁外发布索引。
    # 函数用途: 把一条已选资源的正面清理证明持久写入原SessionTask取消控制，内存历史淘汰原对象后仍可核收。
    def record_resource_cleanup_proof(self, task_id: str, *, execution_ref, resource_ref: dict,
                                      proof: dict) -> SessionTask:
        from .business_contracts import HostParentExecutionRef

        if not isinstance(execution_ref, HostParentExecutionRef) or not execution_ref.observed_attempt_id:
            raise ValueError("invalid resource cleanup proof")
        expected_ref, normalized = _validated_resource_cleanup_proof(resource_ref, proof)

        def update(payload):
            task = SessionTask.from_dict(payload)
            context = BusinessExecutionContext.from_dict(task.metadata.get("business_context"))
            control = task.metadata.get("cancellation_control", {})
            if (task.task_id != task_id or context.task_id != task_id or context.owner_id != execution_ref.owner_id
                    or task.task_run_id != execution_ref.task_run_id
                    or control.get("execution_ref") != execution_ref.to_dict()):
                raise ValueError("SESSION_TASK_EXECUTION_CONFLICT")
            scope = expected_ref["scope"]
            if "thread_id" in scope and (scope.get("thread_id") != task.target_thread_id
                    or scope.get("run_id") != execution_ref.run_id
                    or scope.get("attempt_id") != execution_ref.observed_attempt_id):
                raise ValueError("SESSION_TASK_RESOURCE_CONFLICT")
            if expected_ref not in control.get("resource_refs", []):
                raise ValueError("SESSION_TASK_RESOURCE_CONFLICT")
            proofs = control.get("resource_cleanup_proofs", [])
            for item in proofs:
                if item.get("resource_ref") == expected_ref:
                    if item.get("proof") != normalized:
                        raise ValueError("SESSION_TASK_RESOURCE_PROOF_CONFLICT")
                    return payload
            if len(proofs) >= 1000:
                raise ValueError("cancellation resource proof limit")
            return {**payload, "metadata": {**task.metadata, "cancellation_control": {
                **control, "resource_cleanup_proofs": [*proofs, {"resource_ref": expected_ref, "proof": normalized}]}}}

        saved = SessionTask.from_dict(self._update_task(task_id, update))
        return saved

    # LLM: 目录不存在时按"没有任务"返回；读坏文件进 load_errors，不静默跳过。
    # 函数用途: 列出本 owner 的会话任务记录。
    def list_report(self, *, limit: int = 100) -> tuple[list[SessionTask], list[dict[str, Any]]]:
        directory = self._dir()
        tasks: list[SessionTask] = []
        load_errors: list[dict[str, Any]] = []
        if kept_files.active_dir(directory) is not None:
            paths = [directory / name for name in kept_files.listing(directory, "*.json")]
        else:
            if not directory.exists():
                return tasks, load_errors
            paths = sorted(directory.glob("*.json"))
        for path in paths:
            report = read_json_file_report(path, context="conversation.session_task.read")
            if report.load_error is not None:
                load_errors.append({"code": "SESSION_TASK_READ_FAILED", "path": str(path)})
                continue
            try:
                tasks.append(SessionTask.from_dict(report.payload or {}))
            except (TypeError, ValueError, KeyError):
                load_errors.append({"code": "SESSION_TASK_INVALID", "path": str(path)})
        tasks.sort(key=lambda item: item.created_at)
        limited = tasks if limit <= 0 else tasks[-limit:]
        return limited, load_errors

    # LLM: 精确 ID 读取；不存在返回 None，坏文件抛结构化错误由调用方处理。
    # 函数用途: 按 task_id 读取一条会话任务。
    def load(self, task_id: str) -> SessionTask | None:
        selected = str(task_id or "").strip()
        if not selected:
            return None
        path = self._path(selected)
        present = kept_files.exists(path) if kept_files.active_ref(path) is not None else path.exists()
        if not present:
            return None
        report = read_json_file_report(path, context="conversation.session_task.read")
        if report.load_error is not None or not report.payload:
            raise ValueError(f"conversation session task is unreadable: {selected}")
        return SessionTask.from_dict(report.payload)

    # LLM: 幂等创建：同 dedupe_key 且同输入返回原记录（不新建、不改状态）；同键异文报错。
    #   链深在调用方按 origin_task_id 结构化计算后传入校验结果，本方法不读模型给的深度。
    # LLM: 原输入上下文仅typed宿主参数可写；同dedupe必须同快照，模型Draft无此字段，重放不能借旧身份。
    # LLM: 无归属intent允许冻结null空间；Owner、准确task_id、显式空间、项目与绑定仍逐项核对。
    # 函数用途: 新建原派活记录及可选不可变输入快照；同键重放严格核对输入，不新增账本。
    def create(self, draft: SessionTaskDraft, *, now: float | None = None, host_message_context=None,
               business_context_intent: BusinessContextIntent | None = None,
               business_context_factory: Callable[[str], BusinessExecutionContext] | None = None) -> SessionTask:
        from .host_message_context import CONTEXT_KEY, HostMessageContext

        if (business_context_intent is None) != (business_context_factory is None):
            raise ValueError("business intent/factory must be provided together")
        if business_context_intent is not None:
            if not isinstance(business_context_intent, BusinessContextIntent) or not callable(business_context_factory):
                raise ValueError("invalid host business context")
            self._validate_business_owner(draft, business_context_intent.owner_id)
        if host_message_context is not None and (not isinstance(host_message_context, HostMessageContext)
                or host_message_context.actor.source_thread_id != draft.sender_thread_id):
            raise ValueError('原派活引用上下文身份无效')
        snapshot = host_message_context.to_record() if host_message_context is not None else None
        current = now if now is not None else time.time()
        key = str(draft.dedupe_key or "").strip()
        intent = business_context_intent.to_dict() if business_context_intent else None
        fingerprint_input = [draft.sender_thread_id, draft.target_thread_id, draft.goal, draft.origin_task_id,
                             draft.body_dedupe_key, snapshot, intent]
        fingerprint = hashlib.sha256(json.dumps(
            fingerprint_input, sort_keys=True, ensure_ascii=False,
            separators=(",", ":")).encode()).hexdigest()
        # 独立的创建门覆盖预留、factory、canonical提交及原索引修复；不持有模型或网络调用。
        if key:
            kept_create_lock = self._dir() / "transitions" / f"create-{safe_file_stem(key)}.transition"
            create_lock_target = (
                kept_create_lock
                if kept_files.will_use_kept(kept_create_lock)
                else self._dedupe_path(key).with_suffix(".create")
            )
            gate = locked_json_path(create_lock_target)
        else:
            gate = nullcontext()
        with gate:
            replayed = self._replay_existing(key, draft)
            if replayed is not None:
                if (replayed.metadata.get(CONTEXT_KEY) != snapshot
                        or replayed.metadata.get("business_context_intent") != intent
                        or "workflow_execution_profile" in replayed.metadata
                        or replayed.origin_task_id != draft.origin_task_id):
                    raise ValueError("IDEMPOTENCY_CONFLICT: task input or business intent changed")
                self._write_lookup_indexes(key, draft.body_dedupe_key, replayed.task_id)
                return replayed
            # 记录预留时读到的版本，防止另一进程先创建后被旧读覆盖。
            with kept_files.locked_path_scope(self._dedupe_path(key)) if key else nullcontext():
                task_id = self._reserve_creation_id(key, fingerprint)
            metadata = {CONTEXT_KEY: snapshot} if snapshot is not None else {}
            if business_context_intent is not None:
                context = business_context_factory(task_id)
                if not isinstance(context, BusinessExecutionContext) or context.task_id != task_id:
                    raise ValueError("business context task_id does not match reserved task_id")
                # 只有未指定空间的意图可以保留无归属，不能放松显式空间和Owner边界。
                if (context.owner_id != business_context_intent.owner_id
                        or business_context_intent.requested_space_id is not None and not context.space_id):
                    raise ValueError("business context owner/space mismatch")
                if (business_context_intent.requested_space_id is not None
                        and business_context_intent.requested_space_id != context.space_id
                        or business_context_intent.project_ref != context.project_ref
                        or business_context_intent.binding_id != context.binding_id):
                    raise ValueError("business context selection conflicts with intent")
                metadata.update(business_context_intent=intent, business_context=context.to_dict())
            task = SessionTask(
                task_id=task_id, sender_thread_id=str(draft.sender_thread_id or ""),
                target_thread_id=str(draft.target_thread_id or ""), goal=str(draft.goal or ""),
                body_guidance_id=str(draft.body_guidance_id or ""), body_dedupe_key=str(draft.body_dedupe_key or ""),
                dedupe_key=key, origin_task_id=str(draft.origin_task_id or ""),
                created_at=current, updated_at=current, metadata=metadata,
            )
            path = self._path(task.task_id)
            body_key = str(draft.body_dedupe_key or "").strip()
            ref = kept_files.active_ref(path)
            if ref is None:
                with self._list_index().track_task_change(path):
                    write_json_file_atomic(path, task.to_dict())
                    self._write_lookup_indexes(key, body_key, task.task_id)
            else:
                from .store_threads import _update_locked_kept_row

                lookups = self._lookup_rows(key, body_key)
                with ExitStack() as held:
                    for row_path in (path, *(item[0] for item in lookups)):
                        held.enter_context(locked_json_path(row_path))
                    with self._list_index().track_task_change(path), kept_files.transaction(ref.root, scope="user", durable=False):
                        def insert(_data, exists):
                            if exists:
                                raise FileExistsError("session task already exists: retained_rows=1")
                            return task.to_dict()

                        _update_locked_kept_row(path, insert)
                        for lookup, schema in lookups:
                            def bind(data, exists, schema=schema):
                                if exists and data.get("task_id") != task.task_id:
                                    raise ValueError("session task lookup belongs to a different task: retained_rows=1")
                                return {**data, "schema_version": schema, "task_id": task.task_id}

                            _update_locked_kept_row(lookup, bind)
            return task

    def _validate_business_owner(self, draft: SessionTaskDraft, owner_id: str) -> None:
        from .store_threads import ThreadStore

        threads = ThreadStore(self.storage)
        for thread_id in (draft.sender_thread_id, draft.target_thread_id):
            thread = threads.require(thread_id)
            if thread.owner_id != owner_id:
                raise ValueError("business task owner mismatch")

    def _reserve_creation_id(self, key: str, fingerprint: str) -> str:
        if not key:
            return new_id("stask")
        report = read_json_file_report(self._dedupe_path(key), context="session_task.reserve")
        if report.load_error is not None:
            raise ValueError("session task dedupe index is unreadable")
        reservation = report.payload
        if reservation:
            if reservation.get("intent_fingerprint") != fingerprint:
                raise ValueError("IDEMPOTENCY_CONFLICT: reserved task input changed")
            task_id = reservation.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("session task reservation is invalid")
            return task_id
        task_id = new_id("stask")
        write_json_file_atomic(self._dedupe_path(key), {
            "schema_version": "session_task_dedupe.v1", "task_id": task_id,
            "intent_fingerprint": fingerprint,
        })
        return task_id

    # LLM: 幂等重放：同 dedupe_key 且同输入返回原记录（不新建、不改状态）；同键异文报错。
    # 函数用途: 按键重放一条已存在的会话任务；没有可重放的记录时返回 None。
    def _replay_existing(self, dedupe_key: str, draft: SessionTaskDraft) -> SessionTask | None:
        if not dedupe_key:
            return None
        existing = self._find_by_dedupe_key(dedupe_key)
        if existing is None:
            return None
        if not _draft_matches(existing, draft):
            raise ValueError("session task dedupe key reused with different input")
        return existing

    # LLM: 索引只是查找用，权威仍是每任务文件；键为空表示不需要该索引，不写文件。
    # 函数用途: 写去重索引与正文反向索引。
    def _write_lookup_indexes(self, dedupe_key: str, body_dedupe_key: str, task_id: str) -> None:
        for path, schema in self._lookup_rows(dedupe_key, body_dedupe_key):
            _write_index(path, schema, task_id)

    def _lookup_rows(self, dedupe_key, body_dedupe_key):
        pairs = (
            (self._dedupe_path(dedupe_key), "session_task_dedupe.v1", dedupe_key),
            (self._body_index_path(body_dedupe_key), "session_task_body_index.v1", body_dedupe_key),
        )
        return [(path, schema) for path, schema, key in pairs if key]

    # LLM: 正文反向索引只做查找，权威仍是每任务文件；坏索引返回 None，不把读坏当"没有任务"处理。
    # 函数用途: 按目标 guidance 队列键找回它对应的会话任务。
    def load_by_body_dedupe_key(self, body_dedupe_key: str) -> SessionTask | None:
        key = str(body_dedupe_key or "").strip()
        if not key:
            return None
        return self._load_task_by_index(self._body_index_path(key), context="conversation.session_task.body_index")

    # LLM: 正文要在记录之后写入才能带上任务编号，所以记录先以空正文 id 落盘，随后由这里补上。
    #   原子updater锁内重读最新记录，只补空引用（同一引用即幂等）；状态（含并发已提交的取消终态）、取消/执行
    #   控制与其它元数据原样保留，不用锁外旧快照整条覆盖。已绑其它引用时返回当前记录不报错；索引在释放任务锁后发布。
    # 函数用途: 把刚写入的正文 id 绑到它所属的会话任务记录上。
    def bind_body(self, task_id: str, body_guidance_id: str) -> SessionTask | None:
        selected, guidance_id = str(task_id or "").strip(), str(body_guidance_id or "").strip()
        if not selected:
            return None
        if not guidance_id:
            return self.load(selected)

        def bind(payload):
            latest = SessionTask.from_dict(payload)
            if latest.task_id != selected:
                raise ValueError(f"conversation session task is unreadable: {selected}")
            if latest.body_guidance_id:
                return payload
            return {**payload, "body_guidance_id": guidance_id, "updated_at": time.time()}

        return self._update_task_if_present(selected, bind)

    # LLM: 绑定只在非终态且尚未绑定其它回合时生效；同回合重复确认幂等，不覆盖已有绑定。
    #   目标回合结束（任务转终态）后不再绑定新回合，避免把取消打到后来的一轮上。
    # 函数用途: 把一条任务绑定到目标会话正在执行它的那个回合。
    def bind_turn(self, task_id: str, *, turn_id: str, now: float | None = None) -> SessionTask | None:
        bound_turn = str(turn_id or "").strip()
        current = self.load(task_id)
        if current is None:
            return None
        if current.status in SESSION_TASK_TERMINAL_STATUSES or current.conversation_request_id:
            return current
        if not bound_turn:
            return current
        if current.status in (SESSION_TASK_QUEUED, SESSION_TASK_ACCEPTED):
            return self.advance(
                task_id,
                SessionTaskUpdate(status=SESSION_TASK_ACCEPTED, conversation_request_id=bound_turn),
                now=now,
            )
        return current

    # LLM: 状态推进只允许既定迁移；非法迁移不改文件，抛 ValueError 让调用方按结构化错误处理。
    #   终态不可被普通生命周期改写；取消只能从非终态发起。
    # 函数用途: 原子推进一条会话任务的状态与结果字段。
    def advance(self, task_id: str, update: SessionTaskUpdate, *, now: float | None = None,
                expected_owner_epoch: int | None = None) -> SessionTask:
        from ..concurrency.lock_order import LockLevel, path_category
        from ..user_space.owner_epoch import check_store_terminal_epoch

        target_status = str(update.status or "").strip()
        if target_status not in SESSION_TASK_STATUSES:
            raise ValueError(f"unknown session task status: {target_status}")
        current = now if now is not None else time.time()

        # LLM: 锁内重读最新记录再校验迁移；并发下只有一个写入方成功，避免双账；既有终态含空result_refs一律保留原值。
        # 函数用途: 在原子更新内校验并应用状态迁移与一次写定结果身份。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            if target_status in SESSION_TASK_TERMINAL_STATUSES:
                check_store_terminal_epoch(self.storage, expected_owner_epoch)
            latest = SessionTask.from_dict(data)
            if not _transition_allowed(latest.status, target_status):
                raise ValueError(
                    f"illegal session task transition: {latest.status} -> {target_status}"
                )
            metadata = latest.metadata
            result_refs = tuple(update.result_refs) if update.result_refs else latest.result_refs
            if latest.status in SESSION_TASK_TERMINAL_STATUSES:
                # G7-R2（MSG-031）：一切既有终态（含合法无产物的空元组）结果路径一次写定，绝不允许迟到重放追加或替换路径。
                result_refs = latest.result_refs
            artifacts = [item for item in map(_result_artifact_item, update.result_artifacts) if item is not None]
            if (artifacts and target_status in SESSION_TASK_TERMINAL_STATUSES
                    and SESSION_TASK_RESULT_ARTIFACTS_KEY not in latest.metadata):
                # 映射一次写定：新终态迁移写入；旧终态缺键只接受一次回填；已有映射后相同或不同重放都保留原值。
                metadata = {**latest.metadata, SESSION_TASK_RESULT_ARTIFACTS_KEY: artifacts}
            diagnostics = public_delivery_artifact_diagnostics(update.delivery_artifact_diagnostics)
            if (diagnostics and target_status in SESSION_TASK_TERMINAL_STATUSES
                    and DELIVERY_ARTIFACT_DIAGNOSTICS_KEY not in latest.metadata):
                metadata = {**metadata, DELIVERY_ARTIFACT_DIAGNOSTICS_KEY: diagnostics}
            updated = replace(
                latest,
                status=target_status,
                summary=str(update.summary or latest.summary) if update.summary else latest.summary,
                result_refs=result_refs,
                metadata=metadata,
                conversation_request_id=update.conversation_request_id or latest.conversation_request_id,
                task_run_id=update.task_run_id or latest.task_run_id,
                failure_code=update.failure_code or latest.failure_code,
                updated_at=current,
            )
            return updated.to_dict()

        path = self._path(task_id)
        with path_category(path, LockLevel.TASK_STORE):
            self._update_task(task_id, updater, after_write=lambda _: self._learning_index().publish(path))
        loaded = self.load(task_id)
        assert loaded is not None
        return loaded

    def bind_execution(self, task_id: str, *, task_run_id: str, target_thread_id: str) -> SessionTask:
        """反向locator可幂等修复；JSON与SQLite不是跨存储事务，失败必须阻止模型启动。"""
        def bind(data):
            task = SessionTask.from_dict(data)
            if (task.target_thread_id != target_thread_id or not task_run_id
                    or task.task_run_id and task.task_run_id != task_run_id):
                raise ValueError("session task execution binding conflict")
            return replace(task, task_run_id=task_run_id).to_dict()

        payload = self._update_task(task_id, bind)
        return SessionTask.from_dict(payload)

    # LLM: 续跑交付回执与回复编号绑定：锁内核对或合并 non-empty reply_message_id 与 result_report_receipt，
    #   不回退 task.status，不冲掉并发 metadata 其它键。锁外发布列表索引。
    # 函数用途: 原子记录回合回复消息 ID 与回报回执，完成交付链路关联。
    def record_turn_reply_linkage(
        self,
        task_id: str,
        *,
        reply_message_id: str = "",
        result_report_receipt: str = "",
    ) -> SessionTask | None:
        selected = str(task_id or "").strip()
        if not selected:
            return None
        reply_id = str(reply_message_id or "").strip()
        report_receipt = str(result_report_receipt or "").strip()
        if not reply_id and not report_receipt:
            return self.load(selected)

        def update(payload: dict[str, Any]) -> dict[str, Any]:
            task = SessionTask.from_dict(payload)
            metadata = dict(task.metadata or {})
            updates: dict[str, Any] = {}
            if reply_id and metadata.get("reply_message_id") != reply_id:
                updates["reply_message_id"] = reply_id
            if report_receipt and metadata.get("result_report_receipt") != report_receipt:
                updates["result_report_receipt"] = report_receipt
            if not updates:
                return payload
            return replace(task, metadata={**metadata, **updates}).to_dict()

        return self._update_task_if_present(selected, update)

    # LLM: 链深按 origin_task_id 结构化遍历，不信任模型传的深度；环或坏链返回一个足够大的值让调用方拒绝。
    # 函数用途: 计算一条任务在派活链上的深度（根为 0）。
    def chain_depth(self, task: SessionTask, *, limit: int = 64) -> int:
        depth = 0
        current = str(task.origin_task_id or "").strip()
        seen: set[str] = {task.task_id}
        while current and depth < limit:
            if current in seen:
                return limit
            seen.add(current)
            parent = self.load(current)
            if parent is None:
                break
            depth += 1
            current = str(parent.origin_task_id or "").strip()
        return depth

    # LLM: 去重索引只做查找，权威仍是每任务的 canonical 文件；坏索引返回 None 让调用方新建。
    # 函数用途: 按 dedupe_key 查找既有任务。
    def _find_by_dedupe_key(self, key: str) -> SessionTask | None:
        return self._load_task_by_index(self._dedupe_path(key), context="conversation.session_task.dedupe")

    def _load_task_by_index(self, path: Path, *, context: str) -> SessionTask | None:
        present = kept_files.exists(path) if kept_files.active_ref(path) is not None else path.exists()
        if not present:
            return None
        report = read_json_file_report(path, context=context)
        if report.load_error is not None or not report.payload:
            return None
        task_id = str((report.payload or {}).get("task_id") or "")
        return self.load(task_id) if task_id else None

    # LLM: 目录布局由 storage 提供；缺失时按无任务处理，不在这里创建目录。
    # 函数用途: 返回会话任务目录。
    def _dir(self) -> Path:
        return self.storage.session_tasks_dir

    # LLM: 文件名用 safe_file_stem 拒绝式校验，ID 直接拼路径是注入面。
    # 函数用途: 返回一条会话任务的 canonical 文件路径。
    def _path(self, task_id: str) -> Path:
        return self._dir() / f"{safe_file_stem(str(task_id or ''))}.json"

    # LLM: 去重索引按 key 派生文件名；key 可能含冒号等字符，经 safe_file_stem 归一。
    # 函数用途: 返回去重索引文件路径。
    def _dedupe_path(self, key: str) -> Path:
        return self._dir() / "dedupe" / f"{safe_file_stem(str(key or ''))}.json"

    # LLM: 正文索引与 dedupe 索引分开，避免两套键互相覆盖；文件名同样经 safe_file_stem 归一。
    # 函数用途: 返回任务正文队列键的反向索引文件路径。
    def _body_index_path(self, key: str) -> Path:
        return self._dir() / "body" / f"{safe_file_stem(str(key or ''))}.json"


# LLM: 目标会话确认消费任务正文（guidance ack）后调用；只按结构化字段（origin_kind + 正文队列键）认任务，
#   不解析正文。绑定失败不抛给调用方（ack 主流程不能被任务账本影响），返回真正绑定到该回合的条数。
# 函数用途: 把已被目标回合消费的会话任务正文绑到该回合，完成 accepted 与 request id 的写入。
def bind_session_task_turns(store: object, entries: object, turn_id: str) -> int:
    from .session_messaging import SESSION_TASK_ORIGIN_KIND

    tasks = getattr(store, "session_tasks", None)
    bound_turn = str(turn_id or "").strip()
    if tasks is None or not bound_turn:
        return 0
    bound = 0
    for entry in list(entries or ()):
        key = _session_task_body_key(entry, SESSION_TASK_ORIGIN_KIND)
        if key and _bind_one_task_body(tasks, key, bound_turn):
            bound += 1
    return bound


# LLM: 单条绑定的失败只影响这一条（读坏索引、非法迁移都不抛给 ack 主流程），返回是否真的绑到了该回合。
# 函数用途: 把一条任务正文对应的任务绑到目标回合，返回是否绑定成功。
def _bind_one_task_body(tasks: object, body_key: str, bound_turn: str) -> bool:
    try:
        task = tasks.load_by_body_dedupe_key(body_key)
        if task is None:
            return False
        if str(task.conversation_request_id or "") == bound_turn:
            # 已经绑到同一个回合：这是幂等命中，不是"没绑上"。调用方按返回值判断是否落账，
            # 报 False 会让认领时的绑定看起来失败（真实链路上就表现为"任务一直没绑定"）。
            return True
        updated = tasks.bind_turn(task.task_id, turn_id=bound_turn)
    except (OSError, ValueError, TypeError):
        return False
    return str(getattr(updated, "conversation_request_id", "") or "") == bound_turn


# LLM: 只按结构化 metadata 判定"这条 guidance 是不是某条会话任务的正文"；不解析正文、不看自然语言。
# 函数用途: 从一条 guidance 条目里取出它引用的会话任务正文队列键；不是任务正文时返回空串。
def _session_task_body_key(entry: object, origin_kind: str) -> str:
    metadata = getattr(entry, "metadata", None)
    if not isinstance(metadata, dict):
        return ""
    if str(metadata.get("origin_kind") or "") != origin_kind:
        return ""
    return str(metadata.get("dedupe_key") or "").strip()


# LLM: 状态机唯一权威：只允许 queued→accepted、accepted→done/failed、queued/accepted→cancelled；
#   终态不再改；同状态重复写入视为幂等（幂等重放返回原记录，不算非法迁移）。
# 函数用途: 判断一次状态迁移是否合法。
def _transition_allowed(current: str, target: str) -> bool:
    if current == target:
        return True
    if current in SESSION_TASK_TERMINAL_STATUSES:
        return False
    if current == SESSION_TASK_QUEUED:
        return target in {SESSION_TASK_ACCEPTED, SESSION_TASK_CANCELLED, SESSION_TASK_FAILED}
    if current == SESSION_TASK_ACCEPTED:
        return target in {SESSION_TASK_DONE, SESSION_TASK_FAILED, SESSION_TASK_CANCELLED}
    return False


def cleanup_frozen_runner_stop(runner: dict[str, Any]) -> dict[str, Any]:
    from ..subagents.cancellation_hosts import FrozenRunnerStop, cleanup_runner_stop

    return cleanup_runner_stop(FrozenRunnerStop(**runner))


def freeze_main_only_task_resources(scope: Any) -> Any:
    from ..subagents.cancellation import FrozenSubagentStops
    from ..tooling.process_resource_stop import freeze_process_stop
    from .task_resources import FrozenTaskResources

    return FrozenTaskResources(freeze_process_stop(scope), FrozenSubagentStops())


__all__ = [
    "SESSION_TASK_ACCEPTED",
    "SESSION_TASK_CANCELLED",
    "SESSION_TASK_DONE",
    "SESSION_TASK_FAILED",
    "SESSION_TASK_QUEUED",
    "SESSION_TASK_STATUSES",
    "SESSION_TASK_TERMINAL_STATUSES",
    "has_open_obligation",
    "SessionTask",
    "SessionTaskStore",
    "bind_session_task_turns",
    "cleanup_frozen_runner_stop",
    "freeze_main_only_task_resources",
]
