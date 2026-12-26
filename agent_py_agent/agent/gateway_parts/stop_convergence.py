"""S1-4：停止操作的冻结目标、退出证明与后台收敛。

首次受理时（回执写入 executing 之前）只读冻结候选目标：本会话处理中与排队的请求、冻结线程上的活动根任务、仍由
线程认领持有的后台回合，以及受管后台进程。同一 operation 之后的每一次执行——首次执行、同 ID 重试、后台车道的
重跑——都只能停止候选目标；首次受理之后才出现的任务一律不纳入。执行中实际停止的目标记为 acted，退出证明只针对
acted，分四项给出：取消已送达、进程已物理退出、终态已提交、容量已释放。四项全部成立、且清单完整时回执才是
completed；期限内没收敛的回执是 stop_convergence_pending，由后台车道继续推进；首次受理 120 s 后仍不能全部
证明，或清单本身不完整（读错、超上限）时，如实收为 physical_exit_unconfirmed。停止义务登记在 stop_obligations/
下，只是车道的提示，权威始终是控制回执本身。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from ..common import nofollow_fs
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.json_io import (
    check_io_deadline,
    write_private_json_file_atomic_unlocked,
)
from ..common.strict_json import load_strict_json
from ..common.subprocess_admission import (
    occupied_runner_attempt_run_ids,
    occupied_runner_attempts_for_run,
    runner_attempt_occupies_slot,
)
from ..concurrency.interrupt import (
    is_interruptible_registered,
    registered_runner_attempt_run_ids,
    registered_runner_attempts_for_run,
)
from ..contracts.protocol_status import SUBAGENT_ENDED_STATUSES
from ..io.sqlite_connection import sqlite_error_details
from ..io.sqlite_pool import nonblocking_sqlite_checkout
from ..observability import health_metrics
from ..runtime_errors import DataCorruptionError, RecoverableRuntimeError
from . import _due_waker_index as due_index
from ._due_waker_index import root_key as _root_key
from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES

logger = logging.getLogger(__name__)

STOP_MANIFEST_SCHEMA = "gateway_stop_manifest.v1"
_OBLIGATION_SCHEMA = "gateway_stop_obligation.v1"
_OBLIGATION_DIRECTORY = "stop_obligations"
_QUIET_CALENDAR = ("projection_state", "stop_obligation_calendar.log")
STOP_TARGET_KINDS = ("requests", "roots", "turns", "processes")
STOP_PROOF_NAMES = ("cancel_delivered", "physical_exit", "terminal_committed", "capacity_released")
# 停止结果详情里的结构化标记：未确认只因子代理可重试的准备步骤留给锁外清理重做（没有永久失败），值是该次清理的登记键；
#   回执收敛为 completed 且本进程确认该次清理全部完成时据此改报成功。
STOP_REDO_PENDING_DETAIL = "children_redo_pending"
# 冻结清单每类候选目标的上限（条）；超出的部分属于未知，回执最终如实报 physical_exit_unconfirmed。
_STOP_MANIFEST_TARGET_LIMIT_RECORDS = 512
# 首次受理后这么久仍不能证明全部退出时，回执收为 physical_exit_unconfirmed（秒）。
STOP_CONVERGENCE_DEADLINE_SECONDS = 120.0
# 停止的子代理准备遇到可重试准入拒绝时，锁外清理线程重做原冻结步骤的时间窗（秒）；比 120 s 收敛期限短 30 s，让最后一次清理赶在期限前结束。
STOP_CHILD_REDO_WINDOW_SECONDS = 90.0
# 首次 POST 在 HTTP 期限内等待收敛的上限（秒）；到点或本 HTTP 车道有其它请求排队时仍未收敛，就返回 stop_convergence_pending 交后台车道继续。
STOP_FIRST_CONVERGENCE_WAIT_SECONDS = 2.0
# 首次 POST 等待收敛期间两次复查之间的间隔（秒）。
STOP_CONVERGENCE_POLL_SECONDS = 0.1
# 后台车道复查同一停止义务的首个间隔（秒），按连续未收敛次数翻倍。
_STOP_CHECK_BASE_SECONDS = 0.25
# 后台车道复查间隔的封顶（秒）。
_STOP_CHECK_MAX_SECONDS = 2.0
# 只等证明的义务复查后回执未变时，复查间隔继续翻倍到的兜底上限（秒）；新登记、终态写入、清理结果与期限到点仍提前复查。
_STOP_QUIET_MAX_SECONDS = 30.0
# 后台车道每一步最多推进的停止义务条数。
_STOP_OBLIGATION_PAGE_RECORDS = 16
# 同时登记的停止义务上限（条）；达到上限时新义务暂不登记，回执仍进行中时由 GET 与回执保留扫描补登记。
_STOP_OBLIGATION_LIMIT_RECORDS = 4096
# 收敛期限过后，推进同一条停止义务连续失败到这么多次就放弃该义务；回执仍是权威，GET 按期限投影它的结论。
_STOP_OBLIGATION_FAILURE_LIMIT_COUNT = 6
# 回执详情里最多列出的未证明目标条数。
_STOP_PENDING_DETAIL_RECORDS = 16
# 进程内保留的任务资源清理结果条数上限。
_STOP_CLEANUP_OUTCOME_LIMIT_RECORDS = 1024

_LOCK = threading.Lock()
_WAKERS: dict[str, set[Callable[[], object]]] = {}
_INDEXES: dict[str, _ObligationIndex] = {}
# None 在途，True 全部确认，False 未确认；定时轮次另保留（进程确认，全部确认）供归档重试领取。
_CLEANUPS: OrderedDict[str, bool | tuple[bool, bool] | None] = OrderedDict()
_NO_CLEANUP = object()


# 类用途: 一次停止执行期间的候选目标过滤器与实际停止目标的收集器（只在本线程本次执行里有效）；partial 表示有选中的
#   目标没能计入 acted。
class _StopTargets:
    __slots__ = (
        "candidates",
        "acted",
        "partial",
        "turn_claims",
        "claim_roots",
        "request_generations",
        "first_claim_resources",
        "root_attempts",
        "stop_attempts",
        "pending_input_cleanup",
        "pending_authority_close",
        "checkpoint_close",
        "stop_id",
    )

    def __init__(
        self,
        candidates,
        turn_claims,
        request_generations,
        root_attempts,
        stop_attempts=(),
        stop_id: str = "",
        first_claim_resources=None,
    ) -> None:
        self.candidates = candidates
        self.acted: dict[str, set[str]] = {kind: set() for kind in STOP_TARGET_KINDS}
        self.partial = False
        self.turn_claims = turn_claims
        self.request_generations = request_generations
        self.first_claim_resources = first_claim_resources or {}
        self.root_attempts = root_attempts
        self.claim_roots = frozenset(ref[1] for ref in turn_claims.values())
        self.stop_attempts = frozenset(
            (str(row[1]), str(row[2]))
            for row in stop_attempts
            if isinstance(row, (list, tuple)) and len(row) == 3 and row[1] and row[2]
        )
        self.pending_input_cleanup: set[tuple[str, str, str]] = set()
        self.pending_authority_close: dict[str, dict] = {}
        self.checkpoint_close = None
        self.stop_id = str(stop_id or "")


_ACTIVE_TARGETS: ContextVar[_StopTargets | None] = ContextVar("gateway_stop_targets", default=None)


# LLM: 冻结清单是停止目标的唯一来源；上下文之外（其他命令、测试直调停止函数）不做任何限制。
# 函数用途: 在一次停止执行期间安装冻结候选目标的过滤器，并收集实际停止的目标。
@contextmanager
def stop_targets_scope(manifest: dict, *, stop_id: str = "", checkpoint_close=None) -> Iterator[_StopTargets]:
    candidates = manifest["candidates"]
    targets = _StopTargets(
        {
            "requests": frozenset(candidates["requests"]),
            "roots": frozenset(candidates["roots"]),
            "turns": frozenset(turn for _thread_id, turn in candidates["turns"]),
            "processes": frozenset(candidates["processes"]),
        },
        manifest.get("turn_claims") or {},
        _manifest_request_generations(manifest),
        manifest.get("_delivery_root_attempts"),
        manifest.get("stop_attempts") or (),
        stop_id,
        {key: frozenset(ref[6]["processes"]) for key, ref in manifest.get("activated_first_claims", {}).items()},
    )
    targets.checkpoint_close = checkpoint_close
    token = _ACTIVE_TARGETS.set(targets)
    try:
        yield targets
    finally:
        _ACTIVE_TARGETS.reset(token)


def stop_attempt_in_frozen_scope(agent_run_id: str, attempt_id: str) -> bool | None:
    """在冻结停止作用域内检查指定运行代次是否已写入 stop_attempts；作用域外返回 None。"""
    active = _ACTIVE_TARGETS.get()
    if active is None:
        return None
    return (str(agent_run_id or ""), str(attempt_id or "")) in active.stop_attempts


def active_stop_operation_id() -> str:
    """返回当前停止执行作用域绑定的原 stop_id（没有作用域或未传则返回空串）。"""
    active = _ACTIVE_TARGETS.get()
    return active.stop_id if active is not None else ""


class StopRequestLockBusy(BlockingIOError):
    """原代已冻结，尚未获准在请求锁内提交；由原操作在期限内重验。"""


def allowed_stop_request_ids() -> frozenset[str] | None:
    """冻结期间只点读候选；空集与未进入停止作用域分别处理。"""
    active = _ACTIVE_TARGETS.get()
    return None if active is None else active.candidates["requests"]


def frozen_stop_request_delivery() -> bool:
    active = _ACTIVE_TARGETS.get()
    return active is not None and active.request_generations is not None


@contextmanager
def try_frozen_stop_request(paths, request_id):
    from .io import try_gateway_turn_transition

    with try_gateway_turn_transition(paths, request_id) as acquired:
        if not acquired:
            raise StopRequestLockBusy(request_id)
        yield


# 函数用途: 判断一个停止目标是否在本次停止的冻结候选里；没有冻结清单时一律放行。
def stop_target_allowed(kind: str, target_id: object) -> bool:
    targets = _ACTIVE_TARGETS.get()
    return targets is None or str(target_id or "") in targets.candidates[kind]


# 函数用途: 根任务也可以由冻结候选请求晋升而来（同一身份），两者任一命中即放行。
def stop_root_allowed(task_id: object) -> bool:
    return stop_target_allowed("roots", task_id) or stop_target_allowed("requests", task_id)


# 首次受理只冻结原 claim 及其 RuntimeDB 执行轮。
def stop_claim_allowed(task_id: str, target) -> bool:
    active = _ACTIVE_TARGETS.get()
    if active is None:
        return True
    if target is not None and target.kind == "task" and target.runtime_authority:
        return active.turn_claims.get(target.turn_id) == _stop_claim_reference(target, task_id)
    return task_id not in active.claim_roots


def _stop_claim_reference(target, task_id: str) -> list[str]:
    return [target.claim_id, task_id, target.runtime_authority.get("agent_run_id", ""), target.execution_attempt_id]


def stop_turn_has_frozen_claim(turn_id: str) -> bool:
    active = _ACTIVE_TARGETS.get()
    return active is not None and turn_id in active.turn_claims


# 函数用途: 返回冻结停止作用域里原请求首次受理时的代次 [运输代次, 租约, 主运行, 执行轮]；作用域外或未冻结返回空。
def frozen_stop_request_generation(request_id: str) -> list | None:
    active = _ACTIVE_TARGETS.get()
    return (active.request_generations or {}).get(request_id) if active is not None else None


# 函数用途: 返回本次停止允许触碰的受管后台进程会话；没有冻结清单时返回 None（不限制）。
def allowed_stop_process_ids() -> frozenset[str] | None:
    targets = _ACTIVE_TARGETS.get()
    return None if targets is None else targets.candidates["processes"]


def first_claim_stop_process_ids(request_id: str) -> frozenset[str] | None:
    targets = _ACTIVE_TARGETS.get()
    return None if targets is None else targets.first_claim_resources.get(request_id)


# 函数用途: 记下本次停止实际停止（已送达取消）的一个目标，供退出证明使用。
def note_stop_target(kind: str, target_id: object) -> None:
    targets = _ACTIVE_TARGETS.get()
    if targets is not None and target_id:
        targets.acted[kind].add(str(target_id))


# LLM: 停止入口选中了却没能计入 acted 的目标（如缺 run 归属或冻结报错的会话遗留资源）退出证明覆盖不到；调用方据此在
#   冻结清单里记 acted_partial，回执收敛时只能如实收为 physical_exit_unconfirmed，不能声称 completed。
# 函数用途: 记下本次停止有选中的目标没能计入 acted。
def note_stop_acted_partial() -> None:
    targets = _ACTIVE_TARGETS.get()
    if targets is not None:
        targets.partial = True


def defer_stop_empty_task_input_cleanup(task_id, thread_id, run_id) -> bool:
    targets = _ACTIVE_TARGETS.get()
    if (targets is None or not targets.stop_attempts or task_id not in targets.candidates["roots"]
            or not thread_id or not run_id):
        return False
    targets.pending_input_cleanup.add((task_id, thread_id, run_id))
    return True


# LLM: 明确标有执行结果的准入拒绝仍只认可重试且未开始；原生 BUSY 与锁预算耗尽可按原代 CAS 重核。
#   执行权冲突、结构性库错误与须离线恢复的库都不在此列。
# 函数用途: 判断一次原执行权关闭失败是否可登记为停止车道的待重做义务。
def deferrable_authority_close_error(exc: BaseException) -> bool:
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    if isinstance(exc, RuntimeDatabaseDeferred):
        return exc.retryable is True and exc.effect_outcome == "not_started" and retryable_stop_busy(exc)
    return retryable_stop_busy(exc)


# LLM: 显式标为不可重试的暂缓（如原控制者才能恢复、物理关闭未确认）虽带 SQLITE_BUSY 也不能续等，须如实失败。
# 函数用途: 判断一次库或锁错误是否只是可重试的暂忙。
def retryable_stop_busy(exc: BaseException) -> bool:
    return isinstance(exc, BlockingIOError) or (
        sqlite_error_details(exc).get("category") == "busy" and getattr(exc, "retryable", True) is not False)


# LLM: 重做的主资源清理与首次的子代清理分开登记（同一目标的两次清理不能互相覆盖确认结果）：派生键是原 ID 加固定后缀
#   "/authority_close"；请求 ID 是请求文件名，不含 "/"。
# 函数用途: 返回延后的执行权关闭所起清理在本进程清理登记表里的键。
def stop_authority_close_key(target_id: str) -> str:
    return f"{target_id}/authority_close"


@dataclass(frozen=True, slots=True, kw_only=True)
class StopAuthorityClose:
    """一次关权的原目标。检查点与暂忙重做共用，不从当前任务重新选择。"""
    target_id: str
    mode: Literal["promoted", "unpromoted"]
    thread_id: str
    task_id: str
    binding: dict[str, object] | None
    link_status: str = ""
    process_session_ids: frozenset[str] | None = None


# LLM: 只在本次停止的冻结作用域内登记：原目标须是首次受理的候选，已知的精确代次须在冻结的 stop_attempts 里（已晋升根
#   无热请求绑定时代次留空，重做时按冻结的 stop_attempts 核对）。登记成功表示关闭原执行权与冻结主资源改由停止车道在原
#   代次上重做，不因补证到期撤销，调用方不再记 acted_partial；任何前提不满足都返回 False，调用方保持原来的未确认处理。
# 函数用途: 把一次可重试的原执行权关闭拒绝登记为本次停止的待重做义务。
def _register_stop_authority_close(original: StopAuthorityClose) -> bool:
    target_id, mode, thread_id, task_id = original.target_id, original.mode, original.thread_id, original.task_id
    binding, link_status, process_session_ids = original.binding, original.link_status, original.process_session_ids
    targets = _ACTIVE_TARGETS.get()
    if (targets is None or not targets.stop_attempts
            or not target_id or not thread_id or not task_id or target_id in targets.pending_authority_close):
        return False
    run_id = attempt_id = ""
    if binding is not None:
        run_id, attempt_id = str(binding.get("agent_run_id") or ""), str(binding.get("attempt_id") or "")
        if not run_id or not attempt_id or (run_id, attempt_id) not in targets.stop_attempts:
            return False
    if mode == "promoted":
        # 冻结时还只是请求候选、随后被原 worker 以同一 ID 晋升的根，只在带有冻结的精确代次时登记。
        if (task_id != target_id or link_status not in {"interrupted", "cancelled"} or process_session_ids is not None
                or target_id not in targets.candidates["roots"]
                and not (run_id and target_id in targets.candidates["requests"])):
            return False
    elif mode != "unpromoted" or not run_id or target_id not in targets.candidates["requests"]:
        return False
    targets.pending_authority_close[target_id] = {
        "target": target_id, "mode": mode, "thread_id": thread_id, "task_id": task_id,
        "agent_run_id": run_id, "attempt_id": attempt_id, "link_status": link_status if mode == "promoted" else "",
        "input_cleanup": False,
        "process_session_ids": None if process_session_ids is None else sorted(set(process_session_ids)),
    }
    return True


def checkpoint_stop_authority_close(original: StopAuthorityClose) -> None:
    """在原身份和任务锁下先写关权意图。登记失败不得越过这一写入继续修改链接。

    仅磁盘检查点预留本项。正常收敛覆盖它；只有真正暂忙才留在本轮待办中。
    若两次写入之间中断，重做仍须核原执行轮和实际落盘的链接状态。
    """
    targets = _ACTIVE_TARGETS.get()
    if targets is None or targets.checkpoint_close is None:
        return
    if _register_stop_authority_close(original):
        try:
            targets.checkpoint_close(targets)
        finally:
            del targets.pending_authority_close[original.target_id]


def defer_stop_authority_close(exc: BaseException, original: StopAuthorityClose) -> bool:
    return deferrable_authority_close_error(exc) and _register_stop_authority_close(original)


# LLM: 执行权关闭已登记延后时，原任务还欠的空输入期限清理随关闭一起重做（关闭前不知道原 run，不能另记输入清理）。
# 函数用途: 给已登记的已晋升根执行权关闭重做附上空输入期限清理。
def defer_stop_authority_close_inputs(task_id) -> bool:
    targets = _ACTIVE_TARGETS.get()
    entry = None if targets is None else targets.pending_authority_close.get(task_id)
    if entry is None or entry["mode"] != "promoted":
        return False
    entry["input_cleanup"] = True
    return True


_AUTHORITY_CLOSE_ENTRY_KEYS = frozenset({
    "target", "mode", "thread_id", "task_id", "agent_run_id", "attempt_id", "link_status", "input_cleanup",
    "process_session_ids",
})


# LLM: 合并登记与读盘校验共用：原目标须是首次受理的候选，精确代次须在冻结的 stop_attempts 或原首领激活见证里；
#   只有已晋升根可留空代次（由重做时按本线程冻结的 stop_attempts 核对）。首领进程选择是落盘的有序 ID，不读本次调用上下文。
# 函数用途: 判断一条待重做的执行权关闭登记是否仍落在原冻结范围内。
def _valid_authority_close_entry(manifest, entry) -> bool:
    if type(entry) is not dict or set(entry) != _AUTHORITY_CLOSE_ENTRY_KEYS:
        return False
    target, thread_id, task_id = entry["target"], entry["thread_id"], entry["task_id"]
    run_id, attempt_id, ids = entry["agent_run_id"], entry["attempt_id"], entry["process_session_ids"]
    if (not _string_list([target, thread_id, task_id]) or type(run_id) is not str or type(attempt_id) is not str
            or bool(run_id) != bool(attempt_id) or type(entry["input_cleanup"]) is not bool
            or type(entry["link_status"]) is not str
            or ids is not None and (not _string_list(ids) or ids != sorted(set(ids))
                                    or len(ids) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS)):
        return False
    attempts = {tuple(row) for row in manifest.get("stop_attempts", ())}
    if entry["mode"] == "promoted":
        if not (target == task_id and ids is None and thread_id in manifest["thread_ids"]
                and entry["link_status"] in {"interrupted", "cancelled"}):
            return False
        if target in manifest["candidates"]["roots"]:
            return ((thread_id, run_id, attempt_id) in attempts if run_id
                    else any(row[0] == thread_id for row in attempts))
        # 冻结时的请求候选在冻结后以同一 ID 晋升：只认冻结 stop_attempts 里的精确代次，不接受留空代次。
        return bool(run_id) and target in manifest["candidates"]["requests"] and (thread_id, run_id, attempt_id) in attempts
    claim = manifest.get("activated_first_claims", {}).get(target)
    return (entry["mode"] == "unpromoted" and bool(run_id) and target in manifest["candidates"]["requests"]
            and entry["link_status"] == "" and not entry["input_cleanup"]
            and ((thread_id, run_id, attempt_id) in attempts if thread_id in manifest["thread_ids"]
                 else claim is not None and (claim[0], claim[3], claim[4]) == (thread_id, run_id, attempt_id)))


# 函数用途: 把本次执行登记的执行权关闭重做并入清单；越界或不在原冻结范围的登记只能让清单收为不完整。
def _merge_stop_authority_close(manifest, targets):
    if not targets.pending_authority_close:
        return manifest
    merged = {entry["target"]: entry for entry in manifest.get("pending_authority_close", ())}
    for target_id, entry in targets.pending_authority_close.items():
        merged.setdefault(target_id, dict(entry))
    entries = [merged[target_id] for target_id in sorted(merged)]
    valid = [entry for entry in entries if _valid_authority_close_entry(manifest, entry)]
    if len(valid) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
        return _with_delivery_failure(manifest, "authority_close", "target_limit")
    result = {**manifest, "pending_authority_close": valid} if valid else manifest
    if len(valid) != len(entries):
        return _with_delivery_failure(result, "authority_close", "original_scope_unverified")
    return result


def merge_stop_input_cleanup(manifest, targets):
    manifest = _merge_stop_authority_close(manifest, targets)
    if not targets.pending_input_cleanup:
        return manifest
    merged = {tuple(row) for row in manifest.get("pending_input_cleanup", ())} | targets.pending_input_cleanup
    if len(merged) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
        return _with_delivery_failure(manifest, "input_cleanup", "target_limit")
    return {**manifest, "pending_input_cleanup": [list(row) for row in sorted(merged)]}


# 函数用途: 把收集到的 acted 目标转成可落盘的有序列表。
def acted_lists(targets: _StopTargets) -> dict[str, list[str]]:
    return {kind: sorted(targets.acted[kind]) for kind in STOP_TARGET_KINDS}


# 函数用途: 合并两份 acted 目标清单。
def merge_acted(first: dict, second: dict) -> dict[str, list[str]]:
    return {kind: sorted(set(first.get(kind, ())) | set(second.get(kind, ()))) for kind in STOP_TARGET_KINDS}


def _unique_live_stop_request(requests, generations) -> str:
    live = [request_id for request_id in requests
            if _valid_request_generation(row := generations.get(request_id)) and row[0]]
    return live[0] if len(live) == 1 else ""


def frozen_live_stop_request(manifest: dict) -> str:
    """首个回执的展示绑定只认原代，之后的首次领取不影响既有绑定。"""
    return _unique_live_stop_request(manifest.get("stop_requests", ()), manifest.get("stop_request_generations", {}))


def acted_live_stop_request(manifest: dict, acted: dict) -> str:
    """选出已经处理、带确切执行身份且唯一的原请求，含冻结后的首次领取。"""
    return _unique_live_stop_request(acted.get("requests", ()), _manifest_request_generations(manifest) or {})


# LLM: 只读：不写停止意图、不取回合锁。先列 inbox 再列 processing，从排队转入执行的请求总能在其中之一看到；
#   客户端在首次受理前给出的精确回合（expected_turn_id / expected_execution）直接计入。任一来源读错或超上限只把
#   清单标为不完整（未知部分最终如实报 physical_exit_unconfirmed），不阻止停止本身。
# 函数用途: 在首次受理时冻结本次停止的候选目标清单。
def freeze_stop_manifest(agent: object, paths, scope, *, prepare_fence: bool = False,
                         queue_deadline: float | None = None) -> dict:
    from ..settings.defaults import default_config_int
    from ..settings.model_scope import deployment_model_config
    from .background_resource_report import (
        background_store_root,
        list_running_background_processes,
        session_background_processes,
    )
    from .control_service import (
        _claim_is_current,
        _conversation_thread_for_scope,
        _linked_conversation_task_id,
        _record_id,
        _request_agent_for_scope,
        _steer_expected_turn_id,
        _stop_queue_report,
    )
    from .execution_target import GatewayExecutionTarget, _background_target

    try:
        window = deployment_model_config(agent).gateway_stop_late_proof_window_seconds
    except AttributeError:
        window = default_config_int("gateway_stop_late_proof_window_seconds")
    frozen_at = time.time()
    requests: set[str] = set()
    roots: set[str] = set()
    turns: set[tuple[str, str]] = set()
    turn_claims = {}
    foreground_claims = {}
    processes: set[str] = set()
    running = []
    thread_ids: list[str] = []
    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    for turn_id in (_steer_expected_turn_id(scope), expected.turn_id if expected is not None else ""):
        if turn_id:
            requests.add(turn_id)
    records, complete, queue_pending = _stop_queue_report(
        paths, scope, _STOP_MANIFEST_TARGET_LIMIT_RECORDS, deadline=queue_deadline)
    inventory_errors = {} if complete else {"queue_inventory": "original_scope_unverified"}
    for record in records:
        if request_id := _record_id(record):
            requests.add(request_id)
        # 处理中请求所连的持久任务与请求同属一次执行，一并计入候选根任务。
        if linked := _linked_conversation_task_id(record):
            roots.add(linked)
    try:
        owner = _request_agent_for_scope(agent, scope)
        store = getattr(owner, "conversation_store", None)
        if "stop_scope" in scope.metadata:
            thread_ids = [str(thread_id) for thread_id in scope.metadata.get("target_thread_ids", ())]
        elif store is not None:
            current = _conversation_thread_for_scope(store, scope)
            thread_ids = [current.thread_id] if current is not None else []
        for thread_id in thread_ids:
            links, errors = store.tasks.active_report(thread_id)
            complete = complete and not errors
            if errors:
                inventory_errors["task_inventory"] = "incomplete_links"
            roots.update(link.task_id for link in links if link.task_id)
            claim, error = store.claims.load_report(thread_id)
            complete = complete and not error
            if error:
                inventory_errors["claim_inventory"] = "original_claim_unreadable"
            if _claim_is_current(claim, thread_id):
                if claim.get("reason") == "gateway_foreground_turn":
                    foreground_claims[thread_id] = claim.get("task_id")
                authority = claim.get("runtime_authority")
                turn_id = authority.get("invocation_run_id") if isinstance(authority, dict) else None
                if isinstance(turn_id, str) and turn_id:
                    turns.add((thread_id, turn_id))
                    target = _background_target(store, claim, thread_id)
                    if target is not None and target.turn_id == turn_id:
                        turn_claims[turn_id] = _stop_claim_reference(target, target.task_id)
        wide = scope.metadata.get("stop_scope") == "session" or scope.metadata.get("target_thread_id")
        if thread_ids and (wide or not (_steer_expected_turn_id(scope) or expected)):
            owner_home = str(Path(str(owner.home_paths.owner_home_dir)).expanduser().resolve(strict=False))
            running, errors = list_running_background_processes(background_store_root(owner_home, owner_home))
            complete = complete and not errors
            if errors:
                inventory_errors["process_inventory"] = "original_processes_unreadable"
            for thread_id in thread_ids:
                processes.update(session_id for row in session_background_processes(running, thread_id)
                                 if (session_id := str(row.get("session_id") or "")))
    except Exception as exc:  # noqa: BLE001 - 冻结读错只让清单不完整，不能阻止停止本身
        complete = False
        inventory_errors["original_inventory"] = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
    candidates = {"requests": sorted(requests), "roots": sorted(roots),
                  "turns": sorted([thread_id, turn_id] for thread_id, turn_id in turns), "processes": sorted(processes)}
    for kind, values in candidates.items():
        if len(values) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
            candidates[kind] = values[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS]
            complete = False
    turn_claims = {turn_id: turn_claims[turn_id] for _, turn_id in candidates["turns"] if turn_id in turn_claims}
    manifest = {"schema": STOP_MANIFEST_SCHEMA, "frozen_at": frozen_at, "complete": complete,
                "late_proof_window_seconds": window,
                "thread_ids": sorted(thread_ids), "candidates": candidates, "acted": None,
                **({"turn_claims": turn_claims} if turn_claims else {}),
                **({"fence_errors": inventory_errors} if inventory_errors else {})}
    if prepare_fence and complete and queue_pending is not None:
        manifest["pending_queue_coverage"] = queue_pending
    elif queue_pending is not None:
        manifest["complete"] = False
    if prepare_fence:
        # 先持久化原代。进程在 DB 提交后、执行回执写入前退出，重试也不会另选新回合。
        roots, selected = set(), set()
        manifest["stop_roots"] = []
        with _fence_observation(manifest, "resolve_owner"):
            owner = _request_agent_for_scope(agent, scope)
            with stop_targets_scope(manifest):
                _stop_fence_roots(agent, owner, paths, scope, manifest, records, roots, selected, foreground_claims)
        if len(roots) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
            _note_fence_failure(manifest, "root_limit", "target_limit")
        manifest["stop_attempts"] = [list(row) for row in sorted(roots)[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS]]
        manifest["stop_requests"] = sorted(selected)
        manifest["stop_roots"] = sorted(set(manifest["stop_roots"]))
        manifest["stop_processes"], manifest["pty_refs"] = [], []
        if candidates["processes"]:
            with _fence_observation(manifest, "leftover_resources"):
                _freeze_leftover_targets(owner, paths, scope, manifest, records, running)
        manifest["stop_started_at"] = frozen_at
        manifest["frozen_at"] = 0
    # 即使只中断信号而不发布围栏，重投也只能命中首次看见的 transport 和 runtime 代次。
    generations = dict.fromkeys(candidates["requests"])
    for record in records:
        request_id = _record_id(record)
        if request_id in generations:
            with _fence_observation(manifest, "request_generation"):
                generations[request_id] = _request_generation(record.payload, request_id)
    manifest["stop_request_generations"] = generations
    if prepare_fence:
        return manifest
    return refresh_stop_runner_freeze(agent, scope, manifest)


def _freeze_leftover_targets(owner, paths, scope, manifest, records, running):
    from ..tooling.process_scope import ProcessExecutionScope
    from ..tooling.pty_sessions import pty_session_registry
    from .background_resource_report import session_leftover_candidates
    from .control_service import _record_id, _session_protected_task_ids, _steer_expected_turn_id

    wide = scope.metadata.get("stop_scope") == "session" or scope.metadata.get("target_thread_id")
    if not wide and (_steer_expected_turn_id(scope) or scope.metadata.get("expected_execution") or manifest["stop_roots"]
                     or any(record.path.parent == paths.processing and _record_id(record) in manifest["stop_requests"]
                            for record in records)):
        return
    home = str(owner.home_paths.owner_home_dir)
    store = owner.conversation_store
    scopes = set()
    allowed = frozenset(manifest["candidates"]["processes"])
    for thread_id in manifest["thread_ids"]:
        for row in session_leftover_candidates(running, thread_id, _session_protected_task_ids(store, thread_id),
                                              task_link_report=store.tasks.load_report, allowed_session_ids=allowed):
            manifest["stop_processes"].append(row["session_id"])
            if row.get("run_id"):
                scopes.add(ProcessExecutionScope(home, thread_id, row["root_task_id"], row["run_id"], row["attempt_id"]))
    if scopes:
        refs = pty_session_registry.freeze_stop_refs(scopes)
        if len(refs) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
            _note_fence_failure(manifest, "pty_freeze", "target_limit")
        manifest["pty_refs"] = refs[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS]


def acknowledge_stop_pty_proofs(receipt):
    manifest = receipt.stop_manifest or {}
    if exited := set(manifest.get("pty_exited", ())):
        from ..tooling.pty_sessions import pty_session_registry

        refs = [ref for ref in manifest["pty_refs"] if ref["session_id"] in exited]
        pty_session_registry.ack_stop_refs(refs, operation_id=receipt.operation_id)


def observe_stop_ptys(agent, scope, manifest, *, operation_id=None):
    """只为首次冻结的 PTY 读取/投递，已亲见的退出结果随原停止回执保存。"""
    refs = manifest.get("pty_refs", ())
    if not refs:
        return manifest
    from ..tooling.pty_sessions import pty_session_registry
    from .control_service import _request_agent_for_scope

    home = str(_request_agent_for_scope(agent, scope).home_paths.owner_home_dir)
    acted, exited = set(manifest.get("pty_acted", ())), set(manifest.get("pty_exited", ()))
    outstanding = []
    for ref in refs:
        sid = ref["session_id"]
        if sid in exited:
            continue
        if not pty_session_registry.owns_stop_ref(ref):
            manifest = _with_delivery_failure(manifest, "pty_delivery", "foreign_registry")
            continue
        if ref["scope"]["owner_home"] != home:
            manifest = _with_delivery_failure(manifest, "pty_delivery", "owner_mismatch")
            continue
        state = pty_session_registry.stop_ref_state(ref)
        if state in {"retired", "not_started"}:
            exited.add(sid)
            acted.add(sid)
        elif state == "requested":
            acted.add(sid)
        elif operation_id is not None and state == "selected" and sid not in acted:
            outstanding.append(ref)
    if outstanding:
        acted.update(pty_session_registry.request_stop_refs(outstanding, operation_id=operation_id))
    if acted == set(manifest.get("pty_acted", ())) and exited == set(manifest.get("pty_exited", ())):
        return manifest
    return {**manifest, "pty_acted": sorted(acted), "pty_exited": sorted(exited)}


def stop_ptys_await_delivery(manifest):
    if not manifest.get("pty_refs"):
        return False
    from ..tooling.pty_sessions import pty_session_registry

    acted = set(manifest.get("pty_acted", ()))
    return any(ref["session_id"] not in acted and pty_session_registry.stop_ref_state(ref) == "selected"
               for ref in manifest.get("pty_refs", ()))


def stop_ptys_await_proof(manifest):
    if not manifest.get("pty_acted"):
        return False
    from ..tooling.pty_sessions import pty_session_registry

    waiting = set(manifest.get("pty_acted", ())) - set(manifest.get("pty_exited", ()))
    return any(ref["session_id"] in waiting and pty_session_registry.owns_stop_ref(ref)
               for ref in manifest.get("pty_refs", ()))


def _with_delivery_failure(manifest, stage, reason):
    if stage in manifest.get("fence_errors", {}):
        return manifest
    result = {**manifest, "fence_errors": dict(manifest.get("fence_errors", {}))}
    _note_fence_failure(result, stage, reason)
    if pending := manifest.get("pending_database_fence"):
        result["pending_database_fence"] = {**pending, "inventory_complete": False}
    return result


def expire_first_delivery(manifest):
    """有限等待结束不再驱动副作用，原来没送达的目标仍须列为未证。"""
    result = {**_with_delivery_failure(manifest, "first_delivery", "window_expired"), "acted_partial": True}
    result.pop("pending_first_delivery", None)
    return result


def _note_fence_failure(manifest, stage, reason):
    manifest["complete"] = False
    # 每个阶段仅记录首因，坏条目不遮盖已确认的兄弟，也不会使回执随错误数量膨胀。
    manifest.setdefault("fence_errors", {}).setdefault(stage, reason)


@contextmanager
def _fence_observation(manifest, stage):
    try:
        yield
    except Exception as exc:  # 取消信号仍须投递，退出证明显式保留未确认。
        _note_fence_failure(manifest, stage, getattr(exc, "sqlite_errorname", None) or type(exc).__name__)


def _stop_fence_roots(agent, owner, paths, scope, manifest, records, roots, selected, foreground_claims):
    from dataclasses import replace

    from .control_service import (
        _active_conversation_task,
        _active_turn_request_id,
        _control_active_conversation_links,
        _control_conversation_links_snapshot,
        _record_id,
        _request_accepts_active_input,
        _request_is_detached,
        _root_control_links,
        _stop_request_owner_matches,
        _stop_request_thread_id,
    )
    from .execution_control import (
        bind_execution_scope,
        rebind_stop_to_original_request,
        resolve_execution_control,
    )
    from .execution_target import GatewayExecutionTarget
    from .request_binding import gateway_runtime_authority

    repo = getattr(getattr(owner, "subagents", None), "runtime_db", None)
    if repo is None:
        return
    expected = scope.metadata.get("expected_turn_id")
    wide = bool(scope.metadata.get("target_thread_id") or scope.metadata.get("stop_scope") == "session")
    candidates = manifest["candidates"]
    requests = set(candidates["requests"])
    expected_execution = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    by_thread = {}
    for record in records:
        if (_record_id(record) in requests and _request_accepts_active_input(record)
                and (not scope.metadata.get("stop_scope") or _stop_request_owner_matches(record.payload, scope))):
            thread = _stop_request_thread_id(record.payload)
            if not thread and len(manifest["thread_ids"]) == 1:
                thread = manifest["thread_ids"][0]
            if expected and _active_turn_request_id(record) != expected:
                continue
            if record.path.parent == paths.inbox:
                if (record.payload.get("source") != "plugin" and (wide or not _request_is_detached(record))
                        and (thread in manifest["thread_ids"] or not thread)
                        and (expected_execution is None or (expected_execution.kind == "request"
                             and expected_execution.turn_id == _record_id(record)
                             and isinstance(record.payload.get("active_turn_recovery"), dict)
                             and record.payload.get("execution_attempt_id") in ("", None, expected_execution.execution_attempt_id)))):
                    selected.add(_record_id(record))
            else:
                by_thread.setdefault(thread, []).append(record)
    for thread in manifest["thread_ids"]:
        scoped = replace(scope, metadata={**scope.metadata, "selected_stop_thread_id": thread})
        target = active = None
        bound_tasks = set()
        live = by_thread.get(thread, [])
        # 唯一前台原件与本轮已核的 claim 一致时，直接走下方的请求绑定。发布时仍复核终态、归属和代次。
        direct = (not wide and "expected_execution" not in scope.metadata and len(live) == 1
                  and foreground_claims.get(thread) == f"gateway:{_record_id(live[0])}"
                  and not live[0].payload.get("system_task") and not _request_is_detached(live[0]))
        if not direct:
            with _fence_observation(manifest, "execution_lookup"):
                target, active = resolve_execution_control(agent, paths, scoped)
        if target and active and (bind_execution_scope(scoped, target) or rebind_stop_to_original_request(scoped, target)):
            if target.kind == "request" and target.turn_id in requests:
                selected.add(target.turn_id)
            binding = target.runtime_authority
            if binding and (target.turn_id in requests or [thread, target.turn_id] in candidates["turns"]):
                roots.add((thread, binding["agent_run_id"], binding["attempt_id"]))
                if target.task_id:
                    bound_tasks.add(target.task_id)
                # 精确前台目标会跳过下面的 live 遍历。请求先收取消、根任务准入暂忙时，
                # 原停止车道仍须能凭冻结代次补送该根，不能只核运输回执。
                if target.kind == "request" and target.turn_id in requests and binding["task_id"] in candidates["roots"]:
                    request = active.linked_request or active
                    if not _request_is_detached(request):
                        bound_tasks.add(binding["task_id"])
                        manifest["stop_roots"].append(binding["task_id"])
        if "expected_execution" in scope.metadata or (target and active and not wide):
            continue
        if wide or len(live) == 1:
            for record in live:
                selected.add(_record_id(record))
                with _fence_observation(manifest, "request_binding"):
                    binding = gateway_runtime_authority(record.payload, _record_id(record))
                    if binding:
                        roots.add((thread, binding["agent_run_id"], binding["attempt_id"]))
                        bound_tasks.add(binding["task_id"])
                        if binding["task_id"] in candidates["roots"]:
                            manifest["stop_roots"].append(binding["task_id"])
        if expected:
            continue
        if wide:
            tasks = []
            with _fence_observation(manifest, "links_lookup"):
                links, errors, execution = _control_conversation_links_snapshot(owner.conversation_store, thread)
                if errors:
                    _note_fence_failure(manifest, "links_lookup", "incomplete_links")
                tasks = [link.task_id for link in _root_control_links(owner, _control_active_conversation_links(
                    owner.conversation_store, thread, links, execution=execution, include_detached=True))]
        elif not live:
            active = _active_conversation_task(agent, scoped, ordinary_only=True)
            tasks = [_record_id(active)] if active is not None else []
        else:
            tasks = []
        for task_id in set(tasks).intersection(candidates["roots"]):
            manifest["stop_roots"].append(task_id)
            # 原运输/认领已给出精确根代次；同一行的重复反查暂忙不能让完整清单失效。
            if task_id in bound_tasks:
                continue
            with _fence_observation(manifest, "root_lookup"):
                row = repo.main_agent_run_for_task(task_id)
                if row is not None and row["current_attempt_id"]:
                    roots.add((thread, row["agent_run_id"], row["current_attempt_id"]))
    if not manifest["thread_ids"] and len(by_thread.get("", [])) == 1 and expected_execution is None:
        selected.add(_record_id(by_thread[""][0]))
    # 背景无用户接管的代次续跑由发表围栏阶段从这些原 run 验证，并沿其已有的暂忙重试。


def _resolve_rotated_bg_attempt(
    repo: object, thread: str, run_id: str, attempt_id: str
) -> tuple[str, str, str]:
    """若冻结代次已被无前台介入的后台续跑轮换到 current_attempt_id，解析为最新后台代。"""
    get_run = getattr(repo, "get_agent_run", None)
    if not callable(get_run) or not run_id or not attempt_id:
        return (thread, run_id, attempt_id)
    row = get_run(run_id)
    if row is None:
        return (thread, run_id, attempt_id)
    current_id = str(row["current_attempt_id"] or "")
    if (
        current_id
        and current_id != attempt_id
        and _is_background_continuation_attempt(repo, run_id, (attempt_id,), current_id)
    ):
        return (thread, run_id, current_id)
    return (thread, run_id, attempt_id)


def _normalize_publish_roots(
    repo: object, roots: set[tuple[str, str, str]]
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    publish_roots: set[tuple[str, str, str]] = set()
    rotated_roots: set[tuple[str, str, str]] = set()
    for thread, run_id, attempt_id in roots:
        resolved = _resolve_rotated_bg_attempt(repo, thread, run_id, attempt_id)
        publish_roots.add(resolved)
        if resolved != (thread, run_id, attempt_id):
            rotated_roots.add(resolved)
    return publish_roots, rotated_roots


def _manifest_request_generations(manifest):
    # 冻结停止有正式目标但缺少代次见证时，不能把同名继任的终态或中断通道当成原件。
    generations = manifest.get("stop_request_generations", {} if "stop_requests" in manifest else None)
    if claims := manifest.get("activated_first_claims"):
        return {**generations, **{request_id: [ref[1], 1, ref[3], ref[4]] for request_id, ref in claims.items()}}
    return generations


def _request_generation(payload, request_id):
    from .request_binding import gateway_runtime_authority

    binding = gateway_runtime_authority(payload, request_id)
    row = [payload.get("execution_attempt_id", ""), payload.get("lease_epoch", 0),
           binding.get("agent_run_id", ""), binding.get("attempt_id", "")]
    if not _valid_request_generation(row):
        raise DataCorruptionError("gateway stop request generation is invalid")
    return row


def _valid_request_generation(row):
    return (type(row) is list and len(row) == 4 and type(row[0]) is str and type(row[1]) is int and row[1] >= 0
            and type(row[2]) is str and type(row[3]) is str and bool(row[2]) == bool(row[3]))


def _request_generation_matches(generations, request_id, payload):
    if generations is None:
        return True
    expected = generations.get(request_id)
    if expected is None:
        return False
    from .request_errors import ConversationPersistenceError

    try:
        current = _request_generation(payload, request_id)
    except (ConversationPersistenceError, DataCorruptionError):
        return False
    return _same_request_generation(expected, current, payload)


def _same_request_generation(expected, current, payload):
    # 接受新队列请求的首次认领；同 ID 重领会递增 lease_epoch，不能继承停止权。
    first_claim = expected == ["", 0, "", ""] and _is_first_request_claim(payload)
    return (first_claim or current[:2] == expected[:2]) and (not expected[2] or current[2:] == expected[2:])


def _is_first_request_claim(payload):
    lease_epoch, attempts = payload.get("lease_epoch"), payload.get("attempts")
    return (type(lease_epoch) is int and lease_epoch == 1 and type(attempts) is int and attempts == 1
            and _string_list([payload.get("execution_attempt_id")]))


def _first_claim_matches_unbound_generation(expected, transport_id):
    # 首次冻结可先于领取，也可在首个运输令牌已提交、运行权限尚未绑定时发生。
    return expected == ["", 0, "", ""] or bool(transport_id and expected == [transport_id, 1, "", ""])


def _is_background_continuation_attempt(
    repository, agent_run_id: str, frozen_attempt_ids, current_attempt_id: str
) -> bool:
    """仅当从原冻结代次到当前执行轮之间每一代均属后台续跑（中间无用户回合接管）时返回 True（O(1) 走仓库点查）。"""
    checker = getattr(repository, "is_uninterrupted_background_continuation", None)
    if not callable(checker):
        return False
    return bool(checker(agent_run_id, frozen_attempt_ids, current_attempt_id))


def stop_root_generation_allowed(task_id, repository):
    targets = _ACTIVE_TARGETS.get()
    if targets is None or targets.root_attempts is None:
        return True
    row = repository.main_agent_run_for_task(task_id) if repository is not None else None
    if not row:
        return False
    run_id = str(row["agent_run_id"] or "")
    current_id = str(row["current_attempt_id"] or "")
    if (run_id, current_id) in targets.root_attempts:
        return True
    frozen_for_run = {aid for rid, aid in targets.root_attempts if rid == run_id}
    return _is_background_continuation_attempt(repository, run_id, frozen_for_run, current_id)


def stop_request_generation_allowed(request_id, payload):
    targets = _ACTIVE_TARGETS.get()
    if targets is None or _request_generation_matches(targets.request_generations, request_id, payload):
        return True
    targets.partial = True
    return False


def recover_stop_request_generations(paths, manifest, origin):
    """旧草案没有 transport 快照，只从草案冻结的 runtime 和早于草案的同一次真实领取恢复。"""
    from .request_binding import gateway_runtime_authority

    generations = dict.fromkeys(manifest["candidates"]["requests"])
    attempts = {tuple(row[1:]) for row in manifest["stop_attempts"]}
    for request_id in generations:
        with _fence_observation(manifest, "request_generation"):
            payload = _record_payload(paths.processing / f"{request_id}.json") or {}
            binding = gateway_runtime_authority(payload, request_id)
            started = payload.get("lease_started_at")
            if (type(started) in (float, int) and 0 < started <= origin
                    and binding and binding["gateway_execution_attempt_id"] == payload.get("execution_attempt_id")
                    and (binding["agent_run_id"], binding["attempt_id"]) in attempts):
                generations[request_id] = _request_generation(payload, request_id)
            else:
                _note_fence_failure(manifest, "request_generation", "original_generation_unproven")
    return generations


def _fence_request_bindings(paths, scope, manifest, stop_id):
    roots = set()
    busy = False
    for request_id in manifest.get("stop_requests", ()):
        with _fence_observation(manifest, "request_publish"):
            try:
                with try_frozen_stop_request(paths, request_id):
                    _publish_request_fence(paths, scope, manifest, stop_id, request_id, roots)
            except StopRequestLockBusy:
                busy = True
    return roots, busy


def _publish_request_fence(paths, scope, manifest, stop_id, request_id, roots):
    from .control_service import _stop_request_owner_matches, _stop_request_thread_id
    from .io import gateway_record_exists, update_json_file_atomic
    from .owner_retention import gateway_terminal_exists
    from .queue_service import mark_request_stopping_payload
    from .request_binding import gateway_runtime_authority

    name = f"{request_id}.json"
    if gateway_terminal_exists(paths, name):
        return
    path = paths.processing / name
    if not gateway_record_exists(path):
        path = paths.inbox / name
    if not gateway_record_exists(path):
        return

    def fence(payload):
        thread = _stop_request_thread_id(payload)
        if (payload.get("id") != request_id or not _stop_request_owner_matches(payload, scope)
                or (thread and thread not in manifest["thread_ids"])):
            return payload
        if not _request_generation_matches(_manifest_request_generations(manifest), request_id, payload):
            _note_fence_failure(manifest, "request_generation", "original_generation_changed")
            return payload
        binding = gateway_runtime_authority(payload, request_id)
        if binding:
            roots.add((thread, binding["agent_run_id"], binding["attempt_id"]))
        fenced = {**payload, "tool_stop_fence": stop_id}
        if (path.parent == paths.inbox and payload.get("status", "pending") == "pending"
                and not payload.get("execution_attempt_id")
                and not (payload.get("cancel_requested") is True and payload.get("turn_phase") == "closing")):
            # 在同一个 T 内完成原待领项的取消写入，领取车道只能结清这个原件。
            return mark_request_stopping_payload(fenced, user_id=scope.user_id, now=time.time())
        return fenced

    try:
        update_json_file_atomic(path, fence, require_existing=True, blocking=False)
    except BlockingIOError as exc:
        raise StopRequestLockBusy(request_id) from exc


def publish_stop_manifest(agent, paths, scope, manifest, stop_id, *, deadline=None):
    from ..io.sqlite_connection import sqlite_error_details
    from .control_operation_service import _first_stop_wait_seconds
    from .control_service import _request_agent_for_scope

    prior = manifest.get("pending_database_fence")
    manifest = dict(manifest)
    errors = dict(manifest.pop("fence_errors", {}))
    if prior is not None:
        # 原失败只属于抢库，读不全的清单、缺失的 runner 或其它失败绝不由一次补交抹除。
        errors.pop("database_publish", None)
        manifest["complete"] = prior["inventory_complete"]
    if errors:
        manifest["fence_errors"] = errors
    request_busy = False
    if prior is None:
        roots, request_busy = _fence_request_bindings(paths, scope, manifest, stop_id)
        roots.update(map(tuple, manifest.get("stop_attempts", ())))
    else:
        roots = set(map(tuple, prior["roots"]))
    if not roots:
        if request_busy:
            raise StopRequestLockBusy(stop_id)
        return refresh_stop_runner_freeze(agent, scope, {**manifest, "frozen_at": time.time()})

    started = manifest.get("stop_started_at") or time.time()
    if deadline is None:
        deadline = time.monotonic() + _first_stop_wait_seconds(STOP_FIRST_CONVERGENCE_WAIT_SECONDS)
    publish_roots = set(roots)
    try:
        repo = _request_agent_for_scope(agent, scope).subagents.runtime_db
        publish_roots, rotated_roots = _normalize_publish_roots(repo, roots)
        if rotated_roots and "stop_attempts" in manifest:
            existing_attempts = [list(row) for row in manifest["stop_attempts"]]
            seen_attempts = {tuple(row) for row in existing_attempts if len(row) == 3}
            for row in sorted(rotated_roots):
                if row not in seen_attempts and len(existing_attempts) < _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
                    existing_attempts.append(list(row))
                    seen_attempts.add(row)
            manifest["stop_attempts"] = existing_attempts
        published = repo.publish_thread_stop(sorted(publish_roots), stop_id, deadline=deadline)
    except Exception as exc:  # 仍投递停止；只有有结构码的锁忙由原车道按原身份重试。
        if request_busy:
            raise StopRequestLockBusy(stop_id) from exc
        detail = sqlite_error_details(exc)
        if prior is None:
            manifest = refresh_stop_runner_freeze(agent, scope, manifest)
        if detail.get("category") == "busy":
            manifest["pending_database_fence"] = {
                "inventory_complete": manifest["complete"],
                "roots": [list(row) for row in sorted(publish_roots)],
            }
        else:
            manifest.pop("pending_database_fence", None)
        _note_fence_failure(manifest, "database_publish", detail.get("sqlite_errorname") or type(exc).__name__)
        return {**manifest, "stop_started_at": started, "frozen_at": 0}
    if request_busy:
        raise StopRequestLockBusy(stop_id)
    manifest.pop("pending_database_fence", None)
    if not published:
        _note_fence_failure(manifest, "database_publish", "target_generation_changed")
        return {**manifest, "stop_started_at": started, "frozen_at": 0}
    return refresh_stop_runner_freeze(agent, scope, {**manifest, "frozen_at": time.time()})


def stop_runner_freeze_deadline(manifest):
    """使用首次受理时间，已发布围栏且可核对原代次时允许在原补证窗口内补采。"""
    origin = manifest.get("stop_started_at") or manifest["frozen_at"]
    span = STOP_CONVERGENCE_DEADLINE_SECONDS
    if (manifest["frozen_at"] and manifest["complete"] and not manifest.get("pending_database_fence")
            and not manifest.get("acted_partial")
            and "stop_request_generations" in manifest and "stop_attempts" in manifest):
        span = max(span, manifest.get("late_proof_window_seconds", 0))
    return origin + span


def stop_runner_freeze_expired(manifest):
    return bool(manifest.get("pending_runner_freeze") and time.time() >= stop_runner_freeze_deadline(manifest))


def refresh_stop_queue_coverage(paths, scope, manifest, *, expired):
    from .control_service import verify_frozen_stop_queue_coverage

    witness = manifest["pending_queue_coverage"]
    verified = (verify_frozen_stop_queue_coverage(paths, scope, witness, _STOP_MANIFEST_TARGET_LIMIT_RECORDS)
                if manifest["complete"] and not expired else False)
    if verified is None:
        return manifest
    result = {**manifest}
    result.pop("pending_queue_coverage")
    if not verified:
        return _with_delivery_failure(result, "queue_coverage", "window_expired" if expired else "original_scope_unverified")
    return result


def refresh_stop_input_cleanup(agent, scope, manifest, *, expired):
    from ..conversation.input_dependencies import input_dependency_access
    from .control_service import _request_agent_for_scope

    failed = None
    pending = []
    attempts = set(map(tuple, manifest["stop_attempts"]))
    if expired:
        failed = "window_expired"
    else:
        owner = _request_agent_for_scope(agent, scope)
        store, repo = owner.conversation_store, owner.subagents.runtime_db
        for ref in manifest["pending_input_cleanup"]:
            task_id, thread_id, run_id = ref
            try:
                with store.tasks.transition_guard(task_id):
                    link, error = store.tasks.load_report(task_id)
                    row = repo.main_agent_run_for_task(task_id)
                    if (error or link is None or link.thread_id != thread_id
                            or link.status not in {"cancelled", "interrupted"} or link.input_dependency_refs
                            or row is None or row["run_id"] != run_id
                            or (thread_id, row["agent_run_id"], row["current_attempt_id"]) not in attempts):
                        failed = "original_input_cleanup_scope_unverified"
                        continue
                    input_dependency_access(owner).schedule(task_id)
                    if repo.input_deadline_wakes(task_id):
                        pending.append(ref)
            except Exception as exc:  # 只有原清理可重试的暂忙可续核，不能忽略其他故障。
                if retryable_stop_busy(exc):
                    pending.append(ref)
                else:
                    reason = getattr(exc, "reason", None)
                    failed = (reason if isinstance(reason, str) and reason
                              else sqlite_error_details(exc).get("sqlite_errorname") or type(exc).__name__)
                    logger.warning("GATEWAY_STOP_INPUT_CLEANUP_UNVERIFIED task_id=%s reason=%s", task_id, failed)
    if pending == manifest["pending_input_cleanup"]:
        return manifest
    result = dict(manifest)
    if pending:
        result["pending_input_cleanup"] = pending
    else:
        result.pop("pending_input_cleanup")
    return _with_delivery_failure(result, "input_cleanup", failed) if failed else result


# LLM: 只在停止车道或同 ID 重试的原操作锁内运行，只处理首次受理时登记的原目标：主链当前代次与登记不符（含后台换代）
#   按冲突收为未确认，不改投新代；关闭生效前遇到可重试的准入拒绝或锁忙的项留到下一拍，其余错误（含不可重试的暂缓，
#   保留其原因）记 authority_close 失败。补证到期不能撤销待关权项。主资源一旦冻结并交出清理，该项不再重做（不会二次关闭或
#   二次提交清理）：仍欠的空输入期限清理交回 pending_input_cleanup 按原规则续核，其余后续失败直接收为未确认。
# 函数用途: 推进停止回执里延后的原执行权关闭与主资源冻结，返回更新后的清单。
def refresh_stop_authority_close(agent, scope, manifest, *, expired):
    from .control_service import _redo_stop_authority_close, _request_agent_for_scope

    entries = manifest["pending_authority_close"]
    failed, pending, owed = None, [], []
    owner = _request_agent_for_scope(agent, scope)
    attempts = {tuple(row) for row in manifest.get("stop_attempts", ())}
    for entry in entries:
        try:
            inputs, failure = _redo_stop_authority_close(owner, entry, attempts)
        except Exception as exc:  # 关闭生效前：只有可重试的准入拒绝与锁忙可续核，不能忽略其他故障。
            if retryable_stop_busy(exc):
                pending.append(entry)
                continue
            reason = getattr(exc, "reason", None)
            inputs, failure = None, (reason if isinstance(reason, str) and reason
                                     else sqlite_error_details(exc).get("sqlite_errorname") or type(exc).__name__)
        if failure:
            failed = failure
            logger.warning("GATEWAY_STOP_AUTHORITY_CLOSE_UNVERIFIED target=%s reason=%s", entry["target"], failure)
        if inputs is not None:
            owed.append(tuple(inputs))
    if pending == entries:
        return manifest
    result = dict(manifest)
    if pending:
        result["pending_authority_close"] = pending
    else:
        result.pop("pending_authority_close")
    if owed and expired:
        result = _with_delivery_failure(result, "input_cleanup", "window_expired")
    elif owed:
        merged = {tuple(row) for row in result.get("pending_input_cleanup", ())} | set(owed)
        if len(merged) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
            result = _with_delivery_failure(result, "input_cleanup", "target_limit")
        else:
            result["pending_input_cleanup"] = [list(row) for row in sorted(merged)]
    return _with_delivery_failure(result, "authority_close", failed) if failed else result


def refresh_stop_runner_freeze(agent, scope, manifest):
    from .control_service import _request_agent_for_scope

    if stop_runner_freeze_expired(manifest):
        return manifest
    candidates = manifest["candidates"]
    roots = set(candidates["roots"]) | set(candidates["requests"]) | {ref[1] for ref in manifest.get("turn_claims", {}).values()}
    result = dict(manifest)
    retry = result.pop("pending_runner_freeze", False)
    refs = set(map(tuple, result.get("runner_refs", ())))
    started = result.get("stop_started_at") or result["frozen_at"]
    window = (started, result["frozen_at"] or started) if retry else None
    try:
        with nonblocking_sqlite_checkout():
            owner = _request_agent_for_scope(agent, scope)
            first_claims = result.get("activated_first_claims", {})
            deadline = stop_runner_freeze_deadline(manifest)
            _freeze_descendant_runners(
                owner, roots - first_claims.keys(), refs, window=window, deadline=deadline,
            )
            for request_id, ref in first_claims.items():
                # 入队原件首领后到围栏提交前衍生的 runner 仍须保有独立退出证据。
                _freeze_descendant_runners(owner, {request_id}, refs, window=(started, ref[5]), deadline=deadline)
    except Exception as exc:
        # 已知未结提交、旧库有界回填待完和 reader 冷开时的 WAL 恢复锁都是暂态；无原生 BUSY 证据的坏索引仍未确认。
        index_unavailable = isinstance(exc, RecoverableRuntimeError) and getattr(exc, "error_code", "") == "SUBAGENT_RUN_INDEX_UNAVAILABLE"
        if isinstance(exc, BlockingIOError) or index_unavailable and (
            getattr(exc, "pending_canonical_commit", False) is True
            or getattr(exc, "stop_backfill_pending", False) is True
            or isinstance(exc.__cause__, BlockingIOError)
            or sqlite_error_details(exc.__cause__).get("category") == "busy"
        ):
            result["pending_runner_freeze"] = True
        else:
            # 库写忙可以单独解除，坏的规范身份不能被后来成功发布的 DB fence 覆盖。
            if pending := result.get("pending_database_fence"):
                result["pending_database_fence"] = {**pending, "inventory_complete": False}
            result["fence_errors"] = dict(result.get("fence_errors", {}))
            _note_fence_failure(result, "runner_freeze", getattr(exc, "error_code", None) or type(exc).__name__)
    if retry and result.get("pending_runner_freeze") and stop_runner_freeze_expired(manifest):
        return manifest
    identities = {ref[1:] for ref in refs}
    if result.get("activated_first_claims") and len(identities) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
        result = _with_delivery_failure(result, "runner_freeze", "target_limit")
    allowed_identities = set(sorted(identities)[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS])
    result["runner_refs"] = [list(ref) for ref in sorted(refs) if ref[1:] in allowed_identities]
    return result


def _runner_sessions(task):
    attrs = task.attributes or {}
    current = attrs.get("runner_session")
    history = attrs.get("runner_session_history") or []
    return [*history, *([current] if current is not None else [])]


def _runner_has_exited(session):
    ended = session.get("ended_at")
    if not (session.get("status") in {"completed", "failed"} and type(ended) in (int, float)
            and math.isfinite(ended) and ended > 0):
        return False
    start = session.get("started_at")
    if type(start) in (int, float) and math.isfinite(start) and ended < start:
        raise ValueError("停止时的 runner 会话退出早于开始")
    return True


class _StopRunnerFreezeUnavailable(RecoverableRuntimeError):
    """停止冻结阶段未结候选超限或运行库读取不可用（保持与索引不可用一致的结构化错误码）。"""

    error_code = "SUBAGENT_RUN_INDEX_UNAVAILABLE"


class _StopRunnerFreezeDeadlineReached(_StopRunnerFreezeUnavailable):
    """停止冻结扫描在收敛期限内未消费完所有根/任务，须保留 pending 语义继续复核。"""

    pending_canonical_commit = True


# LLM: 与上方未结 attempt 读取同型：库读不可用统一交给 refresh_stop_runner_freeze 按原因分辨暂态与永久（暂忙记待补采）。
# 函数用途: 在 runner 冻结扫描里读一行运行库记录，读不出时报冻结暂不可用。
def _runner_freeze_read(read, key):
    try:
        return read(key)
    except (BlockingIOError, sqlite3.Error) as exc:
        raise _StopRunnerFreezeUnavailable(
            f"subagent runtime read unavailable: {getattr(exc, 'sqlite_errorname', type(exc).__name__)}"
        ) from exc


def _freeze_descendant_runners(owner, roots, refs, *, window=None, deadline=None):
    if not roots:
        return
    manager = owner.subagents
    extra_run_ids: set[str] = set(occupied_runner_attempt_run_ids()) | set(registered_runner_attempt_run_ids())
    db_open: frozenset[str] = frozenset()
    runtime_db = getattr(manager, "runtime_db", None)
    open_attempts_reader = getattr(runtime_db, "open_subagent_attempt_run_ids", None)
    if callable(open_attempts_reader):
        try:
            db_open, open_complete = open_attempts_reader()
        except (BlockingIOError, sqlite3.Error) as exc:
            raise _StopRunnerFreezeUnavailable(
                f"subagent open attempt read unavailable: {getattr(exc, 'sqlite_errorname', type(exc).__name__)}"
            ) from exc
        if not open_complete:
            raise _StopRunnerFreezeUnavailable("subagent open attempt inventory truncated")
        extra_run_ids.update(db_open)

    if deadline is None and window:
        deadline = window[0] + STOP_CONVERGENCE_DEADLINE_SECONDS
    sorted_roots = sorted(roots)
    owner_scope_factory = getattr(owner, "stop_freeze_selection_scope", None)
    manager_scope_factory = getattr(manager, "stop_freeze_selection_scope", None)
    if callable(owner_scope_factory):
        selection_scope = owner_scope_factory(
            roots=sorted_roots,
            window=window,
            extra_run_ids=extra_run_ids,
            limit=_STOP_MANIFEST_TARGET_LIMIT_RECORDS,
            deadline=deadline,
        )
    elif callable(manager_scope_factory):
        selection_scope = manager_scope_factory(window=window, extra_run_ids=extra_run_ids)
    else:
        selection_scope = nullcontext(SimpleNamespace(seen_ids=set()))
    with selection_scope as freeze_ctx:
        for root in sorted_roots:
            if deadline is not None and time.time() >= deadline:
                raise _StopRunnerFreezeDeadlineReached("停止冻结扫描在收敛期限内未完成所有根")
            remaining = _STOP_MANIFEST_TARGET_LIMIT_RECORDS - len(freeze_ctx.seen_ids)
            if remaining < 0:
                raise _StopRunnerFreezeUnavailable("停止范围内的未结子代理记录超过冻结清单上限")
            tasks = owner.subagent_runs_for_request(root, limit=_STOP_MANIFEST_TARGET_LIMIT_RECORDS + 1)
            for task in tasks:
                if type(getattr(task, "id", None)) is str and task.id:
                    freeze_ctx.seen_ids.add(task.id)
            if len(freeze_ctx.seen_ids) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
                raise _StopRunnerFreezeUnavailable("停止范围内的未结子代理记录超过冻结清单上限")
            for task in tasks:
                if deadline is not None and time.time() >= deadline:
                    raise _StopRunnerFreezeDeadlineReached("停止冻结扫描在收敛期限内未完成所有子代理")
                if window and task.created_at > window[1]:
                    continue
                active = task.runner_active_attempt_id
                if type(task.id) is not str or not task.id or type(active) is not str:
                    raise ValueError("停止清单的子代或执行轮身份损坏")
                sessions = _runner_sessions(task)
                old_attempt = ""
                if window and 0 < task.runner_last_attempt_at <= window[1]:
                    cancel = (task.attributes or {}).get("cancel_subagents") or {}
                    old_attempt = active or cancel.get("abandoned_attempt_id", "")
                    if type(old_attempt) is not str:
                        raise ValueError("停止清单的原执行轮身份损坏")
                for session in sessions:
                    if (not isinstance(session, dict) or session.get("run_id") != task.id or
                            type(session.get("session_id")) is not str or not session["session_id"] or
                            type(session.get("attempt_id", "")) is not str):
                        raise ValueError("停止清单缺少原 runner 会话身份")
                    attempt = session.get("attempt_id", "")
                    start = session.get("started_at")
                    has_start = type(start) in (int, float) and math.isfinite(start) and start > 0
                    ended = _runner_has_exited(session)
                    overlap = False
                    if window:
                        if not has_start:
                            raise ValueError("停止时的 runner 会话开始时间缺失")
                        if start > window[1] and (not old_attempt or attempt != old_attempt):
                            continue
                        overlap = ended and session["ended_at"] >= window[0]
                    if (overlap or not ended or runner_attempt_occupies_slot(task.id, attempt)
                            or is_interruptible_registered(f"subagent-runner-attempt:{task.id}:{attempt}")):
                        refs.add((root, task.id, attempt, session["session_id"]))
                # 已激活但会话还没发表的窗口；停止交付后只核此 attempt，不追到后继。
                if (not active and not sessions
                        and (task.status not in SUBAGENT_ENDED_STATUSES or task.id in db_open)
                        and manager.runtime_db is not None):
                    row = _runner_freeze_read(manager.runtime_db.agent_run_for_run_id, task.id)
                    active = row["current_attempt_id"] if row is not None else ""
                    if type(active) is not str:
                        raise ValueError("数据库子代执行轮身份损坏")
                if active and not any(s.get("attempt_id") == active for s in sessions):
                    if window and active != old_attempt:
                        row = (_runner_freeze_read(manager.runtime_db.get_attempt, active)
                               if manager.runtime_db is not None else None)
                        if row is None:
                            if task.runner_last_attempt_at > window[1]:
                                continue
                            raise ValueError("无法核实停止时的子代执行轮")
                        if row["started_at"] > window[1]:
                            continue
                    refs.add((root, task.id, active, ""))
                elif window and old_attempt and not active:
                    # 撤权后即使原会话已从有界历史淘汰，仍须校验原回执的完整 session ID 集。
                    cancel = (task.attributes or {}).get("cancel_subagents") or {}
                    if cancel.get("cancelled_at", 0) >= window[0]:
                        refs.add((root, task.id, old_attempt, ""))
                elif (window and not active and not sessions and 0 < task.runner_last_attempt_at <= window[1]
                      and task.ended_at >= window[0]):
                    raise ValueError("停止范围内的子代已执行，原会话退出记录缺失")
                # 业务已终态且尚无会话但宿主仍占物理槽或仍挂中断名的执行轮同样不得漏冻。
                session_attempts = {s.get("attempt_id", "") for s in sessions}
                for live_attempt in sorted(
                    occupied_runner_attempts_for_run(task.id) | registered_runner_attempts_for_run(task.id)
                ):
                    if live_attempt not in session_attempts and live_attempt != active:
                        refs.add((root, task.id, live_attempt, ""))
                if len({ref[1:] for ref in refs}) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
                    raise ValueError("停止清单的 runner 会话超过冻结上限")


def checkpoint_frozen_runner_exits(agent, scope, manifest):
    """独立停止车道只消费原冻结 runner 会话；读回执与 HTTP 轮询不执行补写。"""
    refs = {(run_id, attempt, sid) for _, run_id, attempt, sid in manifest.get("runner_refs", ())}
    if not refs:
        return
    from .control_service import _request_agent_for_scope

    manager = _request_agent_for_scope(agent, scope).subagents
    selected = set()
    for run_id, attempt, sid in refs:
        if sid:
            selected.add((run_id, attempt, sid))
        else:
            # 冻结时 runner 尚未登记会话；仅正式撤权回执里同代的会话属于原目标。
            try:
                task = manager.load(run_id)
            except Exception:
                logger.warning("runner stop session inventory unreadable (run_id=%s)", run_id, exc_info=True)
                continue
            receipt = ((task.attributes or {}).get("cancel_subagents") or {}).get("stop_receipt") or {}
            if (receipt.get("schema") == "runner-stop.v1" and receipt.get("run_id") == run_id
                    and receipt.get("attempt_id") == attempt and isinstance(receipt.get("runner_session_ids"), list)):
                selected.update((run_id, attempt, key) for key in receipt["runner_session_ids"] if isinstance(key, str) and key)
    manager.persistence.checkpoint_runner_exits(selected)


def _acted_runner_roots(manifest, acted):
    roots = set(acted["roots"]) | set(acted["requests"])
    claims = manifest.get("turn_claims", {})
    roots.update(claims[turn][1] for turn in acted["turns"] if turn in claims)
    return roots


def pending_identity_targets(manifest, convergence):
    """详情只列前十六项；若被截断则从有界冻结集合轮转取证，不把后面的目标饿死。"""
    pending = convergence.get("pending", ())
    truncated = convergence.get("pending_count", len(pending)) > len(pending)
    missing = {(item["kind"], item["id"]) for item in pending if "physical_exit" in item.get("missing", ())}
    acted = manifest["acted"]
    roots = _acted_runner_roots(manifest, acted)
    runners = {("runner", run_id, attempt, sid) for root, run_id, attempt, sid in manifest.get("runner_refs", ())
               if root in roots and (truncated or ("runner", run_id) in missing)}
    processes = {("process", sid) for sid in acted["processes"] if truncated or ("process", sid) in missing}
    return sorted(runners | processes)


def _checkpoint_missing_process(owner, manifest, session_id):
    from ..tooling.process_session_cleanup import stop_process_session
    from ..tooling.process_session_store import ProcessSessionStore, process_session_store_root

    record, _ = _frozen_process_record(owner, manifest, session_id)
    if record is None or not record.get("stop_requested"):
        return "unknown"
    cleanup = (record.get("termination") or {}).get("cleanup") or {}
    if cleanup.get("confirmed") is True:
        return "observed"
    home = str(owner.home_paths.owner_home_dir)
    store = ProcessSessionStore(process_session_store_root(home, home))
    result = stop_process_session(store, record, observe_only=True, lock_wait_seconds=0.05)
    return "observed" if result.confirmed else "unknown"


# 函数用途: 核对已转入历史的原会话或撤权时已证实的空集。不能借后继会话或仅凭任务终态签退出。
def _checkpoint_stop_runner(owner, target, *, check_history):
    state = owner.subagents.lifecycle.checkpoint_stopped_runner(*target, now=time.time())
    if state == "unknown" and check_history:
        if not _missing_runner_proofs(owner, [target]):
            return "original"
    return state


# 函数用途: 同一回执超过一页时记住已核完的原代页，不能因详情截断永久等证。
def _original_pages_checked(index, receipt, targets, page, pages, complete):
    version = receipt.input_digest, receipt.updated_at, tuple(targets)
    with _LOCK:
        record = index.records.get(receipt.operation_id) if index else None
        if record is None:
            return False
        seen = record["original_pages"] if record.get("original_version") == version else 0
        seen = seen | (1 << page) if complete else seen & ~(1 << page)
        index.records[receipt.operation_id] = dict(record, original_version=version, original_pages=seen)
        return seen == (1 << pages) - 1


def checkpoint_stopped_identities(agent, paths, scope, receipt, targets):
    """只核对原停止清单，过期后也只补物证，不重选目标、不重发动作。"""
    from .control_service import _request_agent_for_scope
    from .io import gateway_request_remaining_seconds

    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        record = index.records.get(receipt.operation_id) if index else None
        turn = int(record["checks"]) if record else 0
    cap = _STOP_PENDING_DETAIL_RECORDS
    pages = (len(targets) + cap - 1) // cap
    page = turn % pages
    start = page * cap
    owner = _request_agent_for_scope(agent, scope)
    states = set()
    check_history = record is None or not record.get("proof_only") or record.get("restored") or turn < pages
    for kind, *target in targets[start:start + cap]:
        if not gateway_request_remaining_seconds():
            states.add("unknown")
            break
        try:
            if kind == "runner":
                states.add(_checkpoint_stop_runner(owner, target, check_history=check_history))
            else:
                states.add(_checkpoint_missing_process(owner, receipt.stop_manifest, *target))
        except Exception:
            # 读不出原代、锁忙都保留原义务，不能阻止同页其他目标退出。
            states.add("unknown")
    if pages > 1 and not _original_pages_checked(index, receipt, targets, page, pages, states == {"original"}):
        states.add("unknown")
    return "observed" if "observed" in states else "unknown" if "unknown" in states else "original"


def _descendant_missing_proofs(owner, refs, acted_roots):
    selected_refs = sorted({(run_id, attempt, session_id) for root, run_id, attempt, session_id in refs
                            if root in acted_roots})
    return _missing_runner_proofs(owner, selected_refs)


# 函数用途: 复用四证核验的同代会话、物理槽和中断登记判据。
def _missing_runner_proofs(owner, selected_refs):
    pending = []
    inventory = {}
    for run_id, attempt_id, session_id in selected_refs:
        try:
            if run_id not in inventory:
                task = owner.subagents.load(run_id)
                sessions = _runner_sessions(task)
                inventory[run_id] = task, {(s.get("attempt_id", ""), s["session_id"]): s
                                           for s in sessions if s.get("run_id") == run_id}
            task, sessions = inventory[run_id]
            wanted = [session_id] if session_id else None
            if wanted is None:
                # 会话可能在冻结后、关权前发表。只认关闭原代的规范 CAS 所见集合，空集也须有凭据。
                receipt = ((task.attributes or {}).get("cancel_subagents") or {}).get("stop_receipt") or {}
                if (receipt.get("schema") == "runner-stop.v1" and receipt.get("run_id") == run_id
                        and receipt.get("attempt_id") == attempt_id):
                    wanted = receipt.get("runner_session_ids")
            exited = isinstance(wanted, list) and all(isinstance(sid, str) and sid
                and (session := sessions.get((attempt_id, sid))) is not None and _runner_has_exited(session)
                for sid in wanted)
            if (exited and not runner_attempt_occupies_slot(run_id, attempt_id)
                    and not is_interruptible_registered(f"subagent-runner-attempt:{run_id}:{attempt_id}")):
                continue
        except Exception:  # 原代丢失、读失败或历史被裁剪，都不能用当前代次补证。
            pass
        pending.append(("runner", run_id, ["physical_exit", "capacity_released"]))
    return pending


def _string_list(value: object) -> bool:
    return type(value) is list and all(type(item) is str and item for item in value)


def _valid_first_claim_witness(ref, started):
    if (type(ref) is not list or len(ref) != 7 or not _string_list(ref[:5])
            or type(ref[5]) not in (int, float) or not math.isfinite(ref[5]) or not 0 < started <= ref[5]):
        return False
    resources = ref[6]
    return (type(resources) is dict and set(resources) == {"run_id", "processes"}
            and _string_list([resources["run_id"]]) and _string_list(resources["processes"])
            and len(resources["processes"]) <= _STOP_MANIFEST_TARGET_LIMIT_RECORDS
            and resources["processes"] == sorted(set(resources["processes"])))


# acted_partial 记录执行时无法核实的其余效果；欠原代首次投递单独显式持久化。
_STOP_MANIFEST_KEYS = frozenset({"schema", "frozen_at", "complete", "thread_ids", "candidates", "acted",
                                 "acted_partial", "turn_claims", "runner_refs", "stop_attempts", "stop_requests", "fence_errors",
                                 "pending_database_fence", "stop_started_at", "pending_runner_freeze", "stop_request_generations",
                                 "stop_roots", "pending_first_delivery", "stop_processes", "pty_refs", "pty_acted", "pty_exited",
                                 "late_proof_window_seconds", "pending_queue_coverage", "pending_input_cleanup",
                                 "activated_first_claims", "pending_authority_close"})


# LLM: 冻结清单不参与输入摘要，读回时逐字段核类型与上限；坏清单按回执损坏拒绝，不能静默退化为“不限制”。
# 函数用途: 校验一份持久化的停止冻结清单。
def validate_stop_manifest(value: object) -> None:
    if type(value) is not dict or value.get("schema") != STOP_MANIFEST_SCHEMA:
        raise DataCorruptionError("gateway stop manifest is invalid")
    frozen_at = value.get("frozen_at")
    candidates = value.get("candidates")
    acted = value.get("acted")
    if (not set(value) <= _STOP_MANIFEST_KEYS or type(value.get("acted_partial", False)) is not bool
            or type(frozen_at) not in (int, float) or not math.isfinite(frozen_at) or frozen_at < 0
            or type(value.get("complete")) is not bool or not _string_list(value.get("thread_ids"))
            or type(candidates) is not dict or set(candidates) != set(STOP_TARGET_KINDS)
            or not all(_string_list(candidates[kind]) for kind in ("requests", "roots", "processes"))
            or type(candidates["turns"]) is not list
            or not all(type(pair) is list and len(pair) == 2 and _string_list(pair) for pair in candidates["turns"])
            or any(len(candidates[kind]) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS for kind in STOP_TARGET_KINDS)
            or (acted is not None and (type(acted) is not dict or set(acted) != set(STOP_TARGET_KINDS)
                                       or not all(_string_list(acted[kind]) for kind in STOP_TARGET_KINDS)))):
        raise DataCorruptionError("gateway stop manifest is invalid")

    claims = value.get("turn_claims", {})
    turns = {turn_id for _, turn_id in candidates["turns"]}
    if (type(claims) is not dict or not set(claims) <= turns
            or not all(_string_list(ref) and len(ref) == 4 for ref in claims.values())):
        raise DataCorruptionError("gateway stop claim references are invalid")

    errors = value.get("fence_errors", {})
    if (type(errors) is not dict or (errors and value["complete"])
            or not all(type(stage) is str and type(reason) is str and stage and reason for stage, reason in errors.items())):
        raise DataCorruptionError("gateway stop fence diagnostics are invalid")
    window = value.get("late_proof_window_seconds", 0)
    if type(window) is not int or window < 0:
        raise DataCorruptionError("gateway stop late proof window is invalid")
    started = value.get("stop_started_at", frozen_at)
    if type(started) not in (int, float) or not math.isfinite(started) or started < 0:
        raise DataCorruptionError("gateway stop deadline origin is invalid")
    if "pending_runner_freeze" in value and (value["pending_runner_freeze"] is not True or not started):
        raise DataCorruptionError("gateway pending runner freeze is invalid")
    if "pending_queue_coverage" in value:
        queue = value["pending_queue_coverage"]
        base = {"generation", "frontiers", "names"}
        if (not started or type(queue) is not dict
                or set(queue) not in (base, base | {"cold"}, base | {"cold", "source_peers"},
                                      base | {"unverified_names"})
                or queue.get("cold", True) is not True
                or not _string_list([queue["generation"]]) or type(queue["frontiers"]) is not list
                or not 1 <= len(queue["frontiers"]) <= 4
                or not all(type(counter) is int and counter >= 0 for counter in queue["frontiers"])
                or not _string_list(queue["names"]) or len(queue["names"]) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS):
            raise DataCorruptionError("gateway pending queue coverage is invalid")
        for field in ("unverified_names", "source_peers"):
            if field not in queue:
                continue
            names = queue[field]
            if (not _string_list(names) or not 0 < len(names) <= len(queue["names"])
                    or len(set(names)) != len(names) or not set(names) <= set(queue["names"])):
                raise DataCorruptionError("gateway pending queue peer exclusions are invalid")
    if "pending_input_cleanup" in value:
        inputs = value["pending_input_cleanup"]
        if (not started or "stop_attempts" not in value or type(inputs) is not list
                or not 0 < len(inputs) <= _STOP_MANIFEST_TARGET_LIMIT_RECORDS
                or not all(_string_list(ref) and len(ref) == 3 and ref[0] in candidates["roots"]
                           and ref[1] in value["thread_ids"] for ref in inputs)):
            raise DataCorruptionError("gateway pending input cleanup is invalid")
    waiting = value.get("pending_database_fence")
    if waiting is not None:
        if (type(waiting) is not dict or set(waiting) != {"inventory_complete", "roots"}
                or type(waiting["inventory_complete"]) is not bool or value["complete"] or frozen_at != 0
                or not started or not errors.get("database_publish") or type(waiting["roots"]) is not list
                or not 0 < len(waiting["roots"]) <= 2 * _STOP_MANIFEST_TARGET_LIMIT_RECORDS
                or any(type(row) is not list or len(row) != 3 or type(row[0]) is not str
                       or (row[0] and row[0] not in value["thread_ids"]) or not _string_list(row[1:])
                       for row in waiting["roots"])):
            raise DataCorruptionError("gateway pending database fence is invalid")
    if "stop_request_generations" in value:
        generations = value["stop_request_generations"]
        if (type(generations) is not dict or set(generations) != set(candidates["requests"])
                or any(row is not None and not _valid_request_generation(row) for row in generations.values())):
            raise DataCorruptionError("gateway stop request generation is invalid")
    if (type(value.get("pending_first_delivery", False)) is not bool or not _string_list(value.get("stop_roots", []))
            or not set(value.get("stop_roots", ())).issubset(candidates["roots"])):
        raise DataCorruptionError("gateway stop delivery targets are invalid")
    if ("stop_processes" in value and (not _string_list(value["stop_processes"])
            or not set(value["stop_processes"]).issubset(candidates["processes"]))):
        raise DataCorruptionError("gateway stop managed sessions are invalid")
    requests = value.get("stop_requests", [])
    if (not _string_list(requests) or not set(requests).issubset(candidates["requests"])
            or any(Path(request).name != request or request in {".", ".."} for request in requests)):
        raise DataCorruptionError("gateway stop request fence is invalid")
    activations = value.get("activated_first_claims", {})
    if "activated_first_claims" in value:
        generations = value.get("stop_request_generations", {})
        if (value["thread_ids"] or not requests or type(activations) is not dict or not activations
                or not activations.keys() <= set(requests)
                or any(not _valid_first_claim_witness(ref, started)
                       or not _first_claim_matches_unbound_generation(generations.get(key), ref[1])
                       for key, ref in activations.items())):
            raise DataCorruptionError("gateway stop first live claim is invalid")
    if {"pty_refs", "pty_acted", "pty_exited"} & value.keys():
        from ..tooling.pty_sessions import valid_stop_ref

        def selected_pty(ref):
            scope = ref["scope"]
            claim = activations.get(scope["root_task_id"])
            return (scope["thread_id"] in value["thread_ids"] or claim is not None
                    and (scope["thread_id"], scope["run_id"], scope["attempt_id"]) ==
                    (claim[0], claim[6]["run_id"], claim[4]))

        refs = value.get("pty_refs")
        if (type(refs) is not list or len(refs) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS
                or not all(valid_stop_ref(ref) and selected_pty(ref) for ref in refs)):
            raise DataCorruptionError("gateway stop PTY identities are invalid")
        ids = {ref["session_id"] for ref in refs}
        sent, exited = value.get("pty_acted", []), value.get("pty_exited", [])
        if (len(ids) != len(refs) or not _string_list(sent) or not _string_list(exited)
                or not set(exited) <= set(sent) <= ids or len(sent) != len(set(sent)) or len(exited) != len(set(exited))):
            raise DataCorruptionError("gateway stop PTY proofs are invalid")
    attempts = value.get("stop_attempts", [])
    if (type(attempts) is not list or len(attempts) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS
            or any(not _string_list(row) or len(row) != 3 or row[0] not in value["thread_ids"] for row in attempts)):
        raise DataCorruptionError("gateway stop attempts are invalid")
    refs = value.get("runner_refs", [])
    roots = set(candidates["roots"]) | set(candidates["requests"]) | {ref[1] for ref in claims.values()}
    if (type(refs) is not list
            or any(type(ref) is not list or len(ref) != 4 or not all(type(x) is str for x in ref)
                   or ref[0] not in roots or not ref[1] or not (ref[2] or ref[3]) for ref in refs)
            or len({tuple(ref) for ref in refs}) != len(refs)
            or len({tuple(ref[1:]) for ref in refs}) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS):
        raise DataCorruptionError("gateway stop runner references are invalid")
    if "pending_authority_close" in value:
        closes = value["pending_authority_close"]
        if (not started or type(closes) is not list or not 0 < len(closes) <= _STOP_MANIFEST_TARGET_LIMIT_RECORDS
                or not all(_valid_authority_close_entry(value, entry) for entry in closes)
                or len({entry["target"] for entry in closes}) != len(closes)):
            raise DataCorruptionError("gateway pending authority close is invalid")


def evidence_stop_targets(agent: object, paths, scope, manifest: dict) -> dict[str, list[str]]:
    """恢复中断的首送时只补记实际选中的目标。同一会话的其它候选即使已结束也不能充当停止回执。"""
    from .control_service import _request_agent_for_scope
    selected = frozen_stop_delivery_targets(manifest)
    generations = _manifest_request_generations(manifest)
    requests = [request_id for request_id in selected["requests"]
                if _terminal_for_generation(paths, request_id, generations) or _cancel_marked(paths, request_id, generations)]
    roots: list[str] = []
    if selected["roots"]:
        try:
            store = _request_agent_for_scope(agent, scope).conversation_store
            for task_id in selected["roots"]:
                link, error = store.tasks.load_report(task_id)
                if error is None and (link is None or link.status != "active"):
                    roots.append(task_id)
        except Exception:  # noqa: BLE001 - 读不出的候选不计入，由重跑或期限收口
            roots = []
    stopped_roots = set(roots)
    turns = [turn for turn, ref in manifest.get("turn_claims", {}).items() if ref[1] in stopped_roots]
    processes = []
    if selected["processes"]:
        owner = _request_agent_for_scope(agent, scope)
        for session_id in selected["processes"]:
            record, _ = _frozen_process_record(owner, manifest, session_id)
            if record and record.get("stop_requested") is True:
                processes.append(session_id)
    return {"requests": requests, "roots": roots, "turns": turns, "processes": processes}


def _frozen_process_record(owner, manifest, session_id):
    from ..tooling.process_session_records import MANAGED_PROCESS_SESSION_SCHEMAS
    from ..tooling.process_session_store import ProcessSessionStore, process_session_store_root

    home = str(owner.home_paths.owner_home_dir)
    report = ProcessSessionStore(process_session_store_root(home, home)).load(session_id)
    record = report.record
    scope = record.get("execution_scope") or {}
    if (not report.load_error and record.get("schema") in MANAGED_PROCESS_SESSION_SCHEMAS
            and record.get("session_id") == session_id and scope.get("owner_home") == home
            and scope.get("thread_id") in manifest["thread_ids"] and scope.get("run_id")):
        return record, None
    return None, report.load_error


def _record_payload(path: Path) -> dict | None:
    from .io import gateway_record_exists, read_json_snapshot

    if not gateway_record_exists(path):
        return None
    report = read_json_snapshot(path, context="gateway.stop_convergence.request")
    return report.payload if report.load_error is None and isinstance(report.payload, dict) else {}


def _terminal_for_generation(paths, request_id, generations):
    from .owner_retention import gateway_terminal_exists
    from .response_renderer import read_gateway_terminal_envelope_report

    if not gateway_terminal_exists(paths, f"{request_id}.json"):
        return False
    if generations is None:
        return True
    report = read_gateway_terminal_envelope_report(paths.terminal / f"{request_id}.json", request_id=request_id,
                                                  include_sealed=True)
    return (not report.load_error and bool(report.payload)
            and _request_generation_matches(generations, request_id, report.payload))


def frozen_stop_delivery_targets(manifest):
    candidates = manifest["candidates"]
    claims = manifest.get("turn_claims", {})
    return {"requests": manifest.get("stop_requests", candidates["requests"]),
            "roots": sorted(set(manifest.get("stop_roots", candidates["roots"])) | {ref[1] for ref in claims.values()}),
            "turns": [turn for _, turn in candidates["turns"]],
            "processes": manifest.get("stop_processes", candidates["processes"])}


def missing_stop_deliveries(manifest, acted):
    return {kind: sorted(set(ids) - set(acted.get(kind, ())))
            for kind, ids in frozen_stop_delivery_targets(manifest).items()}


def _request_delivery_state(paths, generations, request_id):
    from ..concurrency.interrupt import is_interruptible_registered
    from ..conversation.control_commands import conversation_request_interrupt_name
    from .request_errors import ConversationPersistenceError

    expected = generations.get(request_id)
    if expected is None:
        return "original_generation_unproven"
    reason = "original_generation_unavailable"
    for folder in (paths.processing, paths.inbox):
        payload = _record_payload(folder / f"{request_id}.json")
        if payload is None:
            continue
        if payload.get("id") != request_id:
            reason = "original_record_unreadable"
            break
        try:
            current = _request_generation(payload, request_id)
        except (ConversationPersistenceError, DataCorruptionError):
            reason = "original_record_unreadable"
            break
        if not _same_request_generation(expected, current, payload):
            return "original_generation_changed"
        return "acted" if payload.get("cancel_requested") is True else "selected"
    if _terminal_for_generation(paths, request_id, generations):
        return "acted"
    # 同名执行体只能为已冻结的有效认领争取有限核验时间，不能证明它是原代，更不能据此中断。
    if expected[0] and expected[1] > 0 and is_interruptible_registered(conversation_request_interrupt_name(request_id)):
        return "awaiting_original"
    return reason


def _cancelled_root_before_takeover(repo, paths, scope, manifest, root, row):
    """同一前台主任务已由独立新回合接管时，仅读取原停止的取消证据，绝不给新代执行权。"""
    from ..runtime_db.repository import BACKGROUND_INVOCATION_SOURCES, attempt_row_invocation_source
    from .control_operation_service import gateway_control_operation_id
    from .control_service import _stop_request_thread_id
    from .request_binding import gateway_runtime_authority
    from .response_renderer import read_gateway_terminal_envelope_report

    generations = manifest.get("stop_request_generations") or {}
    expected = generations.get(root)
    if (not row or not expected or not expected[0] or not expected[2]
            or root not in manifest.get("stop_requests", ()) or root not in manifest.get("stop_roots", ())
            or not scope.metadata.get("message_id")):
        return None
    run, attempt_id = expected[2:]
    if row["agent_run_id"] != run or row["current_attempt_id"] == attempt_id:
        return None
    original = repo.get_attempt(attempt_id)
    successor = repo.get_attempt(row["current_attempt_id"])
    source = attempt_row_invocation_source(successor)
    if (not original or original["agent_run_id"] != run or original["status"] != "cancelled"
            or not original["ended_at"] or not source or source in BACKGROUND_INVOCATION_SOURCES
            or successor["agent_run_id"] != run or successor["attempt_generation"] <= original["attempt_generation"]):
        return None
    report = read_gateway_terminal_envelope_report(paths.terminal / f"{root}.json", request_id=root, include_sealed=True)
    payload = report.payload
    if (report.load_error or report.durability_pending or not payload or payload.get("cancel_requested") is not True
            or payload["terminal_response"].get("status") != "interrupted"
            or payload.get("tool_stop_fence") != gateway_control_operation_id(scope)
            or not _request_generation_matches(generations, root, payload)
            or gateway_runtime_authority(payload, root).get("task_id") != root
            or [_stop_request_thread_id(payload), run, attempt_id] not in manifest.get("stop_attempts", ())):
        return None
    return run, attempt_id


def outstanding_stop_scope(agent, paths, scope, manifest, acted):
    """仍欠首送的原代走原取消入口，最终写入在原回合/任务锁内再验身份。"""
    missing = missing_stop_deliveries(manifest, acted)
    generations = _manifest_request_generations(manifest)
    states = {key: _request_delivery_state(paths, generations, key) for key in missing["requests"]
              if generations is not None}
    requests = [key for key, state in states.items() if state == "selected"]
    claims = manifest.get("turn_claims", {})
    turns = set(missing["turns"]) & claims.keys()
    attempts = {tuple(row[1:]) for row in manifest.get("stop_attempts", ())}
    attempts.update(tuple(claims[turn][2:]) for turn in turns)
    attempts_by_run: dict[str, set[str]] = {}
    for run_id, att_id in attempts:
        if run_id and att_id:
            attempts_by_run.setdefault(str(run_id), set()).add(str(att_id))
    roots, processes, settled_roots = [], [], []
    unavailable = {}
    waiting = False
    if missing["roots"] or missing["processes"]:
        from .control_service import _request_agent_for_scope

        owner = _request_agent_for_scope(agent, scope)
        repo = getattr(getattr(owner, "subagents", None), "runtime_db", None)
        for root in missing["roots"]:
            if attempts and repo is None:
                waiting = True
                continue
            try:
                row = repo.main_agent_run_for_task(root) if attempts else None
                if ((root in acted["requests"] or states.get(root) == "acted")
                        and _cancelled_root_before_takeover(repo, paths, scope, manifest, root, row)):
                    settled_roots.append(root)
                    continue
            except (OSError, sqlite3.Error, RecoverableRuntimeError) as exc:
                # 此根的数据库暂不可核。兄弟照常投递，同一冻结窗内只重验原代。
                waiting = True
                logger.debug("GATEWAY_STOP_ROOT_PROOF_UNAVAILABLE %s", getattr(exc, "sqlite_errorname", None)
                             or type(exc).__name__, exc_info=True)
                continue
            if row and (
                (row["agent_run_id"], row["current_attempt_id"]) in attempts
                or _is_background_continuation_attempt(
                    repo,
                    str(row["agent_run_id"] or ""),
                    attempts_by_run.get(str(row["agent_run_id"] or ""), ()),
                    str(row["current_attempt_id"] or ""),
                )
            ):
                roots.append(root)
            else:
                unavailable["root_delivery"] = "original_identity_unavailable"
        for session_id in missing["processes"]:
            record, error = _frozen_process_record(owner, manifest, session_id)
            if record:
                processes.append(session_id)
            elif error and error.get("category") != "data_corruption":
                # 权威存储暂时读不出时不碰进程；同一冻结窗内重读，与无原件分开。
                waiting = True
                logger.debug("GATEWAY_STOP_PROCESS_PROOF_UNAVAILABLE %s", error)
            else:
                unavailable["process_delivery"] = "original_identity_unavailable"
    if set(missing["turns"]) - turns:
        unavailable["turn_delivery"] = "original_identity_unavailable"
    selected = {"requests": requests, "roots": roots, "processes": processes,
                "turns": [pair for pair in manifest["candidates"]["turns"] if pair[1] in turns]}
    return {**manifest, "candidates": selected, "_delivery_root_attempts": attempts, "_request_delivery_states": states,
            "_settled_roots": settled_roots, "_unavailable_deliveries": unavailable, "_awaiting_delivery_source": waiting}


def classify_missing_stop_deliveries(agent, paths, scope, manifest, acted):
    """按原身份区分可投、有限等待和永久不可核验；待核验身份不进入副作用目标。"""
    delivery = outstanding_stop_scope(agent, paths, scope, manifest, acted)
    for stage, reason in delivery["_unavailable_deliveries"].items():
        manifest = _with_delivery_failure(manifest, stage, reason)
    states = delivery["_request_delivery_states"]
    for state in states.values():
        if state not in {"selected", "acted", "awaiting_original"}:
            manifest = _with_delivery_failure(manifest, "request_delivery", state)
    # 请求可能在上一拍读取 acted 后正式结清，只接收原代已取消或已提交终态的回执。
    settled = [key for key, state in states.items() if state == "acted"]
    if settled or delivery["_settled_roots"]:
        manifest = {**manifest, "acted": merge_acted(acted, {"requests": settled, "roots": delivery["_settled_roots"]})}
    deliverable = any(delivery["candidates"].values()) or stop_ptys_await_delivery(manifest)
    return manifest, deliverable, delivery["_awaiting_delivery_source"] or "awaiting_original" in states.values()


def _freeze_first_claim_resources(owner, request_id, thread, binding, manifest):
    from ..tooling.process_scope import ProcessExecutionScope
    from ..tooling.pty_sessions import pty_session_registry
    from .background_resource_report import background_store_root, list_running_background_processes

    home = str(Path(owner.home_paths.owner_home_dir).resolve())
    process_scope = ProcessExecutionScope(home, thread, request_id, binding["run_id"], binding["attempt_id"])
    processes, refs = [], []
    try:
        running, errors = list_running_background_processes(background_store_root(home, home))
        processes = sorted({row["session_id"] for row in running if row["session_id"] and (
            row["thread_id"], row["root_task_id"], row["run_id"], row["attempt_id"],
        ) == (thread, request_id, binding["run_id"], binding["attempt_id"])})
        if errors or len(processes) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
            manifest = _with_delivery_failure(manifest, "first_claim_processes",
                                              "inventory_unreadable" if errors else "target_limit")
    except (OSError, RuntimeError, TypeError, ValueError):
        manifest = _with_delivery_failure(manifest, "first_claim_processes", "inventory_unreadable")
    try:
        refs = pty_session_registry.freeze_stop_refs([process_scope])
    except (OSError, RuntimeError, TypeError, ValueError):
        manifest = _with_delivery_failure(manifest, "first_claim_ptys", "inventory_unreadable")
    remaining = _STOP_MANIFEST_TARGET_LIMIT_RECORDS - len(manifest.get("pty_refs", ()))
    if len(refs) > remaining:
        manifest = _with_delivery_failure(manifest, "first_claim_ptys", "target_limit")
    return manifest, {"run_id": binding["run_id"], "processes": processes[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS]}, refs[:remaining]


def deliver_late_first_claims(agent, paths, scope, manifest, stop_id, acted, *, persist):
    """仅点投首次受理时已入队的原请求，不把后绑定的会话加入停止范围。"""
    from ..common.fast_dataclass import fast_replace
    from .control_operation_service import _first_stop_wait_seconds, _hold_stop_pty_refs
    from .control_service import (
        _GatewayRequestRecord,
        _request_agent_for_scope,
        _stop_live_window_request,
        _stop_queue_scope_matches,
        _stop_request_thread_id,
    )
    from .execution_control import bind_execution_scope
    from .execution_target import read_gateway_execution_target
    from .input_delivery_service import read_gateway_input_receipt
    from .recovery import _same_gateway_request_identity
    from .recovery_pending_index import projection_key
    from .request_binding import gateway_runtime_authority
    from .request_errors import ConversationPersistenceError

    outcome, partial = None, False
    if manifest["thread_ids"] or "stop_requests" not in manifest:
        return manifest, acted, outcome, partial
    generations = manifest.get("stop_request_generations", {})
    for request_id in missing_stop_deliveries(manifest, acted)["requests"]:
        generation = generations.get(request_id)
        if not generation or not _first_claim_matches_unbound_generation(generation, generation[0]):
            continue
        try:
            path = paths.processing / f"{projection_key(request_id)}.json"
            payload = _record_payload(path)
            if (not payload or payload.get("id") != request_id or not _is_first_request_claim(payload)
                    or not _first_claim_matches_unbound_generation(generation, payload["execution_attempt_id"])
                    or _stop_queue_scope_matches(payload, scope) is not True):
                continue
            receipt = read_gateway_input_receipt(paths, request_id, snapshot_only=True)
            if (receipt is None or _stop_queue_scope_matches(receipt.prepared_request, scope) is not True
                    or not _same_gateway_request_identity(receipt.prepared_request, payload, request_id=request_id)):
                continue
            owner = _request_agent_for_scope(agent, scope)
            thread = _stop_request_thread_id(payload)
            if not thread:
                continue
            target = read_gateway_execution_target(paths, owner.conversation_store, thread, blocking=False)
            binding = gateway_runtime_authority(payload, request_id)
            if (target is None or target.kind != "request" or target.turn_id != request_id
                    or target.execution_attempt_id != payload["execution_attempt_id"]
                    or not binding or binding != target.runtime_authority or binding["task_id"] != request_id):
                continue
            local = bind_execution_scope(fast_replace(scope, metadata={
                **scope.metadata, "target_thread_ids": (thread,), "selected_stop_thread_id": thread,
            }), target)
            if local is None:
                continue
            root = (thread, binding["agent_run_id"], binding["attempt_id"])
            ref = [thread, target.execution_attempt_id, target.claim_id, *root[1:]]
            previous = manifest.get("activated_first_claims", {}).get(request_id)
            if (not _string_list(ref) or previous is not None
                    and (previous[:5] != ref or previous[6]["run_id"] != binding["run_id"])):
                continue
            selected = {kind: [] for kind in STOP_TARGET_KINDS}
            selected["requests"] = [request_id]
            local_manifest = {**manifest, "candidates": selected, "thread_ids": [thread],
                              "stop_attempts": [list(root)], "fence_errors": dict(manifest.get("fence_errors", {})),
                              "stop_request_generations": {request_id: [ref[1], 1, ref[3], ref[4]]}}
            if previous is None:
                roots = set()
                with try_frozen_stop_request(paths, request_id):
                    _publish_request_fence(paths, local, local_manifest, stop_id, request_id, roots)
                if roots != {root} or not owner.subagents.runtime_db.publish_thread_stop(
                        [root], stop_id, deadline=time.monotonic() + _first_stop_wait_seconds(STOP_FIRST_CONVERGENCE_WAIT_SECONDS)):
                    continue
                fenced_at = time.time()
                updated, resources, ptys = _freeze_first_claim_resources(owner, request_id, thread, binding, manifest)
                updated = {**updated, "pending_runner_freeze": True, "activated_first_claims": {
                    **manifest.get("activated_first_claims", {}), request_id: [*ref, fenced_at, resources],
                }, "pty_refs": [*manifest.get("pty_refs", ()), *ptys]}
                persist(updated)
                manifest = updated
                if ptys:
                    _hold_stop_pty_refs(paths, stop_id, manifest)
                    manifest = observe_stop_ptys(agent, scope, manifest, operation_id=stop_id)
                manifest = refresh_stop_runner_freeze(agent, scope, manifest)
            local_manifest["activated_first_claims"] = manifest["activated_first_claims"]

            def checkpoint_close(targets):
                persist(merge_stop_input_cleanup(manifest, targets))

            with stop_targets_scope(local_manifest, stop_id=stop_id, checkpoint_close=checkpoint_close) as targets:
                try:
                    result = _stop_live_window_request(agent, paths, _GatewayRequestRecord(path, payload), local)
                finally:
                    manifest = merge_stop_input_cleanup(manifest, targets)
            acted = merge_acted(acted, acted_lists(targets))
            partial = partial or targets.partial or bool(result.error_code and not (result.details or {}).get(STOP_REDO_PENDING_DETAIL))
            outcome = result.to_dict()
        except (OSError, sqlite3.Error, RecoverableRuntimeError, ConversationPersistenceError, DataCorruptionError, ValueError):
            # 原传输、claim 或库暂不可核时保留本次原首送义务，仍不触碰继任。
            continue
    return manifest, acted, outcome, partial


def _cancel_marked(paths, request_id: str, generations=None) -> bool:
    for folder in (paths.processing, paths.inbox):
        payload = _record_payload(folder / f"{request_id}.json")
        if payload is not None:
            return payload.get("cancel_requested") is True and _request_generation_matches(generations, request_id, payload)
    return False


def _verified_stop_attempt_ids(repo, attempts_by_run: dict[str, set[str]], task_id: str) -> tuple[str, ...]:
    if repo is None or not attempts_by_run or not task_id:
        return ()
    row = repo.main_agent_run_for_task(task_id)
    if not row:
        return ()
    run_id = str(row["agent_run_id"] or "")
    allowed_attempts = attempts_by_run.get(run_id)
    if not allowed_attempts:
        return ()
    attempt_id = str(row["current_attempt_id"] or "")
    if attempt_id in allowed_attempts:
        return (attempt_id,)
    if _is_background_continuation_attempt(repo, run_id, allowed_attempts, attempt_id):
        return (attempt_id, *sorted(allowed_attempts))
    return ()


# LLM: 同 ID 重试与车道只对 acted 里仍在处理、且原记录/原代次仍与冻结时一致的目标重发中断名；不写任何新停止意图。
#   acted["roots"] 绝不向裸 task_id 重发 conversation_request_interrupt_name，只按精确 claim_id 与冻结 attempt_id
#   发中断；acted["requests"] 在非阻塞请求过渡锁与原代校验双重保护下才向仍在 processing 的纯前台请求重发。
# 函数用途: 幂等补发冻结目标的进程内中断信号。
def redeliver_stop_interrupts(paths, manifest: dict, *, agent: object = None, scope: object = None) -> None:
    from ..common.cancellation import conversation_request_attempt_interrupt_name
    from ..concurrency.interrupt import interrupt_by_name
    from ..conversation.control_commands import conversation_request_interrupt_name
    from ..conversation.run_claim import conversation_claim_interrupt_name
    from .io import try_gateway_turn_transition

    claims = manifest.get("turn_claims", {})
    activated = manifest.get("activated_first_claims", {})
    generations = _manifest_request_generations(manifest)
    acted = manifest.get("acted") or {}
    acted_roots = set(acted.get("roots", ()))
    attempts_by_run: dict[str, set[str]] = {}
    claims_by_root: dict[str, list[str]] = {}
    for row in manifest.get("stop_attempts", ()):
        if len(row) == 3 and row[1] and row[2]:
            attempts_by_run.setdefault(str(row[1]), set()).add(str(row[2]))
    for claim_ref in claims.values():
        if len(claim_ref) >= 4 and claim_ref[2] and claim_ref[3]:
            attempts_by_run.setdefault(str(claim_ref[2]), set()).add(str(claim_ref[3]))
        if len(claim_ref) >= 2 and claim_ref[0] and claim_ref[1]:
            claims_by_root.setdefault(str(claim_ref[1]), []).append(str(claim_ref[0]))
    for request_id, ref in activated.items():
        attempts_by_run.setdefault(ref[3], set()).add(ref[4])
        claims_by_root.setdefault(request_id, []).append(ref[2])

    owner = None
    if agent is not None:
        if scope is not None:
            from .control_service import _request_agent_for_scope

            owner = _request_agent_for_scope(agent, scope)
        else:
            owner = agent
    repo = getattr(getattr(owner, "subagents", None), "runtime_db", None)

    for turn_id in acted.get("turns", ()):
        claim_ref = claims.get(turn_id)
        if not claim_ref:
            continue
        interrupt_by_name(conversation_claim_interrupt_name(claim_ref[0]))
        if len(claim_ref) >= 4:
            for aid in _verified_stop_attempt_ids(repo, {str(claim_ref[2]): {str(claim_ref[3])}}, str(claim_ref[1])):
                if attempt_name := conversation_request_attempt_interrupt_name(claim_ref[1], aid):
                    interrupt_by_name(attempt_name)
    for request_id in acted.get("requests", ()):
        if request_id in claims_by_root:
            for claim_id in claims_by_root[request_id]:
                interrupt_by_name(conversation_claim_interrupt_name(claim_id))
            for aid in _verified_stop_attempt_ids(repo, attempts_by_run, request_id):
                if attempt_name := conversation_request_attempt_interrupt_name(request_id, aid):
                    interrupt_by_name(attempt_name)
            continue
        with try_gateway_turn_transition(paths, request_id) as acquired:
            if not acquired:
                continue
            payload = _record_payload(paths.processing / f"{request_id}.json")
            if not (payload and payload.get("cancel_requested") is True
                    and _request_generation_matches(generations, request_id, payload)):
                continue
            verified_for_bare: frozenset[str] | None = None
            bare_attempt_prefix = ""
            if repo is not None and attempts_by_run:
                from ..runtime_db.repository import BACKGROUND_INVOCATION_SOURCES
                from .request_binding import gateway_runtime_authority

                payload_binding = gateway_runtime_authority(payload, request_id)
                target_task_id = str((payload_binding or {}).get("task_id") or request_id)
                target_run_id = str((payload_binding or {}).get("agent_run_id") or "")
                if request_id in acted_roots or (target_run_id and target_run_id in attempts_by_run):
                    verified = _verified_stop_attempt_ids(repo, attempts_by_run, target_task_id)
                    if not verified:
                        continue
                    verified_for_bare = frozenset(str(aid) for aid in verified if str(aid))
                    bare_attempt_prefix = f"conversation-request-attempt:{target_task_id}:"
                    for aid in verified:
                        if attempt_name := conversation_request_attempt_interrupt_name(target_task_id, aid):
                            interrupt_by_name(attempt_name)
                    if callable(getattr(repo, "attempt_invocation_source", None)):
                        current_source = str(repo.attempt_invocation_source(verified[0]) or "")
                    elif callable(getattr(repo, "get_attempt", None)):
                        from ..runtime_db.repository import attempt_row_invocation_source

                        current_source = attempt_row_invocation_source(repo.get_attempt(verified[0]))
                    else:
                        current_source = ""
                    if current_source in BACKGROUND_INVOCATION_SOURCES:
                        continue
            interrupt_by_name(
                conversation_request_interrupt_name(request_id),
                expected_identities=verified_for_bare,
                exclude_background=True,
                attempt_name_prefix=bare_attempt_prefix,
            )
    for root_id in acted.get("roots", ()):
        inbox_payload = _record_payload(paths.inbox / f"{root_id}.json")
        if inbox_payload is not None and not _request_generation_matches(generations, root_id, inbox_payload):
            continue
        verified_attempts = _verified_stop_attempt_ids(repo, attempts_by_run, root_id)
        if not verified_attempts:
            continue
        for claim_id in claims_by_root.get(root_id, ()):
            interrupt_by_name(conversation_claim_interrupt_name(claim_id))
        for aid in verified_attempts:
            if attempt_name := conversation_request_attempt_interrupt_name(root_id, aid):
                interrupt_by_name(attempt_name)


# LLM: 无路由的排队请求被停止时只在 inbox 写停止标记，原本要等分发车道下一次尝试领取才发表终态（车道满载时可能很久）。
#   停止方对冻结清单里自己已标记、仍在 inbox 的请求，在原 T 内用领取路径同一 settle_pending_stop_locked 发表排队终态；
#   幂等，已领取、已有终态或标记不全的由该函数自身拒绝。拿不到 T（期限到）就留给领取路径或下一次推进。
# 函数用途: 把已受理停止的排队目标推进到排队终态。
def settle_marked_queued_stops(agent: object, paths, scope, manifest: dict) -> None:
    from .control_service import _request_agent_for_scope
    from .io import gateway_record_exists, try_gateway_turn_transition
    from .logging import _report_gateway_side_effect_error
    from .queue_service import QueuedStopCleanupPending, settle_pending_stop_locked

    for request_id in (manifest.get("acted") or {}).get("requests", ()):
        path = paths.inbox / f"{request_id}.json"
        if not gateway_record_exists(path):
            continue
        try:
            with try_gateway_turn_transition(paths, request_id) as acquired:
                if not acquired:
                    continue
                payload = _record_payload(path)
                if (not payload or payload.get("cancel_requested") is not True
                        or not _request_generation_matches(_manifest_request_generations(manifest), request_id, payload)):
                    continue
                store = (_request_agent_for_scope(agent, scope).conversation_store
                         if payload.get("conversation_claim") is not None else None)
                if settle_pending_stop_locked(paths, path, payload, conversation_store=store):
                    count_stop_outcome("queued_settled")
        except BlockingIOError:  # 包括 GatewayLockDeadlineExpired；余项保留供下一拍继续。
            return
        except QueuedStopCleanupPending:
            count_stop_outcome("queued_cleanup_pending")
        except Exception as exc:  # noqa: BLE001 - 发表失败不影响回执，退出证明如实保持未成立
            _report_gateway_side_effect_error("settle_queued_stop", request_id, exc)


def whole_stop_proofs(manifest, known_proofs):
    """有漏读或截断的原清单不能证明全范围；已知目标的 acted 和逐项缺证仍保留。"""
    return (known_proofs if manifest["complete"] and not manifest.get("pending_queue_coverage")
            else dict.fromkeys(STOP_PROOF_NAMES, False))


# LLM: 四项证明只读耐久事实与本进程登记：请求看终态、processing/inbox 记录与中断名；根任务看任务链接、RuntimeDB 执行锁、受管后台
#   进程登记与本进程资源清理结果；后台回合看线程认领与中断名；进程看登记表是否仍在运行。读不出的一律按未证明。
# 函数用途: 对冻结清单里实际停止的目标逐项给出四项退出证明。
def evaluate_stop_proofs(agent: object, paths, scope, manifest: dict) -> dict:
    acted = manifest.get("acted") or {kind: [] for kind in STOP_TARGET_KINDS}
    pending: list[tuple[str, str, list[str]]] = []
    observed = observe_stop_ptys(agent, scope, manifest)
    sent, exited = set(observed.get("pty_acted", ())), set(observed.get("pty_exited", ()))
    for ref in observed.get("pty_refs", ()):
        sid = ref["session_id"]
        if sid not in exited:
            pending.append(("pty", sid, list(STOP_PROOF_NAMES[1:]) if sid in sent else list(STOP_PROOF_NAMES)))
    if "pty_refs" not in manifest and manifest.get("candidates", {}).get("processes") and "stop_requests" in manifest:
        pending.append(("manifest", "pty_refs", ["physical_exit", "capacity_released"]))
    generations = _manifest_request_generations(manifest)
    if ("stop_requests" in manifest or manifest.get("acted") is None or manifest.get("pending_first_delivery")
            or manifest.get("acted_partial") or {"request_generation", "request_delivery"} & manifest.get("fence_errors", {}).keys()):
        labels = {"requests": "request", "roots": "root", "turns": "turn", "processes": "process"}
        for kind, ids in missing_stop_deliveries(manifest, acted).items():
            pending.extend((labels[kind], target, list(STOP_PROOF_NAMES)) for target in ids)
    # 原因取自本次四证判定实际读到的资源；仅随原有的有界明细返回。
    causes = {}
    for request_id in acted["requests"]:
        observed_reasons = []
        missing = request_missing_proofs(paths, request_id, generations, reasons=observed_reasons)
        if missing:
            pending.append(("request", request_id, missing))
            if observed_reasons and len(pending) <= _STOP_PENDING_DETAIL_RECORDS:
                causes["request", request_id] = observed_reasons
    if acted["roots"] or acted["turns"] or acted["processes"] or manifest.get("activated_first_claims"):
        pending.extend(_owner_missing_proofs(agent, paths, scope, manifest, acted, causes))
    roots = _acted_runner_roots(manifest, acted)
    if (manifest.get("pending_runner_freeze") or
            roots and ("runner_refs" not in manifest or "runner_freeze" in manifest.get("fence_errors", {}))):
        # 旧在途回执没有冻结子代身份，重启后的当前树不能用来证明旧树已退出。
        pending.append(("manifest", "runner_refs", ["physical_exit", "capacity_released"]))
    elif roots and manifest.get("runner_refs"):
        from .control_service import _request_agent_for_scope

        try:
            owner = _request_agent_for_scope(agent, scope)
            pending.extend(_descendant_missing_proofs(owner, manifest["runner_refs"], roots))
        except Exception:
            pending.append(("manifest", "runner_refs", ["physical_exit", "capacity_released"]))
    if manifest.get("pending_database_fence"):
        pending.append(("manifest", "database_fence", ["physical_exit", "capacity_released"]))
    if manifest.get("pending_queue_coverage"):
        pending.append(("manifest", "queue_coverage", list(STOP_PROOF_NAMES)))
    for task_id, _, _ in manifest.get("pending_input_cleanup", ()):
        pending.append(("root", task_id, ["terminal_committed", "capacity_released"]))
    for entry in manifest.get("pending_authority_close", ()):
        pending.append(("root" if entry["mode"] == "promoted" else "request", entry["target"],
                        ["physical_exit", "terminal_committed", "capacity_released"]))
    proofs = {name: all(name not in missing for _kind, _id, missing in pending) for name in STOP_PROOF_NAMES}
    details = []
    for kind, target_id, missing in pending[:_STOP_PENDING_DETAIL_RECORDS]:
        detail = {"kind": kind, "id": target_id, "missing": missing}
        if reasons := causes.get((kind, target_id)):
            detail["reasons"] = reasons
        details.append(detail)
    # converged 表示已知目标无需再等；这让不完整清单及时收为未确认，不能由它签发全范围四证。
    return {"converged": not pending, "proofs": whole_stop_proofs(manifest, proofs),
            "pending_count": len(pending), "pending": details}


# LLM: 核证本身失败（期限后的车道、GET 的只读投影）时用：已停目标一律按四项都未证明列出，不推测任何一项已成立。
# 函数用途: 构造与 evaluate_stop_proofs 同形的"全部未证明"结果。
def unproven_stop_convergence(manifest: dict) -> dict:
    labels = {"requests": "request", "roots": "root", "turns": "turn", "processes": "process"}
    acted = manifest.get("acted") or {kind: [] for kind in STOP_TARGET_KINDS}
    if manifest.get("acted") is None:
        acted = frozen_stop_delivery_targets(manifest)
    pending = [{"kind": labels[kind], "id": target_id, "missing": list(STOP_PROOF_NAMES)}
               for kind in STOP_TARGET_KINDS for target_id in acted[kind]]
    pending.extend({"kind": "pty", "id": ref["session_id"], "missing": list(STOP_PROOF_NAMES)}
                   for ref in manifest.get("pty_refs", ()))
    return {"converged": False, "proofs": dict.fromkeys(STOP_PROOF_NAMES, False), "pending_count": len(pending),
            "pending": pending[:_STOP_PENDING_DETAIL_RECORDS]}


# 函数用途: 返回一个停止请求尚未成立的退出证明名（空表示四项都已成立）。
def request_missing_proofs(paths, request_id: str, generations=None, *, reasons=None) -> list[str]:
    if generations is not None and generations.get(request_id) is None:
        if reasons is not None:
            reasons.append("original_request_generation_unavailable")
        return list(STOP_PROOF_NAMES)
    from .io import gateway_record_exists

    in_processing = gateway_record_exists(paths.processing / f"{request_id}.json")
    in_inbox = gateway_record_exists(paths.inbox / f"{request_id}.json")
    terminal = _terminal_for_generation(paths, request_id, generations)
    missing = []
    if not terminal and (in_processing or in_inbox) and not _cancel_marked(paths, request_id, generations):
        missing.append("cancel_delivered")
        if reasons is not None:
            reasons.append("original_cancel_mark_unconfirmed")
    blockers = _local_exit_blockers(request_id)
    if in_processing:
        blockers.append("processing_record_present")
    if blockers:
        missing.append("physical_exit")
        if reasons is not None:
            reasons.extend(blockers)
    if not terminal:
        missing.append("terminal_committed")
        if reasons is not None:
            reasons.append("original_terminal_unverified")
    if in_processing or in_inbox:
        missing.append("capacity_released")
        if in_inbox and reasons is not None:
            reasons.append("inbox_record_present")
    return missing


def _owner_missing_proofs(agent, paths, scope, manifest, acted, causes) -> list[tuple[str, str, list[str]]]:
    from ..common.fast_dataclass import fast_replace
    from ..concurrency.interrupt import is_interruptible_registered
    from ..conversation.control_commands import (
        session_task_interrupt_name,
    )
    from ..conversation.run_claim import conversation_claim_interrupt_name
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from .background_resource_report import background_store_root, list_running_background_processes
    from .control_service import _bound_background_turn_is_running, _request_agent_for_scope

    unknown = ["cancel_delivered", "physical_exit", "terminal_committed", "capacity_released"]
    activated = manifest.get("activated_first_claims", {})
    late_roots = set(acted["requests"]) & activated.keys()
    roots = sorted(set(acted["roots"]) | late_roots)
    try:
        owner = _request_agent_for_scope(agent, scope)
        store = owner.conversation_store
        repo = getattr(getattr(owner, "subagents", None), "runtime_db", None)
        owner_home = str(Path(str(owner.home_paths.owner_home_dir)).expanduser().resolve(strict=False))
        running, errors = list_running_background_processes(background_store_root(owner_home, owner_home))
    except Exception:  # noqa: BLE001 - owner 或登记表读不出：全部按未证明
        for task_id in roots[:_STOP_PENDING_DETAIL_RECORDS - len(causes)]:
            causes["root", task_id] = ["owner_resource_inventory_unavailable"]
        return ([("root", task_id, unknown) for task_id in roots]
                + [(kind[:-1], target_id, unknown) for kind in ("turns", "processes") for target_id in acted[kind]])
    running_attempts = {}
    for row in running:
        root = str(row.get("root_task_id") or "")
        running_attempts.setdefault(root, set()).add(str(row.get("attempt_id") or ""))
    running_sessions = {str(row.get("session_id") or "") for row in running}
    pending = []
    frozen_claims = manifest.get("turn_claims", {})
    frozen_roots = {frozen_claims[turn][1]: frozen_claims[turn]
                    for turn in acted["turns"] if turn in frozen_claims}
    for request_id in late_roots:
        ref = activated[request_id]
        frozen_roots[request_id] = [ref[2], request_id, *ref[3:5]]
    def note_root_gap(task_id, missing, observations):
        pending.append(("root", task_id, missing))
        if observations and len(causes) < _STOP_PENDING_DETAIL_RECORDS:
            causes["root", task_id] = observations

    for task_id in roots:
        missing = []
        observations = []
        try:
            link, error = store.tasks.load_report(task_id)
        except Exception:  # noqa: BLE001 - 任务链接读不出按未证明
            link, error = None, {"error_type": "unreadable"}
        frozen = frozen_roots[task_id][2:] if task_id in frozen_roots else None
        takeover = None
        exec_active = False
        if frozen is not None and repo is None:
            observations.append("runtime_attempt_store_unavailable")
            note_root_gap(task_id, unknown, observations)
            continue
        if repo is not None:
            try:
                if frozen is None:
                    row = repo.main_agent_run_for_task(task_id) or repo.agent_run_for_run_id(task_id)
                    if task_id in acted["requests"]:
                        takeover = _cancelled_root_before_takeover(repo, paths, scope, manifest, task_id, row)
                        frozen = takeover
                if frozen is None:
                    exec_active = row is not None and repo.has_active_exec_lock(str(row["agent_run_id"]))
                else:
                    run, attempt_id = frozen
                    attempt = repo.get_attempt(attempt_id)
                    lock = repo.get_agent_run_exec_lock(run)
                    if (attempt is None or attempt["agent_run_id"] != run
                            or attempt["status"] not in AGENT_RUN_TERMINAL_STATUSES):
                        observations.append("runtime_attempt_unavailable" if attempt is None or attempt["agent_run_id"] != run
                                            else "runtime_attempt_not_terminal")
                        if "terminal_committed" not in missing:
                            missing.append("terminal_committed")
                    exec_active = lock is not None and lock["attempt_id"] == attempt_id
            except Exception:  # noqa: BLE001 - 执行锁读不出时，根任务的退出证明不完整
                observations.append("runtime_execution_state_unreadable")
                note_root_gap(task_id, unknown, observations)
                continue
        if error is not None or (frozen is None and link is not None and link.status == "active"):
            observations.append("task_link_unreadable" if error is not None else "task_link_active")
            missing += ["cancel_delivered", "terminal_committed"]
        blockers = _local_exit_blockers(task_id)
        if task_id in activated:
            ref = activated[task_id]
            try:
                claim, error = store.claims.load_report(ref[0])
            except (OSError, DataCorruptionError):
                claim, error = None, True
            if error or (claim and (claim.get("schema_version") != "background_run_claim.v1"
                    or claim.get("thread_id") != ref[0] or claim.get("claim_scope_id") != ref[0]
                    or not isinstance(claim.get("claim_id"), str)
                    or claim.get("status") not in {"running", "finished", "failed", "cancelled"}
                    or claim.get("claim_id") == ref[2] and claim["status"] == "running")):
                blockers.append("original_claim_release_unverified")
            if is_interruptible_registered(conversation_claim_interrupt_name(ref[2])):
                blockers.append("original_claim_interrupt_target_registered")
        if exec_active:
            blockers.append("runtime_execution_lock_active")
        if errors:
            blockers.append("process_inventory_unreadable")
        resources = activated.get(task_id)
        attempts = running_attempts.get(task_id, ())
        if resources:
            process_running = bool(running_sessions.intersection(resources[6]["processes"]))
        elif takeover:
            # 只有接管证据完整时才能排除新代进程。缺少尝试身份的旧登记仍阻断退出证明。
            process_running = takeover[1] in attempts or "" in attempts
        else:
            process_running = bool(attempts)
        if process_running:
            blockers.append("managed_process_running")
        if blockers:
            observations.extend(blockers)
            missing += ["physical_exit", "capacity_released"]
        if missing:
            note_root_gap(task_id, missing, observations)
    threads = {turn_id: thread_id for thread_id, turn_id in manifest["candidates"]["turns"]}
    for turn_id in acted["turns"]:
        thread_id = threads.get(turn_id, "")
        turn_scope = fast_replace(scope, metadata={**scope.metadata, "selected_stop_thread_id": thread_id,
                                                    "target_thread_ids": (thread_id,)})
        missing = []
        frozen = frozen_claims.get(turn_id)
        if frozen is not None and thread_id:
            claim_id = frozen[0]
            try:
                claim, error = store.claims.load_report(thread_id)
            except Exception:  # noqa: BLE001 - 读不到原认领不能签退出证明
                claim, error = None, True
            if error or (claim and (
                    claim.get("schema_version") != "background_run_claim.v1"
                    or claim.get("thread_id") != thread_id or claim.get("claim_scope_id") != thread_id
                    or not isinstance(claim.get("claim_id"), str)
                    or claim.get("status") not in {"running", "finished", "failed", "cancelled"})):
                missing = unknown
            elif ((claim and claim.get("claim_id") == claim_id and claim.get("status") == "running")
                    or is_interruptible_registered(conversation_claim_interrupt_name(claim_id))
                    or is_interruptible_registered(session_task_interrupt_name(turn_id))):
                missing = ["physical_exit", "terminal_committed", "capacity_released"]
        else:
            if is_interruptible_registered(session_task_interrupt_name(turn_id)):
                missing.append("physical_exit")
            if not thread_id or _bound_background_turn_is_running(agent, turn_scope, turn_id):
                missing += ["terminal_committed", "capacity_released"]
        if missing:
            pending.append(("turn", turn_id, missing))
    for session_id in acted["processes"]:
        record, _ = _frozen_process_record(owner, manifest, session_id)
        if not record:
            pending.append(("process", session_id, unknown))
            continue
        cleanup = (record.get("termination") or {}).get("cleanup") or {}
        if errors or session_id in running_sessions or cleanup.get("confirmed") is not True:
            pending.append(("process", session_id, ["physical_exit", "terminal_committed", "capacity_released"]))
    return pending


# LLM: 只包装本进程起的清理线程；替身或别的入口发起的清理不登记，证明回落到耐久事实。超出上限时先淘汰最早的已结束
#   结果，全部仍在清理时才淘汰最早的在途项：在途项一旦被淘汰，退出证明就看不到这次清理还没结束。
# 函数用途: 记下一个任务资源清理已经开始，供退出证明判断清理是否结束。
def note_cleanup_started(target_id: str, *, deduplicate: bool = False) -> bool:
    with _LOCK:
        # 定时轮次在途、已确认或尚未领取的失败回执都不能被重复提交覆盖。
        if deduplicate and target_id in _CLEANUPS:
            return False
        _CLEANUPS[target_id] = None
        _CLEANUPS.move_to_end(target_id)
        while len(_CLEANUPS) > _STOP_CLEANUP_OUTCOME_LIMIT_RECORDS:
            settled = next((key for key, state in _CLEANUPS.items() if state is not None), None)
            if settled is None:
                _CLEANUPS.popitem(last=False)
            else:
                del _CLEANUPS[settled]
        return True


# LLM: T4-05：登记了却没能交给清理池（提交抛错，作业不会执行）时调用：在途项改记结束且未确认，不再占着在途名额；
#   退出证明照旧缺 physical_exit（未确认），不会因此被当成清理成功。
# 函数用途: 把一次登记了但没能启动的任务资源清理记为结束且未确认。
def note_cleanup_abandoned(target_id: str) -> None:
    with _LOCK:
        if target_id in _CLEANUPS and _CLEANUPS[target_id] is None:
            _CLEANUPS[target_id] = False
    _note_stop_facts_changed(None, target_id)


# LLM: T4-05：清理作业里漏出的异常原先随线程退出打到 threading.excepthook；改用池后 Future 无人读取，异常静默消失。
#   作为清理池 Future 的 done 回调记一条告警；清理状态已由 run_tracked_cleanup 的 finally 记成未确认，这里不改。
# 函数用途: 清理池作业结束时报告漏出的异常。
def report_cleanup_escape(future) -> None:
    error = None if future.cancelled() else future.exception()
    if error is not None:
        logger.warning("STOP_CLEANUP_FAILED %s", type(error).__name__, exc_info=error)


# 函数用途: 在清理线程里运行资源清理，并按清理报告记下是否全部确认。
def run_tracked_cleanup(target_id: str, cleanup: Callable[[], dict | tuple[bool, bool]]) -> dict | tuple[bool, bool]:
    confirmed = False
    report = None
    try:
        report = cleanup()
        if isinstance(report, tuple):
            # 部分确认不能当作整树退出；仅定时轮次自己的结清入口能消费该事实。
            confirmed = True if report[1] is True else report
            return report
        main, children = report.get("main") or {}, report.get("children") or {}
        confirmed = children.get("ok") is True and (
            main.get("status") == "not_selected" or main.get("background_confirmed") is True)
        if children.get("redo_attempts"):
            # 重做过可重试准备步骤的清理：分别计成功收口与窗口内仍未完成。
            count_stop_outcome("children_redone" if children.get("ok") is True else "children_redo_unconfirmed")
    finally:
        with _LOCK:
            if target_id in _CLEANUPS:
                _CLEANUPS[target_id] = confirmed
        _note_stop_facts_changed(None, target_id)
    return report


def _cleanup_blocker(target_id: str):
    with _LOCK:
        state = _CLEANUPS.get(target_id, _NO_CLEANUP)
    if state is _NO_CLEANUP or state is True:
        return None
    return "resource_cleanup_running" if state is None else "resource_cleanup_unconfirmed"


def _local_exit_blockers(target_id):
    from ..concurrency.interrupt import is_interruptible_registered
    from ..conversation.control_commands import conversation_request_interrupt_name

    reasons = []
    if is_interruptible_registered(conversation_request_interrupt_name(target_id)):
        reasons.append("interrupt_registered")
    if cause := _cleanup_blocker(target_id) or _cleanup_blocker(stop_authority_close_key(target_id)):
        reasons.append(cause)
    return reasons


# LLM: 正面证据：只有本进程起的这次清理已结束且全部确认才为真；没登记（重启后、被淘汰）、仍在清理或未全部确认都为假，
#   调用方不能据耐久事实推断清理成功。
# 函数用途: 判断本进程登记的一次任务资源清理是否已全部确认。
def cleanup_confirmed(target_id: str) -> bool:
    with _LOCK:
        return _CLEANUPS.get(target_id) is True


def take_scheduler_cleanup(target_id: str) -> bool | tuple[bool, bool] | None:
    """False 未启动，None 在途，True 已确认；未确认或异常结束的回执只交给一次重试。"""
    with _LOCK:
        state = _CLEANUPS.get(target_id, _NO_CLEANUP)
        if state is _NO_CLEANUP:
            return False
        if state is True or state is None:
            return state
        del _CLEANUPS[target_id]
        return state if isinstance(state, tuple) else (False, False)


# 类用途: 本进程对某个 spool 根的停止义务索引：缓存义务的登记时间、下次复查时间与连续未收敛次数，以及本进程放弃过、
#   不再补登记的义务（有界，见 abandon_stop_obligation）。
class _ObligationIndex(due_index.DueIndex):
    def __init__(self) -> None:
        super().__init__()
        self.abandoned: OrderedDict[str, None] = OrderedDict()
        # 清理结果和终态都只唤醒原目标；关权清理沿用同一目标的派生键。
        self.cleanup_targets: set[str] = set()
        self.watching: dict[str, frozenset[str]] = {}
        self.waiters: dict[str, set[str]] = {}
        self.changed_targets: set[str] = set()
        self.quiet_dirty: set[str] = set()
        self.quiet_loaded = False
        self.quiet_writing = False
        self.quiet_size = 0

    def watch(self, operation_id, targets):
        # 每根最多登记 4096 条义务，每条至多三类各 512 个目标；脏提示仅能来自仍有登记的目标。
        if self.watching.get(operation_id) == targets:
            return
        for target in self.watching.pop(operation_id, ()):
            group = self.waiters[target]
            group.remove(operation_id)
            if not group:
                del self.waiters[target]
                self.changed_targets.discard(target)
                self.cleanup_targets.discard(target)
        if targets and len(self.watching) < _STOP_OBLIGATION_LIMIT_RECORDS:
            self.watching[operation_id] = targets
            for target in targets:
                self.waiters.setdefault(target, set()).add(operation_id)

    def discard(self, key):
        self.quiet_dirty.discard(key)
        self.watch(key, None)
        super().discard(key)

    def merge(self, fresh):
        # 扫描期间可能已经登记，不能重置已发生的检查次数和下一次检查时间。
        for operation_id, record in fresh.items():
            self.records.setdefault(operation_id, record)


# 函数用途: 退避只对原登记和原回执这一对文件有效。缺件、链接或换代都必须重新核验。
def _quiet_binding(paths, operation_id):
    name = f"{operation_id}.json"
    try:
        obligation = (_obligation_directory(paths) / name).lstat()
        receipt = (paths.root / "control_operations" / name).lstat()
    # absent: 未发表或已被结清的文件没有可跨进程复用的退避依据。
    except FileNotFoundError:
        return None
    except OSError as exc:
        _counted("quiet_binding_unavailable")
        logger.warning("GATEWAY_STOP_QUIET_BINDING_UNAVAILABLE %s %s", operation_id, exc)
        return None
    if all(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 for info in (obligation, receipt)):
        return obligation.st_ino, receipt.st_ino
    return None


# 函数用途: 过期、回拨或跨机器启动后立刻核验，同时保留原有退避档位与轮转位置。
def _quiet_row(row, now, same_boot):
    operation, binding, noted, last, due, delay, checks, late, proof_only, targets = row
    if (not isinstance(operation, str) or not operation or not isinstance(binding, list) or len(binding) != 2
            or any(type(ino) is not int or ino <= 0 for ino in binding)
            or any(type(t) not in (int, float) or not math.isfinite(t) for t in (noted, last, due, delay, late))
            or type(proof_only) is not bool or not 0 < delay <= _quiet_ceiling(proof_only)
            or not last <= due <= last + _quiet_ceiling(proof_only)
            or type(checks) is not int or checks <= 0 or not _string_list(targets)):
        raise ValueError("STOP_QUIET_RECORD_INVALID")
    if not same_boot or not last <= now < due:
        due = now
    return operation, (dict(noted_at=noted, last_check_at=min(now, last), next_check_at=due, delay=delay, checks=checks,
                            late_deadline=late, proof_only=proof_only, binding=tuple(binding), restored=True),
                       frozenset(targets))


# 函数用途: 按页检查校验和，崩溃断尾不影响之前完整的预约，损坏的片不推迟原登记。
def _read_quiet_calendar(paths, now):
    from ..session_lock.service import _host_boot_id

    raw = nofollow_fs.read_bytes_beneath(paths.root, _QUIET_CALENDAR, max_bytes=GATEWAY_STATE_MAX_BYTES)
    if not raw:
        return {}, 0
    saved = {}
    size = len(raw) if raw.endswith(b"\n") else 0
    boot = _host_boot_id()
    for number, line in enumerate(raw.splitlines(), 1):
        try:
            checksum, data = line.split(b" ", 1)
            if hashlib.sha256(data).hexdigest().encode("ascii") != checksum:
                raise ValueError("STOP_QUIET_CHECKSUM_MISMATCH")
            schema, origin, rows = load_strict_json(data)
            if schema != "stop_quiet.v1" or not isinstance(origin, str) or not isinstance(rows, list):
                raise ValueError("STOP_QUIET_SCHEMA_MISMATCH")
            for row in rows:
                operation, recovered = _quiet_row(row, now, origin == boot)
                saved[operation] = recovered
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            _counted("quiet_calendar_damaged")
            logger.warning("GATEWAY_STOP_QUIET_CALENDAR_DAMAGED %s %s %s", paths.root, number, exc)
            size = 0
    return saved, size


# 函数用途: 核对退避时只在原根下列名，不跟随被换成链接的回执或登记目录。
@contextmanager
def _stop_directory_entries(root, folder):
    if nofollow_fs._supports_dir_fd():
        descriptor = nofollow_fs.open_directory_beneath(root, (folder,), require_dir_fd=True)
        try:
            with os.scandir(descriptor) as entries:
                yield entries
        finally:
            os.close(descriptor)
    else:
        directory = nofollow_fs._portable_directory(root, (folder,), create=False)
        with os.scandir(directory) as entries:
            yield entries


# 函数用途: 保留车道只跳过停止车道仍持有的原代待证回执；登记缺失或换代时仍从正文补登。
def registered_stop_proofs(paths):
    try:
        stamp = cache_stat_signature(_obligation_directory(paths).lstat())
        key = _root_key(paths)
        with _LOCK:
            index = _INDEXES.get(key)
            cold = index is None or not index.quiet_loaded
            if not cold:
                waiting = {op + ".json": record["binding"] for op, record in index.records.items()
                           if record.get("proof_only") and record.get("binding")}
        if cold:
            # 保留车道可能先于停止车道启动。只读预约，不抢先建立停止车道的运行账。
            saved, _ = _read_quiet_calendar(paths, time.time())
            waiting = {op + ".json": record["binding"] for op, (record, _) in saved.items() if record["proof_only"]}
        if not waiting:
            return {}, None
        with _stop_directory_entries(paths.root, _OBLIGATION_DIRECTORY) as entries:
            present = {entry.name: binding[1] for entry in entries if (binding := waiting.get(entry.name))
                       and entry.inode() == binding[0] and entry.is_file(follow_symlinks=False)}
    except FileNotFoundError:
        # absent: 登记目录被删除时，所有待证回执都需要走原恢复入口。
        return {}, None
    except (OSError, nofollow_fs.ManagedFileReadLimitExceeded) as exc:
        _counted("quiet_inventory_unavailable")
        logger.warning("GATEWAY_STOP_QUIET_INVENTORY_UNAVAILABLE %s %s", paths.root, exc)
        return {}, None
    return present, stamp


# 函数用途: 登记目录变化与回执变化一样撤销整轮免扫证明，避免漏掉删档后的补登记。
def stop_proofs_still_registered(paths, stamp):
    try:
        return cache_entry_trustworthy(stamp[3]) and cache_stat_signature(_obligation_directory(paths).lstat()) == stamp
    # absent: 原登记目录已不可核验，免扫证明随即失效。
    except OSError:
        return False


# 函数用途: 冷启动只列名核对文件代次。旧版增加、替换或删除的登记不能继承过时的预约。
def _restore_quiet_calendar(paths, index, now):
    try:
        saved, size = _read_quiet_calendar(paths, now)
        for position, folder in enumerate((_OBLIGATION_DIRECTORY, "control_operations")):
            if not saved:
                break
            matched = {}
            with _stop_directory_entries(paths.root, folder) as entries:
                for entry in entries:
                    if entry.name.endswith(".json"):
                        operation = entry.name[:-5]
                        pair = saved.get(operation)
                        if pair and entry.inode() == pair[0]["binding"][position] and entry.is_file(follow_symlinks=False):
                            matched[operation] = pair
            saved = matched
    except (OSError, nofollow_fs.ManagedFileReadLimitExceeded) as exc:
        _counted("quiet_calendar_unavailable")
        logger.warning("GATEWAY_STOP_QUIET_CALENDAR_UNAVAILABLE %s %s", paths.root, exc)
        return
    with _LOCK:
        index.quiet_size = size
        for operation, (record, targets) in saved.items():
            if operation not in index.records:
                index.records[operation] = record
                index.watch(operation, targets)


# 函数用途: 在车道锁内只截取不可变的预约引用，序列化和磁盘写入均在锁外。
def _quiet_snapshot(index, operations):
    return [(operation, record, index.watching.get(operation, ())) for operation in operations
            if (record := index.records.get(operation)) and record.get("binding")]


# 函数用途: 只保存核证进度和通知目标，不能据此证明停止成功或重发取消。
def _encode_quiet_page(snapshot):
    from ..session_lock.service import _host_boot_id

    rows = [[op, record["binding"], record["noted_at"], record["last_check_at"], record["next_check_at"],
             record["delay"], record["checks"], record.get("late_deadline", 0.0), record["proof_only"], sorted(targets)]
            for op, record, targets in snapshot]
    data = json.dumps(["stop_quiet.v1", _host_boot_id(), rows], separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(data).hexdigest().encode("ascii") + b" " + data + b"\n"


# 函数用途: 一页只追加一次，达到投影字节上限时只保留当前仍在退避的预约。
def checkpoint_quiet_obligations(paths):
    key = _root_key(paths)
    with _LOCK:
        index = _INDEXES.get(key)
        if index is None or not index.quiet_dirty or index.quiet_writing:
            return
        index.quiet_writing = True
        size = index.quiet_size
        snapshot = _quiet_snapshot(index, index.quiet_dirty if size else index.records)
        index.quiet_dirty.clear()
    try:
        data = _encode_quiet_page(snapshot)
        if size and size + len(data) > GATEWAY_STATE_MAX_BYTES:
            with _LOCK:
                snapshot = _quiet_snapshot(index, index.records)
            data = _encode_quiet_page(snapshot)
            size = 0
        if len(data) > GATEWAY_STATE_MAX_BYTES:
            raise ValueError("STOP_QUIET_CALENDAR_CAPACITY")
        if size:
            nofollow_fs.append_text_beneath(paths.root, _QUIET_CALENDAR, data)
        else:
            nofollow_fs.write_bytes_atomic_beneath(paths.root, _QUIET_CALENDAR, data)
        size += len(data)
    except (OSError, ValueError) as exc:
        _counted("quiet_calendar_write_failed")
        logger.warning("GATEWAY_STOP_QUIET_CALENDAR_WRITE_FAILED %s %s", paths.root, exc)
        size = 0
    finally:
        with _LOCK:
            index.quiet_writing = False
            index.quiet_size = size


def _obligation_directory(paths) -> Path:
    return Path(paths.root) / _OBLIGATION_DIRECTORY


def _obligation_names(directory: Path, *, limit: int | None = None, deadline: float | None = None,
                      generations: dict[str, int] | None = None) -> list[str]:
    names = []
    try:
        with _stop_directory_entries(directory.parent, directory.name) as entries:
            for entry in entries:
                check_io_deadline(deadline)
                if entry.name.endswith(".json") and not entry.name.startswith(".") and entry.is_file(follow_symlinks=False):
                    names.append(entry.name)
                    if generations is not None:
                        generations[entry.name[:-5]] = entry.inode()
                    if limit is not None and len(names) >= limit:
                        break
    except FileNotFoundError:
        return []
    return names


# 函数用途: 公共到期索引只发现新增的名称。目录变化时，还要让同名新登记退出旧预约。
def _discover_stop_obligations(directory, index, current):
    with _LOCK:
        bound = {op: record for op, record in index.records.items() if record.get("binding")}
    if not bound:
        return _obligation_names(directory)
    generations = {}
    names = _obligation_names(directory, generations=generations)
    for op, record in bound.items():
        if op not in generations or generations[op] == record["binding"][0]:
            continue
        fresh = _new_obligation_record(directory / f"{op}.json", op, current)
        with _LOCK:
            if index.records.get(op) is record:
                index.discard(op)
                if fresh is not None:
                    index.records[op] = fresh
                else:
                    index.dirty = True
    return names


def _counted(outcome: str) -> str:
    health_metrics.STOP_CONVERGENCE.add(outcome)
    return outcome


# 函数用途: 记一次停止回执的收敛结果（completed / pending / unconfirmed / redriven 等）。
def count_stop_outcome(outcome: str) -> None:
    _counted(outcome)


# LLM: 登记失败（容量、磁盘、权限）绝不抛给停止调用方；回执本身仍是权威，进行中的回执由 GET 与回执保留扫描补登记。
#   noted_at 只由补登记传入回执的冻结时刻，放弃期限仍从首次受理算起；首次登记缺省取当前时刻。
# 函数用途: 首次受理时登记一条停止义务并唤醒收敛车道。
def note_stop_obligation(paths, operation_id: str, *, noted_at: float | None = None,
                         deadline: float | None = None) -> bool:
    try:
        directory = _obligation_directory(paths)
        path = directory / f"{operation_id}.json"
        now = time.time()
        anchor = now if noted_at is None else float(noted_at)
        if not path.exists():
            if len(_obligation_names(directory, limit=_STOP_OBLIGATION_LIMIT_RECORDS,
                                     deadline=deadline)) >= _STOP_OBLIGATION_LIMIT_RECORDS:
                _counted("obligation_capped")
                logger.warning("GATEWAY_STOP_OBLIGATION_CAPPED")
                return False
            check_io_deadline(deadline)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            check_io_deadline(deadline)
            write_private_json_file_atomic_unlocked(path, {
                "schema_version": _OBLIGATION_SCHEMA, "operation_id": operation_id, "noted_at": anchor})
        with _LOCK:
            index = _INDEXES.get(_root_key(paths))
            if index is not None:
                index.watch(operation_id, None)
                index.records[operation_id] = {"noted_at": anchor, "next_check_at": now, "checks": 0}
        _wake(paths)
        _counted("obligation_noted")
        return True
    except Exception as exc:  # noqa: BLE001 - 义务登记失败不影响停止本身
        if isinstance(exc, BlockingIOError) and deadline is not None and time.monotonic() >= deadline:
            return False  # 回执保留原责任，下一轮仍可发现并补登记。
        logger.warning("GATEWAY_STOP_OBLIGATION_NOTE_FAILED", exc_info=True)
        _counted("obligation_unavailable")
        return False


# LLM: 义务文件只是车道的发现入口：已存在时只做一次 stat，不重置退避；缺失（登记失败、两次写之间崩溃、曾达上限）时
#   补上，登记时间用调用方给的回执冻结时刻，补登记不会重开收敛期限。本进程放弃过的义务不再补登记，否则卡住的回执会
#   "放弃→补登记→再放弃"无界循环；先查文件再查放弃记录，与放弃时先记录再删文件配合。调用方只在回执仍是带清单的
#   进行中 stop 时调用。
# 函数用途: 为仍进行中的 stop 回执补登记缺失的停止义务，返回是否补登记成功。
def restore_stop_obligation(paths, operation_id: str, *, noted_at: float | None = None,
                            deadline: float | None = None) -> bool:
    try:
        check_io_deadline(deadline)
        if (_obligation_directory(paths) / f"{operation_id}.json").exists():
            return False
        key = _root_key(paths)
    except OSError:
        return False
    with _LOCK:
        index = _INDEXES.get(key)
        if index is not None and operation_id in index.abandoned:
            return False
    options = {} if deadline is None else {"deadline": deadline}
    restored = note_stop_obligation(paths, operation_id, noted_at=noted_at, **options)
    if restored:
        _counted("obligation_restored")
    return restored


def stop_handoff_available(paths, receipt) -> bool:
    # 回执冻结了原代，有运行中的收尾车道且义务可发现时即可交接。
    key = _root_key(paths)
    with _LOCK:
        if not _WAKERS.get(key):
            return False
    return (_obligation_directory(paths) / f"{receipt.operation_id}.json").is_file()


def _wake(paths) -> None:
    due_index.wake(_LOCK, _WAKERS, paths, logger, "GATEWAY_STOP_OBLIGATION_WAKE_FAILED")


# 函数用途: 终态写前按根通知，清理完成按原目标通知；提示本身不能签退出证明。
def _note_stop_facts_changed(key: str | None, target: str) -> None:
    callbacks = []
    with _LOCK:
        roots = _INDEXES.keys() if key is None else (key,)
        if key is None:
            target = target.removesuffix("/authority_close")
        for root in roots:
            index = _INDEXES.get(root)
            if index is None or target not in index.waiters:
                continue
            if not index.changed_targets and not index.cleanup_targets:
                callbacks.extend(_WAKERS.get(root, ()))
            changes = index.cleanup_targets if key is None else index.changed_targets
            changes.add(target)
    for callback in callbacks:
        try:
            callback()
        except Exception:  # noqa: BLE001 - 唤醒失败只推迟到兜底复查
            logger.warning("GATEWAY_STOP_OBLIGATION_WAKE_FAILED", exc_info=True)


# 函数用途: 终态预告沿原限速，清理结果可立即提前；一次提示不清空已过晚窗的核证退避。
def _rouse_quiet_records(index: _ObligationIndex, now: float) -> None:
    cleanup = {op for target in index.cleanup_targets for op in index.waiters.get(target, ())}
    selected = cleanup | {op for target in index.changed_targets for op in index.waiters.get(target, ())}
    for operation_id in selected:
        record = index.records[operation_id]
        if record["next_check_at"] > now + _STOP_CHECK_MAX_SECONDS:
            when = now + _STOP_CHECK_BASE_SECONDS
            if operation_id not in cleanup:
                when = max(when, record["last_check_at"] + _STOP_CHECK_MAX_SECONDS)
            delay = _STOP_CHECK_BASE_SECONDS if operation_id in cleanup else _STOP_CHECK_MAX_SECONDS
            if record.get("proof_only"):
                delay = record["delay"]
            index.records[operation_id] = dict(record, next_check_at=when, delay=delay)
            if record.get("binding"):
                index.quiet_dirty.add(operation_id)
    index.changed_targets.clear()
    index.cleanup_targets.clear()


# 函数用途: 由收敛车道启动时登记唤醒回调（含本 spool 的终态写前钩子），返回注销函数。
def register_stop_obligation_waker(paths, callback: Callable[[], object]) -> Callable[[], None]:
    from .recovery_pending_index import register_terminal_target_waker

    key = _root_key(paths)
    unregister = due_index.register_waker(_LOCK, _WAKERS, key, callback)
    try:
        unregister_terminal = register_terminal_target_waker(
            Path(paths.root), lambda target: _note_stop_facts_changed(key, target))
    except BaseException:
        unregister()
        raise

    def unregister_both() -> None:
        unregister_terminal()
        unregister()

    return unregister_both


# LLM: 原版登记和换代文件立即核验，原代未到期的核证预约跨重启保留。
#   停止事实记过变化时仅把相应目标的核证提前。
#   返回按到期先后排的至多一页 operation_id，以及距下一条未到期义务的秒数（账空时 None）。
# 函数用途: 取停止义务里已到期的有界工作页。
def due_stop_obligations(paths, *, now: float | None = None) -> tuple[list[str], float | None]:
    page, wait = _due_stop_page(paths, now)
    return [operation_id for operation_id, _ in page], wait


def due_stop_batches(paths):
    """同一页只取一次。新登记的停止优先发布原代栅栏，已首送的按原顺序清理和核证。"""
    page, wait = _due_stop_page(paths, None)
    fresh, pending = [], []
    for operation_id, record in page:
        (pending if record["checks"] else fresh).append(operation_id)
    return fresh, pending, wait


def _due_stop_page(paths, now):
    directory = _obligation_directory(paths)
    key = _root_key(paths)
    current = time.time() if now is None else now
    with _LOCK:
        index = _INDEXES.setdefault(key, _ObligationIndex())
        restore = not index.quiet_loaded
        index.quiet_loaded = True
    if restore:
        _restore_quiet_calendar(paths, index, current)
    with _LOCK:
        if index.cleanup_targets or index.changed_targets:
            _rouse_quiet_records(index, current)
        dirty = bool(index.quiet_dirty)
    if dirty:
        checkpoint_quiet_obligations(paths)
    page, wait = index.page(
        _LOCK, directory, names=lambda folder: _discover_stop_obligations(folder, index, current),
        read=_new_obligation_record,
        field="next_check_at", limit=_STOP_OBLIGATION_LIMIT_RECORDS, clock=time.time, now=now,
        suffix=".json", due_on_discovery=True,
    )
    with _LOCK:
        if index.stamp is not None and not cache_entry_trustworthy(index.stamp):
            index.dirty = True
    if len(page) > _STOP_OBLIGATION_PAGE_RECORDS:
        # 停机期间到期的旧补证不能挤掉刚登记的首送。同类仍按原到期次序，每拍页宽不变。
        page.sort(key=lambda item: item[1].get("proof_only") is True)
        del page[_STOP_OBLIGATION_PAGE_RECORDS:]
    return page, wait


def _new_obligation_record(path, operation_id, current):
    noted_at = _read_obligation(path, operation_id)
    if noted_at is None:
        return None
    return {"noted_at": noted_at, "next_check_at": current, "checks": 0}


def _read_obligation(path: Path, operation_id: str) -> float | None:
    try:
        raw = nofollow_fs.read_bytes_beneath(path.parent, (path.name,), max_bytes=GATEWAY_STATE_MAX_BYTES)
        if raw is None:
            return None
        value = load_strict_json(raw)
        if (not isinstance(value, dict) or value.get("schema_version") != _OBLIGATION_SCHEMA
                or value.get("operation_id") != operation_id or type(value.get("noted_at")) not in (int, float)):
            raise ValueError("STOP_OBLIGATION_SCHEMA_INVALID")
        return float(value["noted_at"])
    # absent: 坏登记没有可用的原始时刻，未结责任仍由原回执补登。
    except (OSError, ValueError, OverflowError, RecursionError, nofollow_fs.ManagedFileReadLimitExceeded) as exc:
        logger.warning("GATEWAY_STOP_OBLIGATION_UNREADABLE %s %s", path, exc)
        return None


# 函数用途: 返回本进程索引里距下一条到期义务的秒数（不做 IO；账空时 None）。
def next_stop_obligation_seconds(paths, *, now: float | None = None) -> float | None:
    return due_index.cached_wait(_LOCK, _INDEXES, paths, now, time.time, "next_check_at")


# 函数用途: 停止回执已收成非进行中状态（或已不归本账负责）时删除该义务。
def settle_stop_obligation(paths, operation_id: str) -> None:
    (_obligation_directory(paths) / f"{operation_id}.json").unlink(missing_ok=True)
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        if index is not None:
            index.discard(operation_id)


# LLM: 先记下放弃再删义务文件，并发的补登记看到文件已删时必然也看到记录。记录按根保存在本进程，条数与同时登记的义务共用
#   _STOP_OBLIGATION_LIMIT_RECORDS 上限，超出时最早的先出；进程重启即清空，卡住的回执每个进程至多再走一轮（补登记时间锚定
#   在冻结时刻，期限早已过去，连续失败到上限就再次放弃）。同 ID 重试直接推进回执、不经义务，不需要清除这条记录。
# 函数用途: 放弃一条停止义务：删除义务，本进程之后不再为它补登记。
def abandon_stop_obligation(paths, operation_id: str) -> None:
    key = _root_key(paths)
    with _LOCK:
        abandoned = _INDEXES.setdefault(key, _ObligationIndex()).abandoned
        abandoned[operation_id] = None
        abandoned.move_to_end(operation_id)
        while len(abandoned) > _STOP_OBLIGATION_LIMIT_RECORDS:
            abandoned.popitem(last=False)
    settle_stop_obligation(paths, operation_id)


# LLM: 未收敛与锁忙只是推迟；推进抛错另计连续失败次数（一次成功推进即清零）。收敛期限过后连续失败到上限时让调用方
#   放弃该义务：期限内的失败照常重试，坏回执或确定性错误不会以 2 s 节拍永久重试。
#   quiet_until：本次复查只等证明、回执没有任何变化时由调用方给出下一个期限时刻（没有则 inf）；间隔继续翻倍到兜底上限，
#   但不晚于该期限，期限到点的状态转换不会迟到。其它推迟（有进展、锁忙、补投、补栅栏）仍按原封顶。
# 函数用途: 推迟一条停止义务（间隔按连续次数翻倍并封顶），返回 (连续失败次数, 是否应放弃)。
# LLM: 补证期限已过、只等原进程物证的，给用户的说法早已定稿；没有新写入就不会有新结论。旧停止会越积越多，每条每 30 秒
#   看一次，205 条就是每秒四五百次读写。清理结果、终态写入仍立即叫醒（_rouse_quiet_records），重启沿用存下的预约。
# 函数用途: 复查间隔翻倍到多久封顶：还在补证期限内的看回执上限，只等物证的看一天。
def _quiet_ceiling(proof_only: bool) -> float:
    return DAY_SECONDS if proof_only else _STOP_QUIET_MAX_SECONDS


def defer_stop_obligation(paths, operation_id: str, *, now: float | None = None,
                          failed: bool = False, quiet_until: float | None = None) -> tuple[int, bool]:
    current = time.time() if now is None else now
    binding = _quiet_binding(paths, operation_id) if quiet_until is not None and quiet_until > current else None
    key = _root_key(paths)
    with _LOCK:
        index = _INDEXES.get(key)
        record = None if index is None else index.records.get(operation_id)
        if record is None:
            return 0, False
        checks = int(record["checks"]) + 1
        ceiling = _STOP_CHECK_MAX_SECONDS if quiet_until is None else _quiet_ceiling(quiet_until == math.inf)
        delay = min(ceiling, 2 * record["delay"] if "delay" in record else _STOP_CHECK_BASE_SECONDS)
        next_check_at = current + delay if quiet_until is None else min(current + delay, max(current, quiet_until))
        failures = int(record.get("failures", 0)) + 1 if failed else 0
        index.records[operation_id] = dict(
            record, checks=checks, failures=failures, delay=delay, next_check_at=next_check_at, last_check_at=current,
            binding=binding, proof_only=quiet_until == math.inf, restored=False)
        if binding:
            index.quiet_dirty.add(operation_id)
    deadline = float(record["noted_at"]) + STOP_CONVERGENCE_DEADLINE_SECONDS
    expired = current >= max(deadline, record.get("late_deadline", 0.0))
    return failures, failures >= _STOP_OBLIGATION_FAILURE_LIMIT_COUNT and expired and not record.get("closing")


def mark_stop_obligation_state(paths, operation_id, late_deadline, *, manifest=None) -> None:
    # 只给已有的有界车道索引标出确证的阶段；磁盘回执仍是唯一权威。
    key = _root_key(paths)
    acted = (manifest or {}).get("acted") or {}
    targets = {target for kind in ("requests", "roots", "turns")
               for target in acted.get(kind, ())[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS]}
    if manifest and acted:
        targets.update(_acted_runner_roots(manifest, acted))
    with _LOCK:
        index = _INDEXES.get(key)
        record = index.records.get(operation_id) if index is not None else None
        if record is not None:
            index.records[operation_id] = dict(record, late_deadline=late_deadline,
                                               closing=bool(manifest and manifest.get("pending_authority_close")))
            index.watch(operation_id, frozenset(targets))


# LLM: /status 的停止水位（S0-5 表中的“收尾与停止”一行）：只读本进程索引与计数，不做 IO、不持业务锁。索引还没建
#   （本进程没有收敛车道）时义务相关字段为 None，不用 0 冒充。
# 函数用途: 汇总未结停止义务数、最老义务时长与收敛计数。
def stop_watermark() -> dict:
    with _LOCK:
        loaded = bool(_INDEXES)
        records = [record for index in _INDEXES.values() for record in index.records.values()]
    now = time.time()
    counts = health_metrics.STOP_CONVERGENCE.snapshot()
    watermark = {
        "instrumented": True,
        "counts": counts,
        "stop_late_promotions": counts.get("late_promotions", 0),
        "drain_stop_obligation_errors": counts.get("drain_stop_obligation_error", 0),
        "stop_unconfirmed_open": None,
        "open_obligations": None,
        "oldest_open_seconds": None,
        "next_check_seconds": None,
    }
    if loaded:
        if all("late_deadline" in record for record in records):
            watermark["stop_unconfirmed_open"] = sum(record["late_deadline"] > now for record in records)
        watermark.update(
            open_obligations=len(records),
            oldest_open_seconds=round(max((now - float(record["noted_at"]) for record in records), default=0.0), 3),
            next_check_seconds=due_index.next_wait(records, now, "next_check_at"),
        )
    return watermark
