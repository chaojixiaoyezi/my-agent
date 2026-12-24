# LLM: 闲置维护只复用原摘要/检查点/线程CAS；不占长前台车道，活动变化让位且不计模型失败。
# 模块用途: 核验用户静默、容量、运行资源和活动代后执行一次低优先级闲置压缩。
from __future__ import annotations

import math
import secrets
import stat
import threading
import time
from collections import OrderedDict, deque
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from ..common.cancellation import ToolCancelled
from ..common.json_io import read_json_object_report
from ..conversation.background_process_view import list_background_processes
from ..conversation.claim_activity_projection import claim_activity_state
from ..conversation.compact import (
    ConversationCompactOptions,
    inspect_conversation_context,
    prepare_conversation_context,
)
from ..conversation.compact_guard import CompactSurfaceSupersededError
from ..conversation.compact_threshold_policy import (
    compact_policy_scope,
    resolve_thread_compact_policy,
)
from ..conversation.model_execution_scope import selected_model_scope
from ..conversation.models import THREAD_TASK_LINK_INACTIVE_STATUSES
from ..conversation.run_claim import user_input_turn_on_lane
from ..conversation.store_threads import IdleCompactActivityChanged, ThreadStore
from ..io.bounded_directory import DirectoryCursor
from ..local_storage.owner_read_index import OwnerReadIndex, pending_projection_changes
from ..settings.config_layers import compact_idle_parameters
from ..settings.defaults import default_config_int
from ..user_space.directory_paging import directory_page
from .background_resource_report import session_background_processes


class _IdleApprovalScanPolicy:
    """内部审批目录有界恢复扫描参数（非外部用户配置）。"""

    batch_size: int = 512
    max_cursors: int = 256
    max_tracked_subdirs: int = 4096
    clean_stamp_ttl_seconds: float = 300.0


_IDLE_APPROVAL_SCAN_LOCK = threading.Lock()
_IDLE_APPROVAL_SCAN_CURSORS: OrderedDict[tuple[str, str, str], dict[str, object]] = OrderedDict()


def _root_is_settled_terminal_history(agent, store, root_task_id: str) -> bool:
    """历史根任务已终态落盘且无未决子代理或能力申请时，免于计入活跃目录溢出预算。"""
    tasks_api = getattr(store, "tasks", None)
    load_report = getattr(tasks_api, "load_report", None)
    if not callable(load_report):
        return False
    try:
        link, error = load_report(root_task_id)
    except Exception:
        return False
    if error is not None or link is None:
        return False
    status = str(getattr(getattr(link, "status", None), "value", getattr(link, "status", "")) or "").strip().lower()
    if status not in THREAD_TASK_LINK_INACTIVE_STATUSES:
        return False
    subagents = getattr(agent, "subagents", None)
    list_runs = getattr(subagents, "list_runs_for_root_report", None)
    if not callable(list_runs):
        return True
    try:
        run_report = list_runs(root_task_id)
    except Exception:
        return False
    if getattr(run_report, "load_errors", None):
        return False
    for run in getattr(run_report, "runs", ()) or ():
        run_status = str(getattr(getattr(run, "status", None), "value", getattr(run, "status", "")) or "").strip().upper()
        if run_status not in {"DONE", "FAILED", "CANCELLED"}:
            return False
        for req in getattr(run, "capability_requests", ()) or ():
            req_status = str(
                getattr(getattr(req, "status", None), "value", getattr(req, "status", "OPEN")) or "OPEN"
            ).strip().upper()
            if req_status == "OPEN":
                return False
    return True


def _next_in_progress_approval_candidate(
    owner_keys: frozenset[str], checked_keys: set[tuple[str, str]]
) -> tuple[tuple[str, str, str] | None, dict[str, object] | None, int]:
    """返回活跃 owner 中尚未收口且未命中的审批扫描游标，避免跨 >256 线程或 owner 轮转时被 LRU 提前淘汰。"""
    with _IDLE_APPROVAL_SCAN_LOCK:
        for cursor_key, state in _IDLE_APPROVAL_SCAN_CURSORS.items():
            owner_key, cand_thread_id = cursor_key[1], cursor_key[2]
            if owner_key not in owner_keys or (owner_key, cand_thread_id) in checked_keys:
                continue
            restarts_raw = state.get("restarts", 0)
            restarts = restarts_raw if isinstance(restarts_raw, int) else 0
            if (
                state.get("phase") != "done"
                and state.get("hit_path") is None
                and not state.get("subdir_overflow")
                and restarts <= 2
            ):
                ticks = state.get("ticks", 0)
                return cursor_key, state, ticks if isinstance(ticks, int) else 0
    return None, None, 0


def _drop_in_progress_approval_cursor(cursor_key: tuple[str, str, str]) -> None:
    with _IDLE_APPROVAL_SCAN_LOCK:
        _IDLE_APPROVAL_SCAN_CURSORS.pop(cursor_key, None)


def _retire_stale_approval_cursor(
    cursor_key: tuple[str, str, str],
    *,
    state_before: dict[str, object] | None,
    ticks_before: int,
) -> None:
    """若优先续扫未触发审批游标进入、或连续目录扰动重启超限，则清除该游标以防阻塞其余线程。"""
    with _IDLE_APPROVAL_SCAN_LOCK:
        state = _IDLE_APPROVAL_SCAN_CURSORS.get(cursor_key)
        if state is None:
            return
        ticks_raw = state.get("ticks", 0)
        ticks_after = ticks_raw if isinstance(ticks_raw, int) else 0
        restarts_raw = state.get("restarts", 0)
        restarts = restarts_raw if isinstance(restarts_raw, int) else 0
        if (
            state.get("phase") != "done"
            and state.get("hit_path") is None
            and not state.get("subdir_overflow")
            and ((state is state_before and ticks_after <= ticks_before) or restarts > 2)
        ):
            _IDLE_APPROVAL_SCAN_CURSORS.pop(cursor_key, None)


# LLM: 只读任务/claim/子代理的含错报告及原审批账；任何坏读失败关闭，状态正文不参与裁决。
#   started 表示摘要已经开始：认领目录还没核完不是活动证据，不能因此扔掉已付费的摘要；看到活动或坏记录仍立即让位。
# 函数用途: 按原run属性定位同会话运行/待审批，未知归属保守让位，不续租或清理审批。
def idle_compact_busy_state(agent, store, thread, started=False):
    if user_input_turn_on_lane(store, thread.thread_id) or thread.active_task_ids:
        return "foreground_active"
    claim, error = store.claims.load_report(thread.thread_id)
    if error:
        return "activity_unknown"
    if claim.get("status") in {"running", "claimed"}:
        return "foreground_active"
    claim_state = claim_activity_state(store.storage, thread.thread_id, "" if started else "activity_unknown")
    if claim_state:
        return claim_state
    try:
        _tasks, task_errors = store.tasks.active_report(thread.thread_id)
        report = _idle_subagent_report(agent.subagents, thread)
        if task_errors or report.load_errors:
            return "activity_unknown"
        for run in report.runs:
            status = getattr(run, "status", "")
            status = getattr(status, "value", status)
            attributes = getattr(run, "attributes", {}) or {}
            run_thread = str(getattr(run, "conversation_thread_id", "") or getattr(run, "thread_id", "")
                             or attributes.get("conversation_thread_id", ""))
            if not run_thread or run_thread == thread.thread_id:
                requests = getattr(run, "capability_requests", ()) or ()
                if any(getattr(getattr(r, "status", ""), "value", getattr(r, "status", "")) == "OPEN" for r in requests):
                    return "pending_approval"
                if status == "WAITING_APPROVAL":
                    return "pending_approval"
                if status == "BLOCKED":
                    return "subagent_blocked"
                if status in {"RUNNING", "PENDING", "PLANNING"}:
                    return "subagent_active"
        pending = _idle_pending_approval_state(agent, store, thread)
        if pending:
            return pending
        report = list_background_processes(agent.home_paths.owner_home_dir, thread_id=thread.thread_id, active_only=True)
        if not report["projection_ok"]:
            return "activity_unknown"
        if session_background_processes(report["items"], thread.thread_id):
            return "background_process_active"
    except (AttributeError, OSError, ValueError, TypeError, RuntimeError):
        return "activity_unknown"
    return ""


# LLM: 真实管理器只读运行索引的恢复集合与当前义务，再逐 id 回读 canonical；坏索引/坏行原样进 load_errors。
#   旧适配器（无索引读口）沿原全量报告；状态与审批判据仍由调用方按原规则逐条裁决。
# 函数用途: 为闲置判定取得相关当前子代理，不遍历线程历史任务谱系。
def _idle_subagent_report(manager, thread):
    indexed = getattr(manager, "list_recovery_runs_report", None)
    if not callable(indexed):
        return manager.list_runs_report()
    runs, errors = {}, []
    reports = [indexed()]
    current = getattr(manager, "list_current_runs_report", None)
    if callable(current):
        # 恢复集不含终态待批；无绑定线程的义务仍须让所有会话保守让位。
        reports.append(current(statuses=("BLOCKED", "WAITING_APPROVAL"), thread_id=thread.thread_id,
                               include_unbound_thread=True, include_open_capabilities=True))
    for report in reports:
        errors.extend(report.load_errors)
        runs.update((str(getattr(run, "id", "") or ""), run) for run in report.runs)
    return SimpleNamespace(runs=list(runs.values()), load_errors=errors)


def _idle_approval_scan_batch(agent) -> int:
    configured = getattr(getattr(agent, "config", None), "retention_scan_slice_entries", None)
    if type(configured) is int and configured > 0:
        return configured
    return _IdleApprovalScanPolicy.batch_size


def _approval_dir_stamp(directory):
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise OSError("approval directory is not a regular directory")
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _save_idle_scan_state(key: tuple[str, str, str], state: dict[str, object]) -> None:
    with _IDLE_APPROVAL_SCAN_LOCK:
        _IDLE_APPROVAL_SCAN_CURSORS.pop(key, None)
        while len(_IDLE_APPROVAL_SCAN_CURSORS) >= _IdleApprovalScanPolicy.max_cursors:
            _IDLE_APPROVAL_SCAN_CURSORS.popitem(last=False)
        _IDLE_APPROVAL_SCAN_CURSORS[key] = state
        _IDLE_APPROVAL_SCAN_CURSORS.move_to_end(key)


def _round_stamps_match(state, approvals_dir, confirmations_dir, current_approvals_stamp, current_confirmations_stamp) -> bool:
    if state["approvals_stamp"] != current_approvals_stamp or state["confirmations_stamp"] != current_confirmations_stamp:
        return False
    active_root = state.get("active_root")
    if active_root is not None and _approval_dir_stamp(approvals_dir / active_root) != state["active_root_stamp"]:
        return False
    for subdir, saved_stamp in state["subdir_stamps"].items():
        if _approval_dir_stamp(approvals_dir / subdir) != saved_stamp:
            return False
    return True


def _inspect_approval_record(path, thread_id: str) -> str:
    if path.name.startswith(".") or not path.name.endswith(".json"):
        return ""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise OSError("approval symlink rejected during idle scan")
    if not stat.S_ISREG(info.st_mode):
        return ""
    report = read_json_object_report(path, context="conversation.idle.approvals")
    row = report.payload
    if report.load_error or not isinstance(row, dict) or not row:
        return "activity_unknown"
    if row.get("status") not in {"pending", "active", "waiting_input", "waiting_confirmation"}:
        return ""
    expires = row.get("expires_at")
    if expires is not None:
        if type(expires) not in {int, float} or not math.isfinite(expires):
            return "activity_unknown"
        if expires <= time.time():
            return ""
    scope = row.get("scope", {})
    tid = row.get("thread_id") or (scope.get("thread_id") if isinstance(scope, dict) else None)
    if not tid:
        return "activity_unknown"
    if tid == thread_id:
        return "pending_approval"
    return ""


def _new_idle_scan_state(approvals_stamp, confirmations_stamp, *, restarts: int = 0) -> dict[str, object]:
    return {
        "phase": "approvals",
        "approvals_stamp": approvals_stamp,
        "roots_cursor": {},
        "roots_complete": approvals_stamp is None,
        "pending_roots": deque(),
        "active_root": None,
        "active_root_stamp": None,
        "active_root_cursor": {},
        "active_root_complete": False,
        "pending_files": deque(),
        "subdir_stamps": {},
        "subdir_overflow": False,
        "confirmations_stamp": confirmations_stamp,
        "confirmations_cursor": {},
        "confirmations_complete": confirmations_stamp is None,
        "visited_count": 0,
        "ticks": 0,
        "restarts": restarts,
        "hit_path": None,
        "completed_at": None,
    }


def _consume_pending_approval_files(folder, thread_id: str, state: dict[str, object], remaining: int) -> tuple[str | None, int]:
    pending_files = state["pending_files"]
    while remaining > 0 and pending_files:
        name = pending_files.popleft()
        remaining -= 1
        state["visited_count"] += 1
        if name.startswith(".") or not name.endswith(".json"):
            continue
        candidate = folder / name
        verdict = _inspect_approval_record(candidate, thread_id)
        if verdict == "activity_unknown":
            return "activity_unknown", remaining
        if verdict == "pending_approval":
            state["hit_path"] = candidate
            return "pending_approval", remaining
    return None, remaining


# LLM: 按目录分页与LRU续点有界扫描审批与私卡路径；未扫完绝不判空，目录变动、坏记录或超时失败关闭，零句柄泄漏。
# 函数用途: 保护仍可处理的审批/确认；明确到期只跳过，坏期限/未知归属失败关闭，不消费或清理记录。
def _idle_approval_root(thread):
    roots = set(getattr(thread, "active_task_ids", ())) | set(getattr(thread, "task_ids", ()))
    if len(roots) != 1:
        return None
    root = next(iter(roots))
    return root if root and Path(root).name == root and root not in {".", ".."} else None


def _idle_approval_projection(agent, thread, approvals_dir, confirmations_dir):
    root = _idle_approval_root(thread)
    owner_id = getattr(agent.home_paths, "owner_id", "")
    if root is None or not owner_id:
        return None, None, None, None
    owner_home = agent.home_paths.owner_home_dir
    index = OwnerReadIndex(owner_home, owner_id=owner_id)
    key = "approval_coverage:" + root
    stamps = {
        name: list(stamp) if (stamp := _approval_dir_stamp(directory)) is not None else None
        for name, directory in (("approvals_stamp", approvals_dir), ("confirmations_stamp", confirmations_dir),
                                ("root_stamp", approvals_dir / root))
    }
    receipt, rows = index.pending_approval_page(key, root_id=root)
    dirty = pending_projection_changes(owner_home, "approvals")
    if (receipt and receipt["complete"] and receipt["thread_id"] == thread.thread_id
            and all(receipt[name] == stamp for name, stamp in stamps.items())
            and time.time() - receipt["rebuilt_at"] <= _IdleApprovalScanPolicy.clean_stamp_ttl_seconds
            and "" not in dirty and root not in dirty):
        verdict = "pending_approval" if rows else ""
    else:
        verdict = "partial"
    return (index, key, receipt, stamps), root, verdict, dirty


def _idle_pending_approval_state(agent, store, thread):
    """完整 ORI 只在对应规范目录版本仍相同的情况下缩短空闲核对。"""
    from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS

    approvals_dir = store.storage.root / "subagent_tool_approvals"
    confirmations_dir = agent.home_paths.owner_home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    try:
        projection, root, verdict, dirty = _idle_approval_projection(agent, thread, approvals_dir, confirmations_dir)
        if verdict in ("", "pending_approval"):
            check, _, current_verdict, _ = _idle_approval_projection(agent, thread, approvals_dir, confirmations_dir)
            if check[3] == projection[3] and current_verdict == verdict:
                return verdict
            projection, verdict = check, current_verdict
        scan_state = {}
        result = _scan_idle_pending_approvals(agent, store, thread, completed=scan_state if projection else None)
        if (projection and result == "" and scan_state
                and set(scan_state["subdir_stamps"]).issubset({root}) and not scan_state["subdir_overflow"]):
            index, key, receipt, stamps = projection
            current, _, _, current_dirty = _idle_approval_projection(agent, thread, approvals_dir, confirmations_dir)
            if current is not None and current[3] == stamps and dirty == current_dirty:
                updated = dict(stamps, complete=True, coverage="complete", generation=secrets.token_hex(16),
                               rebuilt_at=time.time(), thread_id=thread.thread_id)
                index.write_pending_approvals(key, receipt, updated)
            # 之前的完整投影已失效，当前拍仍保守阻止压缩。
            if receipt is not None:
                return "activity_unknown"
        return result
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return "activity_unknown"


def _scan_idle_pending_approvals(agent, store, thread, *, completed=None):
    from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS

    storage_root = store.storage.root
    owner_home_dir = agent.home_paths.owner_home_dir
    approvals_dir = storage_root / "subagent_tool_approvals"
    confirmations_dir = owner_home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    key = (str(storage_root), str(owner_home_dir), str(thread.thread_id))
    scan_budget = _idle_approval_scan_batch(agent)

    with _IDLE_APPROVAL_SCAN_LOCK:
        state = _IDLE_APPROVAL_SCAN_CURSORS.pop(key, None)

    def stamps_match() -> bool:
        return _round_stamps_match(
            state, approvals_dir, confirmations_dir,
            _approval_dir_stamp(approvals_dir), _approval_dir_stamp(confirmations_dir),
        )

    def confirm_pending_hit() -> str:
        if not stamps_match():
            return "activity_unknown"
        _save_idle_scan_state(key, state)
        return "pending_approval"

    def load_page(root, parts, cursor_key, complete_key, pending) -> bool:
        names, cursor, complete = directory_page(
            root, parts, state[cursor_key], remaining, require_dir_fd=False,
        )
        state[cursor_key] = cursor
        state[complete_key] = complete
        pending.extend(names)
        if not names and not complete:
            _save_idle_scan_state(key, state)
            return False
        return True

    try:
        approvals_stamp = _approval_dir_stamp(approvals_dir)
        confirmations_stamp = _approval_dir_stamp(confirmations_dir)
        restarts = 0
        if state is not None and not _round_stamps_match(
            state, approvals_dir, confirmations_dir, approvals_stamp, confirmations_stamp
        ):
            restarts = int(state.get("restarts", 0)) + 1
            state = None

        if state is not None and state["phase"] == "done":
            completed_at = state.get("completed_at")
            if (
                not state["subdir_overflow"]
                and completed_at is not None
                and time.monotonic() - completed_at <= _IdleApprovalScanPolicy.clean_stamp_ttl_seconds
            ):
                _save_idle_scan_state(key, state)
                if completed is not None:
                    completed.update(state)
                return ""
            state = None

        if state is None:
            state = _new_idle_scan_state(approvals_stamp, confirmations_stamp, restarts=restarts)

        hit_path = state.get("hit_path")
        if hit_path is not None:
            try:
                recheck = _inspect_approval_record(hit_path, thread.thread_id)
            except FileNotFoundError:
                state = _new_idle_scan_state(
                    approvals_stamp,
                    confirmations_stamp,
                    restarts=int(state.get("restarts", 0)) + 1,
                )
                hit_path = None
            else:
                if recheck == "pending_approval":
                    return confirm_pending_hit()
                if recheck == "activity_unknown":
                    return "activity_unknown"
                state["hit_path"] = None

        state["ticks"] = int(state.get("ticks", 0)) + 1
        remaining = scan_budget
        while remaining > 0:
            if state["phase"] == "approvals":
                active_root = state["active_root"]
                if active_root is not None:
                    active_dir = approvals_dir / active_root
                    verdict, remaining = _consume_pending_approval_files(
                        active_dir, thread.thread_id, state, remaining
                    )
                    if verdict == "activity_unknown":
                        return "activity_unknown"
                    if verdict == "pending_approval":
                        return confirm_pending_hit()
                    if not state["pending_files"] and not state["active_root_complete"]:
                        if remaining <= 0:
                            break
                        if not load_page(
                            storage_root, ("subagent_tool_approvals", active_root),
                            "active_root_cursor", "active_root_complete", state["pending_files"],
                        ):
                            return "activity_unknown"
                        continue
                    if not state["pending_files"] and state["active_root_complete"]:
                        if _approval_dir_stamp(active_dir) != state["active_root_stamp"]:
                            return "activity_unknown"
                        if not _root_is_settled_terminal_history(agent, store, active_root):
                            if len(state["subdir_stamps"]) < _IdleApprovalScanPolicy.max_tracked_subdirs:
                                state["subdir_stamps"][active_root] = state["active_root_stamp"]
                            else:
                                state["subdir_overflow"] = True
                        state["active_root"] = None
                        state["active_root_stamp"] = None
                        state["active_root_cursor"] = {}
                        state["active_root_complete"] = False
                    continue

                pending_roots = state["pending_roots"]
                if not pending_roots and not state["roots_complete"]:
                    if _approval_dir_stamp(approvals_dir) is None:
                        state["roots_complete"] = True
                    else:
                        if not load_page(
                            storage_root, ("subagent_tool_approvals",),
                            "roots_cursor", "roots_complete", pending_roots,
                        ):
                            return "activity_unknown"
                        continue
                if pending_roots:
                    subdir = pending_roots.popleft()
                    remaining -= 1
                    state["visited_count"] += 1
                    if subdir.startswith("."):
                        continue
                    subdir_path = approvals_dir / subdir
                    info = subdir_path.lstat()
                    if stat.S_ISLNK(info.st_mode):
                        return "activity_unknown"
                    if not stat.S_ISDIR(info.st_mode):
                        continue
                    state["active_root"] = subdir
                    state["active_root_stamp"] = _approval_dir_stamp(subdir_path)
                    state["active_root_cursor"] = {}
                    state["active_root_complete"] = False
                    state["pending_files"].clear()
                    continue
                state["phase"] = "confirmations"
                continue

            if state["phase"] == "confirmations":
                verdict, remaining = _consume_pending_approval_files(
                    confirmations_dir, thread.thread_id, state, remaining
                )
                if verdict == "activity_unknown":
                    return "activity_unknown"
                if verdict == "pending_approval":
                    return confirm_pending_hit()
                if not state["pending_files"] and not state["confirmations_complete"]:
                    if remaining <= 0:
                        break
                    if _approval_dir_stamp(confirmations_dir) is None:
                        state["confirmations_complete"] = True
                    else:
                        if not load_page(
                            owner_home_dir, PRIVATE_INTERACTIONS_OWNER_PARTS,
                            "confirmations_cursor", "confirmations_complete", state["pending_files"],
                        ):
                            return "activity_unknown"
                        continue
                if not state["pending_files"] and state["confirmations_complete"]:
                    break

        if not stamps_match():
            return "activity_unknown"

        if (
            state["phase"] == "confirmations"
            and state["confirmations_complete"]
            and not state["pending_files"]
        ):
            if state["subdir_overflow"] and int(state.get("ticks", 0)) > 1:
                return "activity_unknown"
            if state["visited_count"] > scan_budget and not state["subdir_overflow"]:
                state["phase"] = "done"
                state["completed_at"] = time.monotonic()
                _save_idle_scan_state(key, state)
            if completed is not None:
                completed.update(state)
            return ""

        _save_idle_scan_state(key, state)
        return "activity_unknown"
    except (OSError, ValueError, TypeError, RuntimeError):
        return "activity_unknown"


# LLM: 禁用先返回；模型scope显式禁止旧线程模型迁移，容量及其它只读资格不写线程；政策沿同次scope冻结。
# 函数用途: 为一次空闲压缩建立只读基线，只有真正提交摘要才更新线程。
def maybe_auto_compact_idle_session(agent, store, thread, *, now=None):
    if not all(compact_idle_parameters(getattr(agent, "config", None))):
        return {"thread_id": thread.thread_id, "compacted": False, "reason": "disabled"}
    latest = store.threads.require(thread.thread_id)
    with selected_model_scope(agent, thread_id=latest.thread_id, active=False, initialize_thread=False), compact_policy_scope(agent, latest):
        return _compact_idle_candidate(agent, store, latest, now=now)


# LLM: 用户代与规范消息指纹联合幂等；摘要/计量/成功及失败写口均重核，存储CAS拒绝统一转干净让位，不清零旧失败。
# 函数用途: 确认只读安全门后沿原摘要链压缩；直接追加或同长改写也会废弃旧候选。
def _compact_idle_candidate(agent, store, thread, *, now=None):
    policy = resolve_thread_compact_policy(agent, thread)
    idle_threshold, idle_seconds = compact_idle_parameters(getattr(agent, "config", None))
    result = {"thread_id": thread.thread_id, "compacted": False}
    if not idle_threshold or not idle_seconds:
        return {**result, "reason": "disabled"}
    latest = store.threads.require(thread.thread_id)
    metadata = latest.metadata or {}
    generation = metadata.get("user_activity_generation", 0)
    timestamp = metadata.get("last_user_activity_at", latest.updated_at)
    if (type(generation) is not int or generation < 0 or type(timestamp) not in {int, float}
            or not math.isfinite(timestamp)):
        return {**result, "reason": "activity_unknown"}
    current = float(time.time() if now is None else now)
    if not math.isfinite(current):
        return {**result, "reason": "activity_unknown"}
    if current - timestamp < idle_seconds:
        return {**result, "reason": "not_idle"}
    busy = idle_compact_busy_state(agent, store, latest)
    if busy:
        return {**result, "reason": busy}
    marker, errors = store.messages.tail_marker_report(latest.thread_id)
    if errors:
        return {**result, "reason": "activity_unknown"}
    previous = metadata.get("idle_auto_compact", {})
    if (previous.get("last_idle_compacted_activity_gen") == generation and previous.get("message_tail") == marker):
        return {**result, "reason": "already_compacted"}
    from ..conversation.background_supply_backoff import idle_compact_supply

    with idle_compact_supply(agent, latest.thread_id, current) as ready:
        if not ready:
            return {**result, "reason": "provider_backoff"}
        return _compact_available_idle_session(agent, store, latest, generation, marker, idle_threshold, policy)


def _compact_available_idle_session(agent, store, latest, generation, marker, idle_threshold, policy):
    metadata = latest.metadata or {}
    result = {"thread_id": latest.thread_id, "compacted": False}
    usage = inspect_conversation_context(agent, store, latest)
    used, window = usage.projected_tokens, usage.context_window_tokens
    # 闲置水位相对于同次普通压缩的真实触发线（已含 memory_compact_auto_trigger_max_tokens 与容量封顶），
    # 整数比较保留精确边界；不带触发线的用量对象沿用窗口×生效百分比。
    trigger = getattr(usage, "trigger_tokens", None)
    trigger = int(window * policy["effective_trigger_percent"] // 100 if trigger is None else trigger or 0)
    if window <= 0 or trigger <= 0 or used * 100 < trigger * idle_threshold:
        return {**result, "reason": "below_threshold"}
    if (used >= trigger
            and metadata.get("last_compacted_user_activity_gen") == generation
            and metadata.get("last_compacted_message_tail") == marker):
        return {**result, "reason": "regular_compacted"}

    # LLM: 摘要前后及最终提交共用活动代与完整消息指纹；坏读或变更立即让位，不占长执行车道。
    # 函数用途: 为原压缩链提供可取消检查和最终短提交检查。
    def interrupted():
        row = store.threads.require(latest.thread_id)
        current_tail, errors = store.messages.tail_marker_report(latest.thread_id)
        return (row.metadata.get("user_activity_generation", 0) != generation
                or bool(errors) or current_tail != marker
                or bool(idle_compact_busy_state(agent, store, row, True)))

    # 闲置压缩与普通阈值压缩同一保留近期完整回合的分区策略（#208 决策 2）：不传 force，idle_compact 本身准许低于
    #   输入上限时压缩；活动代、消息指纹与短提交门照旧。
    try:
        compacted = prepare_conversation_context(agent, store, latest, options=ConversationCompactOptions(
            idle_compact=True, expected_user_activity_generation=generation, expected_message_tail=marker,
            interrupt_check=interrupted, commit_guard=interrupted, trigger_source="idle"))
    except (IdleCompactActivityChanged, InterruptedError, ToolCancelled, CompactSurfaceSupersededError):
        return {**result, "reason": "activity_changed", "cas_aborted": True, "aborted_by_concurrent_activity": True}
    return {**result, "compacted": bool(compacted.compacted), "reason": "compacted" if compacted.compacted else "no_source"}


# LLM: 易失目录流只选规范线程，实际条目读取与业务检查各守配置预算；不迁移模型，不新建冷Agent。
# 函数用途: 有界维护基础及已加载owner的空闲会话，坏记录只计失败，不阻挡后续线程。
def idle_compact_maintenance_tick(base_agent, *, cursor, now=None):
    from ..owner_scoped_pool import OwnerScopedAgentPool

    pool = getattr(base_agent, "_owner_pool", None)
    if type(pool) is OwnerScopedAgentPool:
        with pool.maintenance_agents() as agents:
            return _compact_snapshot(base_agent, pool, agents, cursor, now, scoped=True)
    return _compact_snapshot(base_agent, pool, pool.active_agents() if pool is not None else [], cursor, now)


def _compact_snapshot(base_agent, pool, snapshot, cursor, now, *, scoped=False):
    candidates = [
        item
        for item in [base_agent, *snapshot]
        if getattr(getattr(item, "home_paths", None), "owner_home_dir", None) is not None
    ]
    scans = cursor.setdefault("directories", {})
    kept_positions = cursor.setdefault("kept_directories", {})
    owner_keys = frozenset(str(item.home_paths.owner_home_dir) for item in candidates)
    for key in scans.keys() - owner_keys:
        scans.pop(key).close()
    for key in kept_positions.keys() - owner_keys:
        del kept_positions[key]
    if not candidates:
        return {"checked": 0, "compacted": 0, "failed": 0}
    agents_by_key = {str(item.home_paths.owner_home_dir): item for item in candidates}
    agents = list(agents_by_key.values())
    positions = cursor.setdefault('repair_threads', {})
    for key in positions.keys() - owner_keys:
        positions.pop(key)
    position = int(cursor.get("owner", 0))
    config = getattr(base_agent, "config", None)
    remaining = getattr(config, "retention_scan_slice_entries", default_config_int("retention_scan_slice_entries"))
    remaining_bytes = getattr(config, 'retention_scan_slice_bytes', default_config_int('retention_scan_slice_bytes'))
    deadline = time.monotonic() + getattr(config, "retention_scan_slice_ms", default_config_int("retention_scan_slice_ms")) / 1000
    report = {"checked": 0, "compacted": 0, "failed": 0}
    maximum = getattr(getattr(base_agent, "config", None), "memory_compact_idle_max_per_tick", 2)
    maximum = max(0, maximum) if type(maximum) is int else 2
    checked_keys: set[tuple[str, str]] = set()
    for _ in range(maximum):
        cand_key, state_before, ticks_before = _next_in_progress_approval_candidate(
            owner_keys, checked_keys
        )
        is_continuation = cand_key is not None
        if is_continuation:
            key = cand_key[1]
            thread_id = cand_key[2]
            agent = agents_by_key[key]
            store = getattr(agent, "conversation_store", None)
            storage_root = getattr(getattr(store, "storage", None), "root", None)
            if store is None or storage_root is None or str(storage_root) != cand_key[0]:
                _drop_in_progress_approval_cursor(cand_key)
                continue
            if remaining <= 0 or time.monotonic() >= deadline:
                break
            remaining -= 1
        else:
            agent = agents[position % len(agents)]
            position += 1
            store = getattr(agent, "conversation_store", None)
            if store is None:
                continue
            key = str(agent.home_paths.owner_home_dir)
            # 每个 owner 一片迁移，再按索引轮转线程；忙线程也推进游标。
            from . import request_history
            from .history_ledger import GatewayHistoryLedger
            ledger = GatewayHistoryLedger(store)
            repair_thread = None
            has_ledger_work = ledger.has_any_repairs() if ledger.uses_runtime_db else ledger.path.exists()
            if has_ledger_work or (Path(store.storage.root) / 'message_repairs').exists():
                pin = pool.pin(agent, touch=False) if pool is not None and agent is not base_agent else nullcontext()
                with pin:
                    migration = {}
                    request_history.repair_gateway_conversation_messages(
                        store, '', [], limit=min(remaining, 1000), deadline=deadline, max_bytes=remaining_bytes, migrate_only=True, progress=migration)
                    remaining -= migration.get('visited_entries', 0)
                    remaining_bytes -= migration.get('visited_bytes', 0)
                    with ledger.connection() as conn:
                        found = conn.execute('SELECT thread FROM repairs WHERE thread > ? ORDER BY thread LIMIT 1',
                                             (positions.get(key, ''),)).fetchone()
                    if found:
                        repair_thread = found[0]
                        positions[key] = repair_thread
                    else:
                        positions[key] = ''
            if repair_thread is not None:
                remaining -= 1
                thread_id = repair_thread
                loader = (
                    store.threads.load_report_uncached
                    if isinstance(store.threads, ThreadStore)
                    else store.threads.load_report
                )
                row, error = loader(thread_id)
                report['checked'] += 1
                if error or row is None:
                    report['failed'] += 1
                    continue
                if not idle_compact_busy_state(agent, store, row):
                    pin = pool.pin(agent, touch=False) if pool is not None and agent is not base_agent else nullcontext()
                    with pin:
                        errors = []
                        repair_progress = {}
                        request_history.repair_gateway_conversation_messages(store, thread_id, errors, limit=max(0, remaining),
                            deadline=deadline, max_bytes=max(0, remaining_bytes), progress=repair_progress)
                        remaining -= repair_progress.get('visited_entries', 0)
                        remaining_bytes -= repair_progress.get('visited_bytes', 0)
                    report['failed'] += bool(errors)
                continue
            from ..user_space import kept_files

            if kept_files.active_dir(store.storage.threads_dir) is not None:
                if remaining <= 0 or time.monotonic() >= deadline:
                    break
                if key in scans:
                    scans.pop(key).close()
                names, _, _ = kept_files.listing_page(
                    store.storage.threads_dir, "thread-*.json", after=kept_positions.get(key, ""), limit=1,
                )
                if not names:
                    kept_positions.pop(key, None)
                    continue
                remaining -= 1
                kept_positions[key] = names[0]
                thread_id = Path(names[0]).stem
            else:
                kept_positions.pop(key, None)
                scan = scans.get(key)
                if scan is None:
                    scan = scans[key] = DirectoryCursor()
                while remaining > 0 and time.monotonic() < deadline:
                    remaining -= 1
                    entry = scan.next_entry(store.storage.threads_dir)
                    if entry is None or entry.name.startswith("thread-") and entry.name.endswith(".json"):
                        break
                else:
                    break
                if entry is None:
                    continue
                thread_id = (store.storage.threads_dir / entry.name).stem
        checked_keys.add((key, thread_id))
        loader = (
            store.threads.load_report_uncached
            if isinstance(store.threads, ThreadStore)
            else store.threads.load_report
        )
        row, error = loader(thread_id)
        report["checked"] += 1
        if error or row is None or row.owner_home and row.owner_home != key:
            if is_continuation:
                _drop_in_progress_approval_cursor(cand_key)
            report["failed"] += 1
            continue
        try:
            # 仅精确池的维护快照：资格检查全程仍 pin，禁用、未到期或低水位不算把实例交给外部。
            # 真压缩、失败、其它不明结果和上面的修复写入仍永久放弃本代的私有释放资格。
            check_only = scoped and agent is not base_agent
            options = {"planner": True} if check_only else {}
            pin = pool.pin(agent, touch=False, **options) if pool is not None and agent is not base_agent else nullcontext()
            with pin:
                outcome = None
                try:
                    outcome = maybe_auto_compact_idle_session(agent, store, row, now=now)
                finally:
                    if check_only and (not isinstance(outcome, dict) or outcome.get("compacted") or outcome.get("reason") not in {
                        "disabled", "not_idle", "below_threshold", "already_compacted", "regular_compacted",
                    }):
                        pool.note_maintenance_use(agent)
            report["compacted"] += bool(outcome["compacted"])
            if is_continuation and not outcome.get("cas_aborted"):
                _retire_stale_approval_cursor(
                    cand_key, state_before=state_before, ticks_before=ticks_before
                )
        except Exception:
            if is_continuation:
                _drop_in_progress_approval_cursor(cand_key)
            report["failed"] += 1
    cursor["owner"] = position % len(agents)
    return report
