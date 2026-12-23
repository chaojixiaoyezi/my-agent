"""接班进程在通用崩溃恢复前核收原后台交接引用。"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..common.heartbeat import start_fingerprint_is_valid
from ..common.opaque_id import is_opaque_id
from ..common.startup_checkpoint import startup_checkpoint
from ..gateway_parts.daemon_metadata import complete_process_identity, process_identity_is_live
from ..gateway_parts.restart_service import COMPLETED_SCHEMA, update_checkpoint_ready
from ..runtime_db.recovery_guard import RUNTIME_WRITE_BUSY_TIMEOUT_MS
from ..runtime_db.repository import RuntimeRepository
from ..runtime_db.schema import runtime_db_path
from ..runtime_errors import DataCorruptionError, RecoverableRuntimeError, runtime_error_report
from ..scheduler.repository import SchedulerRepository
from ..user_space.owner_resolver import (
    home_paths_with_owner,
    owner_identity_from_owner_id,
    resolve_owner_home,
)
from .background_process_owner import canonical_observation_owner_id
from .background_shutdown import SHUTDOWN_WAIT_SECONDS
from .run_claim import detached_task_claim_scope_id
from .store import ConversationStore


class BackgroundHandoffRecoveryError(RecoverableRuntimeError):
    error_code = "GATEWAY_BACKGROUND_HANDOFF_RECOVERY_UNAVAILABLE"

    def __init__(self, ref: dict, cause: BaseException, recovered_count: int) -> None:
        self.details = {
            "claim_id": ref["claim_id"], "wake_id": ref["pending_wake"], "recovered_count": recovered_count,
            "cause": runtime_error_report(cause, context="gateway.startup.background_handoff"),
            "side_effect_state": "possibly_committed",
            "next_step": "恢复所列账本的可用性后重启 Gateway。原交接标记保留，会按原代次核对，勿另行重投唤醒。",
        }
        super().__init__(f"后台交接账本读取或提交失败（{type(cause).__name__}），原交接标记待复核。")


def recover_background_handoff(agent, marker: dict | None) -> dict:
    """只消费最终准许且原进程已退出的标记。短暂存储故障交由启动者保留标记。"""
    report = {"recovered": [], "rejected": []}
    if not marker:
        return report
    cleanup = marker.get("cleanup_result")
    if not isinstance(cleanup, dict) or cleanup.get("status") != "safe_background_handoff":
        return report
    refs = marker.get("background_resume_refs")
    identity = complete_process_identity(marker.get("old_process_identity"))
    request_id = marker.get("request_id")
    if (marker.get("schema") != COMPLETED_SCHEMA or cleanup.get("handover_allowed") is not True
            or cleanup.get("predecessor_exit_required") is not True or not isinstance(refs, list)
            or not _key(request_id) or identity is None or identity["pid"] != marker.get("old_pid")
            or process_identity_is_live(identity) is not False):
        report["rejected"].append({"reason": "background_predecessor_unconfirmed"})
        return report
    for ref in refs:
        startup_checkpoint(paced=True)
        if isinstance(ref, dict) and (ref.get("curator") is True or ref.get("reselect_lane") is True):
            continue
        if not _valid_ref(ref, identity):
            report["rejected"].append({"reason": "background_resume_ref_incomplete"})
            continue
        try:
            reason = _recover_ref(agent, ref, identity["pid"], request_id)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            raise BackgroundHandoffRecoveryError(ref, exc, len(report["recovered"])) from exc
        item = {"claim_id": ref["claim_id"], "wake_id": ref["pending_wake"]}
        if reason:
            report["rejected"].append({**item, "reason": reason})
        else:
            report["recovered"].append(item)
    return report


def check_update_predecessor(marker):
    identity = complete_process_identity(marker.get("old_process_identity"))
    if (not update_checkpoint_ready(marker) or not _key(marker.get("request_id"))
            or process_identity_is_live(identity) is not False):
        raise RuntimeError("原 Gateway 退出或更新交接凭据尚未确认")
    return identity


def recover_update_pages(agent, marker, *, limit):
    """Process due scheduler candidates first; never overlap the generic crash sweep.

    Keep the original marker until all pages are verified. Reopening after interruption
    is safe: the scheduler epoch, pending wake and runtime generation are compared
    again in the original stores, including on a retry of a partially applied page.
    """
    identity = check_update_predecessor(marker)
    request_id = marker["request_id"]
    page_size = min(32, max(1, int(limit)))
    report = {"recovered": [], "rejected": []}
    count = 0
    for due in (True, False):
        for ref in marker["update_resume_refs"]:
            startup_checkpoint(paced=True)
            if not isinstance(ref, dict) or not _key(ref.get("claim_id")) or not _key(ref.get("pending_wake")):
                raise RuntimeError("更新交接引用不完整")
            if (ref.get("scheduler_claim") is not None) != due:
                continue
            try:
                reason = _recover_update_ref(agent, ref, identity, request_id)
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                raise BackgroundHandoffRecoveryError(ref, exc, count) from exc
            item = {"claim_id": ref["claim_id"], "wake_id": ref["pending_wake"]}
            if reason:
                report["rejected"].append({**item, "reason": reason})
            else:
                count += 1
                report["recovered"].append(item)
            if len(report["recovered"]) + len(report["rejected"]) >= page_size:
                yield report
                report = {"recovered": [], "rejected": []}
    if report["recovered"] or report["rejected"]:
        yield report


def _recover_update_ref(agent, candidate, identity, request_id):
    """Resolve a locator into an original claim proof, never an executable payload."""
    if candidate.get("commit_unsettled") is not False:
        return "background_commit_outcome_unconfirmed"
    thread = candidate.get("thread_id")
    if not all(_key(candidate.get(key)) for key in ("thread_id", "claim_id", "pending_wake")):
        return "background_resume_ref_incomplete"
    resolved = _resolve_stores(agent, candidate, checkpoint=True)
    if resolved is None:
        return "background_owner_scope_changed"
    home, store = resolved
    wake_id = candidate["pending_wake"]
    try:
        wake = store.wakes.pending_one(wake_id, deadline=time.monotonic() + SHUTDOWN_WAIT_SECONDS)
    except (DataCorruptionError, ValueError):
        return "background_wake_not_pending"
    if (wake is None or wake.wake_signal_id != wake_id or wake.thread_id != thread
            or wake.status != "pending" or wake.handled_at):
        return "background_wake_not_pending"
    scope = candidate.get("claim_scope_id")
    if scope != thread and (not wake.root_task_id or scope != detached_task_claim_scope_id(thread, wake.root_task_id)):
        return "background_claim_identity_changed"
    try:
        row, error = store.claims.load_report(thread, claim_scope_id=scope)
    except KeyError:
        return "background_thread_missing"
    if error is not None:
        if error.get("error_type") in {"DataCorruptionError", "JSONDecodeError", "UnicodeDecodeError"}:
            return "background_claim_corrupt"
        raise OSError("原后台领取读取失败")
    if (row.get("claim_id") != candidate["claim_id"] or row.get("owner_process") != identity
            or row.get("status") not in {"running", "cancelled"} or row.get("cancel_requested")):
        return "background_claim_identity_changed"
    authority = row.get("runtime_authority")
    generation = None
    if authority is not None:
        if not isinstance(authority, dict) or not _key(authority.get("attempt_id")):
            return "background_attempt_identity_changed"
        path = runtime_db_path(home.owner_home_dir)
        try:
            if path.resolve(strict=True) != path:
                return "background_runtime_path_changed"
        except FileNotFoundError:
            return "background_runtime_missing"
        repo = RuntimeRepository(path, existing_only=True, read_only=True)
        attempt_id = authority["attempt_id"]
        attempt = repo.get_attempt(attempt_id)
        if attempt is None:
            return "background_attempt_identity_changed"
        if repo.unsettled_attempt_operations(attempt_id) or repo.attempt_has_uncertain_operation_effects(attempt_id):
            return "background_attempt_effect_unsettled"
        generation = attempt["attempt_generation"]
    ref = {**candidate, "resume": True, "claim_owner_process": identity,
           "reason": wake.reason, "wake_task_id": str(wake.root_task_id or ""),
           "task_id": row.get("task_id"), "runtime_authority": authority, "attempt_generation": generation}
    if not _valid_ref(ref, identity):
        return "background_resume_ref_incomplete"
    return _recover_ref(agent, ref, identity["pid"], request_id, checkpoint=True)


def _key(value: object) -> bool:
    return is_opaque_id(value, kind="background_restart_ref")


def _valid_ref(ref: object, identity: dict) -> bool:
    if not isinstance(ref, dict) or ref.get("resume") is not True:
        return False
    if not all(_key(ref.get(key)) for key in ("claim_id", "thread_id", "pending_wake")) or not all(
        isinstance(ref.get(key), str) for key in ("task_id", "wake_task_id", "claim_scope_id", "reason")
    ):
        return False
    scope = ref["claim_scope_id"]
    if scope != ref["thread_id"] and (not ref["task_id"] or scope != detached_task_claim_scope_id(
        ref["thread_id"], ref["task_id"],
    )):
        return False
    if complete_process_identity(ref.get("claim_owner_process")) != identity or not (
        isinstance(ref.get("runner_start_time"), str) and start_fingerprint_is_valid(ref["runner_start_time"])
    ):
        return False
    authority = ref.get("runtime_authority")
    if authority is not None and (not isinstance(authority, dict)
            or authority.get("schema_version") != "conversation_claim_execution.v1"
            or authority.get("claim_id") != ref["claim_id"]
            or not all(_key(authority.get(key)) for key in ("agent_run_id", "attempt_id", "task_id", "run_id", "invocation_run_id"))
            or ref["task_id"] and authority["task_id"] != ref["task_id"]
            or type(ref.get("attempt_generation")) is not int or ref["attempt_generation"] <= 0):
        return False
    scheduler = ref.get("scheduler_claim")
    if scheduler is None:
        return ref["reason"] != "scheduled_job_due"
    return (ref["reason"] == "scheduled_job_due" and isinstance(scheduler, dict)
            and all(_key(scheduler.get(key)) for key in ("run_id", "job_id", "claim_id"))
            and type(scheduler.get("claim_epoch")) is int and scheduler["claim_epoch"] > 0
            and scheduler["run_id"] == ref["wake_task_id"] == ref["task_id"])


def _resolve_stores(agent, ref, *, checkpoint=False):
    # 路径来自原范围内的 claim，冷 owner 仍须在宿主自己的规范 home 中打开已有账本。
    raw_home, raw_root = ref.get("owner_home"), ref.get("conversation_root")
    if (not isinstance(raw_home, str) or not isinstance(raw_root, str)
            or "\x00" in raw_home or "\x00" in raw_root):
        return None
    owner_home, conversation_root = Path(raw_home), Path(raw_root)
    host = agent.home_paths
    if not owner_home.is_absolute() or not conversation_root.is_absolute():
        return None
    owner_id = canonical_observation_owner_id(owner_home)
    if owner_id is None:
        return None
    owner = resolve_owner_home(host.root, owner_identity_from_owner_id(owner_id))
    if owner.home_dir != owner_home:
        return None
    try:
        if owner_home.resolve(strict=True) != owner_home or conversation_root.resolve(strict=True) != conversation_root:
            return None
    except FileNotFoundError:
        return None
    same_owner = owner.home_dir == Path(host.owner_home_dir)
    if same_owner:
        if agent.conversation_store.storage.root == conversation_root:
            return host, agent.conversation_store
        if not checkpoint:
            return None
    # 只有更新停机允许当前 owner 跨 cwd 接班；和冷 owner 一样仅重开原规范会话库。
    if (conversation_root.name != "conversations"
            or conversation_root.parent.parent != owner.workspace_dir / "runtime" / "workspaces"):
        return None
    home = host if same_owner else home_paths_with_owner(host, owner)
    return home, ConversationStore(conversation_root, initialize=False, compact_root=home.owner_compact_dir)


def _scheduler_repo(agent, home) -> SchedulerRepository:
    if home is agent.home_paths:
        return agent.scheduler_repository
    from ..memory_store.owner_resources import build_owner_memory_quota
    from ..scheduler.due_index import SchedulerDueIndex
    from ..user_space.owner_policy import resolve_effective_owner_policy

    return SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind,
        owner_id=home.owner_id, due_owner_id=owner_identity_from_owner_id(home.owner_id).owner_id,
        due_index=SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3"),
        quota_enforcer=build_owner_memory_quota(home, resolve_effective_owner_policy(home)),
        initialize_storage=False,
    )


def _matching_pending_wake(store, ref):
    try:
        wake = store.wakes.pending_one(ref["pending_wake"], deadline=time.monotonic() + SHUTDOWN_WAIT_SECONDS)
    except (DataCorruptionError, ValueError):
        return False
    if (wake is None or wake.wake_signal_id != ref["pending_wake"] or wake.thread_id != ref["thread_id"]
            or str(wake.root_task_id or "") != ref["wake_task_id"] or wake.reason != ref["reason"] or wake.handled_at):
        return False
    scheduler = ref.get("scheduler_claim")
    return scheduler is None or (wake.metadata.get("scheduler_run_id") == scheduler["run_id"]
                                 and wake.metadata.get("scheduler_job_id") == scheduler["job_id"])


def _recover_ref(agent, ref: dict, runner_pid: int, request_id: str, *, checkpoint=False) -> str:
    scope = _resolve_stores(agent, ref, checkpoint=checkpoint)
    if scope is None:
        return "background_owner_scope_changed"
    home, store = scope
    thread_id, wake_id = ref["thread_id"], ref["pending_wake"]
    if not _matching_pending_wake(store, ref):
        return "background_wake_not_pending"
    try:
        row, load_error = store.claims.load_report(thread_id, claim_scope_id=ref["claim_scope_id"])
    except KeyError:
        return "background_thread_missing"
    if load_error is not None:
        error_type = load_error.get("error_type")
        if error_type in {"DataCorruptionError", "JSONDecodeError", "UnicodeDecodeError"}:
            return "background_claim_corrupt"
        raise OSError(f"原后台领取读取失败（{error_type}）")
    authority = ref.get("runtime_authority")
    if (row.get("schema_version") != "background_run_claim.v1" or row.get("claim_id") != ref["claim_id"]
            or row.get("thread_id") != thread_id or row.get("claim_scope_id") != ref["claim_scope_id"]
            or row.get("task_id") != ref["task_id"] or row.get("owner_process") != ref["claim_owner_process"]
            or row.get("status") not in {"running", "cancelled"} or row.get("cancel_requested")
            or row.get("runtime_authority") != authority):
        return "background_claim_identity_changed"
    scheduler_claim = ref.get("scheduler_claim")
    scheduler = None
    if scheduler_claim is not None:
        scheduler_dir = home.owner_scheduler_dir
        try:
            if scheduler_dir.resolve(strict=True) != scheduler_dir:
                return "background_scheduler_path_changed"
        except FileNotFoundError:
            return "background_scheduler_missing"
        scheduler = _scheduler_repo(agent, home)
        scheduler_args = {
            "thread_id": thread_id, "wake_id": wake_id, "runner_pid": runner_pid,
            "runner_start_time": ref["runner_start_time"], "unstarted_only": authority is None,
        }
        reason = scheduler.recover_background_restart_run(scheduler_claim, **scheduler_args, settle=False)
        if reason:
            return reason
    if authority is not None:
        db_path = runtime_db_path(home.owner_home_dir)
        try:
            if db_path.resolve(strict=True) != db_path:
                return "background_runtime_path_changed"
        except FileNotFoundError:
            return "background_runtime_missing"
        repo = RuntimeRepository(
            db_path, existing_only=True, existing_write_busy_timeout_ms=RUNTIME_WRITE_BUSY_TIMEOUT_MS,
        )
        reason = repo.recover_background_restart_attempt(
            authority, owner_id=home.owner_id, thread_id=thread_id, generation=ref["attempt_generation"], runner_pid=runner_pid,
            runner_start_time=ref["runner_start_time"], request_id=request_id,
        )
        if reason:
            return reason
        if scheduler is not None:
            repo.hand_round_back(authority["run_id"])
    if scheduler is not None:
        if not _matching_pending_wake(store, ref):
            return "background_wake_not_pending"
        reason = scheduler.recover_background_restart_run(scheduler_claim, **scheduler_args, settle=True)
        if reason:
            return reason
    if row["status"] == "running":
        store.claims.finish({"thread_id": thread_id, "claim_scope_id": ref["claim_scope_id"],
                             "claim_id": ref["claim_id"], "expected_task_id": ref["task_id"], "status": "cancelled"})
    return ""
