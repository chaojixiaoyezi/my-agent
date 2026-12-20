# LLM: 子代理创建的 runtime.db 权威主链写入（Task→TaskRun→root AgentRun→pending AgentAttempt→Delegation→runtime_events）
#   只在这里；调用方是 SubAgentBaseService.create_run，顺序固定为“物化会话线程之后、落盘任务之前”。
#   有 home 上下文时 fail-closed：库未挂载或写入失败都抛错，任务不落地；LOCAL_UNMANAGED 只走投影。
#   成功后把链身份回存任务属性（runner 激活 attempt、授权门比对 task_id 共用）。改动时联查
#   test_runtime_db_main_chain 与 test_decision_subagent 的崩溃重试用例。
# 模块用途: 为新建子代理写入唯一权威运行记录，并把记录身份回存到任务属性。
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...common.process_identity import process_birth
from ...runtime_db.recovery_guard import retry_transient_sqlite_busy
from ..authorization_gate import AuthorizationError
from ..models import SubAgentTask

if TYPE_CHECKING:
    from .base import CreateRunParams
    from .persistence.service import InitialRunFiles


# LLM: 行为与原 SubAgentBaseService._write_authority_records 逐行一致，只把 self.manager 换成显式 manager；
#   有写库副作用，失败按原口径记告警并原样抛出。
# 函数用途: 创建子代理时写入权威运行链并回存链身份；没有权威库且非托管模式时直接返回。
def write_create_run_authority(manager: Any, task: SubAgentTask, params: CreateRunParams,
                               initial: InitialRunFiles | None = None) -> None:
    """R1：create_run 权威主链写入（A.4/A.5/A.6/A.7/A.9）。

    单事务落 Task→TaskRun→root AgentRun→第一个 pending AgentAttempt→(child)
    Delegation→runtime_events；conversation_task_id/thread_id 同事务进
    tasks 行，ConversationTaskLink 不再独立权威。owner_home_dir 为空
    （无 home 上下文）时无权威库，只走投影（向后兼容）。

    F8（fail-closed）：有 home 上下文时权威写入不允许静默失败——缺记录
    的 run 会被授权门按"权威记录缺失"拒绝（B.6），成为不可管理的幻影；
    故 attach 降级（repo None）或写入失败一律抛错，任务创建不落地。
    """
    repo = getattr(manager, "runtime_db", None)
    if repo is None:
        from ...runtime_db.execution_mode import expects_managed_authority

        if expects_managed_authority(manager):
            err = AuthorizationError(
                f"create_run: 权威库不可用（ExecutionMode.MANAGED 但 "
                f"runtime.db 未挂载，run={task.id} 拒绝创建）"
            )
            try:
                err._run_authority_not_committed = True
            except Exception:
                pass
            raise err
        if initial is not None:
            with initial.publish():
                pass
        return  # LOCAL_UNMANAGED（纯文件层/投影）→ 只走投影（显式选择）
    attrs = params.attributes if isinstance(params.attributes, dict) else {}
    task_attrs = getattr(task, "attributes", None)
    constraints_data = (
        task_attrs.get("delegation_constraints")
        if isinstance(task_attrs, dict) and "delegation_constraints" in task_attrs
        else attrs.get("delegation_constraints")
        if isinstance(attrs, dict) and "delegation_constraints" in attrs
        else None
    )
    owner_id = str(task.owner or params.owner or "").strip()
    if not owner_id:
        owner_id = str(getattr(manager, "owner_id", "") or "").strip()
    try:
        try:
            parent = params.host_parent_execution
            context = params.business_context
            if context is not None and context.owner_id != owner_id:
                raise ValueError("business child owner mismatch")
            if context is not None and parent is None and params.parent_id:
                raise ValueError("business child requires verified host parent execution")
            metadata = ({"business_context": context.to_dict(), "session_task_ref": context.task_id}
                        if context is not None and parent is None else None)
            call_kwargs: dict[str, Any] = {
                "owner_id": owner_id,
                "goal": str(task.goal or "").strip(),
                "conversation_task_id": str(attrs.get("conversation_task_id") or "").strip(),
                "thread_id": str(attrs.get("conversation_thread_id") or "").strip(),
                "run_id": str(task.id or "").strip(),
                "role": str(task.role or "").strip(),
                "parent_run_id": parent.run_id if parent is not None else str(params.parent_id or "").strip(),
                "attempt_status": "pending",
                **({"host_parent_execution": parent} if parent is not None else {}),
                **({"task_run_metadata": metadata} if metadata is not None else {}),
                **({"delegation_scope": constraints_data} if constraints_data is not None else {}),
            }

            if initial is not None:
                call_kwargs.update(identity=initial.identity, publish=initial.publish)
            if origin := _planning_origin(manager, task):
                call_kwargs["planning_origin"] = origin
            caller_budget = 0.0 if getattr(repo, "existing_only", False) else None
            record = retry_transient_sqlite_busy(
                lambda: repo.record_run_creation(**call_kwargs),
                budget_seconds=caller_budget,
            )
        except Exception as err:
            if not getattr(err, "_after_commit", False):
                try:
                    err._run_authority_not_committed = True
                except Exception:
                    pass
            raise
    except (OSError, KeyError, sqlite3.Error) as exc:
        # 权威写入失败不再吞掉：有 home 时记录缺失 = 门后拒绝（fail-closed）。
        logging.getLogger(__name__).warning(
            "runtime.db 权威写入失败(run=%s): %s", task.id, exc, exc_info=True
        )
        raise
    # seq 253 闭合：链身份回存任务属性——runner 启动时激活 pending attempt、
    # run scope 携带 DB task_id（授权门比对键）都要从这里拿，不另起查询。
    if initial is None:
        _persist_runtime_authority_attrs(task, record)


# 准备副本只接受仓储预分配的身份，旧的直接提交路径取同一事务回执。
def _persist_runtime_authority_attrs(task: SubAgentTask, record: dict[str, object]) -> None:
    """回存权威链身份到任务属性（save 前调用）。

    暂存副本在提交前不向调用方或读者发布。
    子代理 runner 启动（attempt 轮换）、授权门比对（scope task_id）共用这份
    单一权威来源，不另起查询。
    """
    attrs = dict(getattr(task, "attributes", {}) or {})
    attrs["runtime_authority"] = {
        "task_id": str(record.get("task_id") or "").strip(),
        "task_run_id": str(record.get("task_run_id") or "").strip(),
        "agent_run_id": str(record.get("agent_run_id") or "").strip(),
        "attempt_id": str(record.get("attempt_id") or "").strip(),
    }
    task.attributes = attrs


_PLANNING_SCHEMA = "subagent-planning-origin.v1"
_SCHEDULED = ("defer_start", "long_running", "service_window_seconds", "persistent_goal", "scheduled_run_deadline_at")


def planning_owner_home(workspace, task):
    """仅认可同一托管项目的前台直接子代；未绑定或故意延后的工作仍能由原调度器接手。"""
    from ...user_space.owner_resolver import _owner_home_in, owner_identity_from_owner_id

    owner = task.owner
    if (not owner or not workspace.is_absolute() or len(workspace.parents) < 5
            or not task.parent_id or task.parent_id != task.root_id
            or any(task.attributes.get(k) for k in _SCHEDULED)
            or not all(isinstance(task.attributes.get(k), str) and task.attributes[k].strip()
                       for k in ("conversation_task_id", "conversation_thread_id"))):
        return None
    home = workspace.parents[4]
    if (workspace.name != "subagents" or workspace.parent.parent != home / "workspace/runtime/workspaces"
            or workspace.resolve(strict=True) != workspace):
        return None
    identity = owner_identity_from_owner_id(owner)
    owners = home.parents[len(owner.split("/")) - 1]
    if owners.name != "owners" or _owner_home_in(owners, identity) != home:
        return None
    return home


def planning_identity(workspace, task):
    """派发前的不可变来源；不读原项目目录，因此用户移走项目不影响归档内核验。"""
    from ...memory_archive.task_workspace import subagent_task_workspace_paths
    from ...runtime_db.schema import runtime_db_path

    root = subagent_task_workspace_paths(workspace, task).root
    home = workspace.parents[4]
    if root != workspace / "tasks" / task.root_id:
        # 宿主的落盘键是结构化任务/执行/请求编号的摘要，不能把目录名当成 parent_id。
        if (root.parent.parent != home / "runs" or date.fromisoformat(root.parent.name).isoformat() != root.parent.name
                or len(root.name) != 24 or any(c not in "0123456789abcdef" for c in root.name)):
            raise ValueError("非标准运行归档")
    if ".." in root.parts:
        raise ValueError("运行归档身份不完整")
    info = workspace.stat()
    conversations = workspace.parent / "conversations"
    if conversations.resolve(strict=True) != conversations:
        raise ValueError("会话目录身份不完整")
    store = conversations.stat()
    db = runtime_db_path(home).stat()
    project = hashlib.sha256(os.fsencode(f"{workspace}\0{info.st_dev}:{info.st_ino}")).hexdigest()
    return {"schema": _PLANNING_SCHEMA, "project": project,
            "store": f"{store.st_dev}:{store.st_ino}", "database": f"{db.st_dev}:{db.st_ino}",
            "archive": hashlib.sha256(os.fsencode(root)).hexdigest(),
            "thread": task.attributes.get("conversation_thread_id", ""),
            "task": task.attributes.get("conversation_task_id", ""), "request": task.initiating_request_id,
            "owner": task.owner, "run": task.id,
            "root": task.root_id, "parent": task.parent_id, "created": task.created_at}


def _planning_origin(manager, task):
    """首次登记才铸造；不接受任务 attributes 自报。非标准、跨域或不支持内核身份的环境不签发。"""
    from .persistence.owner_capacity import planning_host_domain

    if task.owner != getattr(manager, "owner_id", None) or not getattr(manager, "workspace", None):
        return None
    workspace = Path(manager.workspace)
    storage = getattr(getattr(manager, "conversation_store", None), "storage", None)
    if getattr(storage, "root", None) != workspace.parent / "conversations":
        return None
    try:
        home = planning_owner_home(workspace, task)
        if home is None or str(home) != manager.owner_home_dir:
            return None
        pid = os.getpid()
        birth = process_birth(pid)
        domain = planning_host_domain()
        if not birth or not domain:
            return None
        token = f"kernel:{birth}" if sys.platform == "darwin" else f"proc:{birth}"
        return dict(planning_identity(workspace, task), pid=pid, birth=token, domain=domain)
    except (OSError, ValueError, IndexError):
        return None
