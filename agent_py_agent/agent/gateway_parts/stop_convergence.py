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

import json
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..common.json_io import read_json_object_report, write_private_json_file_atomic_unlocked
from ..observability import health_metrics
from ..runtime_errors import DataCorruptionError

logger = logging.getLogger(__name__)

STOP_MANIFEST_SCHEMA = "gateway_stop_manifest.v1"
_OBLIGATION_SCHEMA = "gateway_stop_obligation.v1"
_OBLIGATION_DIRECTORY = "stop_obligations"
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
# 本进程发起的任务资源清理：None 表示仍在清理，True/False 表示清理结束时是否全部确认。
_CLEANUPS: OrderedDict[str, bool | None] = OrderedDict()
_NO_CLEANUP = object()


# 类用途: 一次停止执行期间的候选目标过滤器与实际停止目标的收集器（只在本线程本次执行里有效）；partial 表示有选中的
#   目标没能计入 acted。
class _StopTargets:
    __slots__ = ("candidates", "acted", "partial", "turn_claims", "claim_roots")

    def __init__(self, candidates: dict[str, frozenset[str]], turn_claims: dict) -> None:
        self.candidates = candidates
        self.acted: dict[str, set[str]] = {kind: set() for kind in STOP_TARGET_KINDS}
        self.partial = False
        self.turn_claims = turn_claims
        self.claim_roots = frozenset(ref[1] for ref in turn_claims.values())


_ACTIVE_TARGETS: ContextVar[_StopTargets | None] = ContextVar("gateway_stop_targets", default=None)


# LLM: 冻结清单是停止目标的唯一来源；上下文之外（其他命令、测试直调停止函数）不做任何限制。
# 函数用途: 在一次停止执行期间安装冻结候选目标的过滤器，并收集实际停止的目标。
@contextmanager
def stop_targets_scope(manifest: dict) -> Iterator[_StopTargets]:
    candidates = manifest["candidates"]
    targets = _StopTargets({
        "requests": frozenset(candidates["requests"]),
        "roots": frozenset(candidates["roots"]),
        "turns": frozenset(turn for _thread_id, turn in candidates["turns"]),
        "processes": frozenset(candidates["processes"]),
    }, manifest.get("turn_claims") or {})
    token = _ACTIVE_TARGETS.set(targets)
    try:
        yield targets
    finally:
        _ACTIVE_TARGETS.reset(token)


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


# 函数用途: 返回本次停止允许触碰的受管后台进程会话；没有冻结清单时返回 None（不限制）。
def allowed_stop_process_ids() -> frozenset[str] | None:
    targets = _ACTIVE_TARGETS.get()
    return None if targets is None else targets.candidates["processes"]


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


# 函数用途: 把收集到的 acted 目标转成可落盘的有序列表。
def acted_lists(targets: _StopTargets) -> dict[str, list[str]]:
    return {kind: sorted(targets.acted[kind]) for kind in STOP_TARGET_KINDS}


# 函数用途: 合并两份 acted 目标清单。
def merge_acted(first: dict, second: dict) -> dict[str, list[str]]:
    return {kind: sorted(set(first.get(kind, ())) | set(second.get(kind, ()))) for kind in STOP_TARGET_KINDS}


# LLM: 只读：不写停止意图、不取回合锁。先列 inbox 再列 processing，从排队转入执行的请求总能在其中之一看到；
#   客户端在首次受理前给出的精确回合（expected_turn_id / expected_execution）直接计入。任一来源读错或超上限只把
#   清单标为不完整（未知部分最终如实报 physical_exit_unconfirmed），不阻止停止本身。
# 函数用途: 在首次受理时冻结本次停止的候选目标清单。
def freeze_stop_manifest(agent: object, paths, scope) -> dict:
    from .background_resource_report import (
        background_store_root,
        list_running_background_processes,
        session_background_processes,
    )
    from .control_service import (
        _claim_is_current,
        _conversation_thread_for_scope,
        _linked_conversation_task_id,
        _matching_requests,
        _record_id,
        _request_agent_for_scope,
        _steer_expected_turn_id,
    )
    from .execution_target import GatewayExecutionTarget, _background_target

    frozen_at = time.time()
    complete = True
    requests: set[str] = set()
    roots: set[str] = set()
    turns: set[tuple[str, str]] = set()
    turn_claims = {}
    processes: set[str] = set()
    thread_ids: list[str] = []
    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    for turn_id in (_steer_expected_turn_id(scope), expected.turn_id if expected is not None else ""):
        if turn_id:
            requests.add(turn_id)
    for folder in (paths.inbox, paths.processing):
        for record in _matching_requests(folder, scope):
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
            roots.update(link.task_id for link in links if link.task_id)
            claim, error = store.claims.load_report(thread_id)
            complete = complete and not error
            if _claim_is_current(claim, thread_id):
                authority = claim.get("runtime_authority")
                turn_id = authority.get("invocation_run_id") if isinstance(authority, dict) else None
                if isinstance(turn_id, str) and turn_id:
                    turns.add((thread_id, turn_id))
                    target = _background_target(store, claim, thread_id)
                    if target is not None and target.turn_id == turn_id:
                        turn_claims[turn_id] = _stop_claim_reference(target, target.task_id)
        if thread_ids:
            owner_home = str(Path(str(owner.home_paths.owner_home_dir)).expanduser().resolve(strict=False))
            running, errors = list_running_background_processes(background_store_root(owner_home, owner_home))
            complete = complete and not errors
            for thread_id in thread_ids:
                processes.update(session_id for row in session_background_processes(running, thread_id)
                                 if (session_id := str(row.get("session_id") or "")))
    except Exception:  # noqa: BLE001 - 冻结读错只让清单不完整，不能阻止停止本身
        complete = False
    candidates = {"requests": sorted(requests), "roots": sorted(roots),
                  "turns": sorted([thread_id, turn_id] for thread_id, turn_id in turns), "processes": sorted(processes)}
    for kind, values in candidates.items():
        if len(values) > _STOP_MANIFEST_TARGET_LIMIT_RECORDS:
            candidates[kind] = values[:_STOP_MANIFEST_TARGET_LIMIT_RECORDS]
            complete = False
    turn_claims = {turn_id: turn_claims[turn_id] for _, turn_id in candidates["turns"] if turn_id in turn_claims}
    return {"schema": STOP_MANIFEST_SCHEMA, "frozen_at": frozen_at, "complete": complete,
            "thread_ids": sorted(thread_ids), "candidates": candidates, "acted": None,
            **({"turn_claims": turn_claims} if turn_claims else {})}


def _string_list(value: object) -> bool:
    return type(value) is list and all(type(item) is str and item for item in value)


# 冻结清单的全部字段；acted_partial 表示 acted 不完整：期限过后无法再重跑、只来自耐久证据，或执行时有选中的目标没能计入 acted。
_STOP_MANIFEST_KEYS = frozenset({"schema", "frozen_at", "complete", "thread_ids", "candidates", "acted",
                                 "acted_partial", "turn_claims"})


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


# LLM: 首次执行中途结束（期限到或进程退出）时 acted 未知：重跑只补上仍在运行的候选；已带停止标记或已有终态的候选
#   请求、已不再活动的候选根任务，按耐久证据计入 acted，让退出证明覆盖它们。
# 函数用途: 从冻结候选的耐久状态里找出已被停止的目标。
def evidence_stop_targets(agent: object, paths, scope, manifest: dict) -> dict[str, list[str]]:
    from .control_service import _request_agent_for_scope
    from .owner_retention import gateway_terminal_exists

    candidates = manifest["candidates"]
    requests = [request_id for request_id in candidates["requests"]
                if gateway_terminal_exists(paths, f"{request_id}.json") or _cancel_marked(paths, request_id)]
    roots: list[str] = []
    if candidates["roots"]:
        try:
            store = _request_agent_for_scope(agent, scope).conversation_store
            for task_id in candidates["roots"]:
                link, error = store.tasks.load_report(task_id)
                if error is None and (link is None or link.status != "active"):
                    roots.append(task_id)
        except Exception:  # noqa: BLE001 - 读不出的候选不计入，由重跑或期限收口
            roots = []
    stopped_roots = set(roots)
    turns = [turn for turn, ref in manifest.get("turn_claims", {}).items() if ref[1] in stopped_roots]
    return {"requests": requests, "roots": roots, "turns": turns, "processes": []}


def _record_payload(path: Path) -> dict | None:
    if not path.is_file():
        return None
    report = read_json_object_report(path, context="gateway.stop_convergence.request")
    return report.payload if report.load_error is None and isinstance(report.payload, dict) else {}


def _cancel_marked(paths, request_id: str) -> bool:
    for folder in (paths.processing, paths.inbox):
        payload = _record_payload(folder / f"{request_id}.json")
        if payload is not None:
            return payload.get("cancel_requested") is True
    return False


# LLM: 同 ID 重试与车道只对 acted 里仍在处理、且原记录仍带停止标记的请求重发中断名；不写任何新停止意图。
# 函数用途: 幂等补发冻结目标的进程内中断信号。
def redeliver_stop_interrupts(paths, manifest: dict) -> None:
    from ..concurrency.interrupt import interrupt_by_name
    from ..conversation.control_commands import conversation_request_interrupt_name
    from ..conversation.run_claim import conversation_claim_interrupt_name

    claims = manifest.get("turn_claims", {})
    for turn_id in (manifest.get("acted") or {}).get("turns", ()):
        if turn_id in claims:
            interrupt_by_name(conversation_claim_interrupt_name(claims[turn_id][0]))
    for request_id in (manifest.get("acted") or {}).get("requests", ()):
        payload = _record_payload(paths.processing / f"{request_id}.json")
        if payload and payload.get("cancel_requested") is True:
            interrupt_by_name(conversation_request_interrupt_name(request_id))


# LLM: 无路由的排队请求被停止时只在 inbox 写停止标记，原本要等分发车道下一次尝试领取才发表终态（车道满载时可能很久）。
#   停止方对冻结清单里自己已标记、仍在 inbox 的请求，在原 T 内用领取路径同一 settle_pending_stop_locked 发表排队终态；
#   幂等，已领取、已有终态或标记不全的由该函数自身拒绝。拿不到 T（期限到）就留给领取路径或下一次推进。
# 函数用途: 把已受理停止的排队目标推进到排队终态。
def settle_marked_queued_stops(agent: object, paths, scope, manifest: dict) -> None:
    from .control_service import _request_agent_for_scope
    from .io import GatewayLockDeadlineExpired, gateway_turn_transition
    from .logging import _report_gateway_side_effect_error
    from .queue_service import QueuedStopCleanupPending, settle_pending_stop_locked

    for request_id in (manifest.get("acted") or {}).get("requests", ()):
        path = paths.inbox / f"{request_id}.json"
        if not path.is_file():
            continue
        try:
            with gateway_turn_transition(paths, request_id):
                payload = _record_payload(path)
                if not payload or payload.get("cancel_requested") is not True:
                    continue
                store = (_request_agent_for_scope(agent, scope).conversation_store
                         if payload.get("conversation_claim") is not None else None)
                if settle_pending_stop_locked(paths, path, payload, conversation_store=store):
                    count_stop_outcome("queued_settled")
        except GatewayLockDeadlineExpired:
            return
        except QueuedStopCleanupPending:
            count_stop_outcome("queued_cleanup_pending")
        except Exception as exc:  # noqa: BLE001 - 发表失败不影响回执，退出证明如实保持未成立
            _report_gateway_side_effect_error("settle_queued_stop", request_id, exc)


# LLM: 四项证明只读耐久事实与本进程登记：请求看终态、processing/inbox 记录与中断名；根任务看任务链接、RuntimeDB 执行锁、受管后台
#   进程登记与本进程资源清理结果；后台回合看线程认领与中断名；进程看登记表是否仍在运行。读不出的一律按未证明。
# 函数用途: 对冻结清单里实际停止的目标逐项给出四项退出证明。
def evaluate_stop_proofs(agent: object, paths, scope, manifest: dict) -> dict:
    acted = manifest.get("acted") or {kind: [] for kind in STOP_TARGET_KINDS}
    pending: list[tuple[str, str, list[str]]] = []
    for request_id in acted["requests"]:
        missing = request_missing_proofs(paths, request_id)
        if missing:
            pending.append(("request", request_id, missing))
    if acted["roots"] or acted["turns"] or acted["processes"]:
        pending.extend(_owner_missing_proofs(agent, scope, manifest, acted))
    proofs = {name: all(name not in missing for _kind, _id, missing in pending) for name in STOP_PROOF_NAMES}
    return {
        "converged": not pending, "proofs": proofs, "pending_count": len(pending),
        "pending": [{"kind": kind, "id": target_id, "missing": missing}
                    for kind, target_id, missing in pending[:_STOP_PENDING_DETAIL_RECORDS]],
    }


# LLM: 核证本身失败（期限后的车道、GET 的只读投影）时用：已停目标一律按四项都未证明列出，不推测任何一项已成立。
# 函数用途: 构造与 evaluate_stop_proofs 同形的"全部未证明"结果。
def unproven_stop_convergence(manifest: dict) -> dict:
    labels = {"requests": "request", "roots": "root", "turns": "turn", "processes": "process"}
    acted = manifest.get("acted") or {kind: [] for kind in STOP_TARGET_KINDS}
    pending = [{"kind": labels[kind], "id": target_id, "missing": list(STOP_PROOF_NAMES)}
               for kind in STOP_TARGET_KINDS for target_id in acted[kind]]
    return {"converged": False, "proofs": dict.fromkeys(STOP_PROOF_NAMES, False), "pending_count": len(pending),
            "pending": pending[:_STOP_PENDING_DETAIL_RECORDS]}


# 函数用途: 返回一个停止请求尚未成立的退出证明名（空表示四项都已成立）。
def request_missing_proofs(paths, request_id: str) -> list[str]:
    from ..concurrency.interrupt import is_interruptible_registered
    from ..conversation.control_commands import conversation_request_interrupt_name
    from .owner_retention import gateway_terminal_exists

    in_processing = (paths.processing / f"{request_id}.json").exists()
    in_inbox = (paths.inbox / f"{request_id}.json").exists()
    terminal = gateway_terminal_exists(paths, f"{request_id}.json")
    missing = []
    if not terminal and (in_processing or in_inbox) and not _cancel_marked(paths, request_id):
        missing.append("cancel_delivered")
    if (in_processing or is_interruptible_registered(conversation_request_interrupt_name(request_id))
            or _cleanup_unsettled(request_id)):
        missing.append("physical_exit")
    if not terminal:
        missing.append("terminal_committed")
    if in_processing or in_inbox:
        missing.append("capacity_released")
    return missing


def _owner_missing_proofs(agent, scope, manifest, acted) -> list[tuple[str, str, list[str]]]:
    from ..common.fast_dataclass import fast_replace
    from ..concurrency.interrupt import is_interruptible_registered
    from ..conversation.control_commands import (
        conversation_request_interrupt_name,
        session_task_interrupt_name,
    )
    from ..conversation.run_claim import conversation_claim_interrupt_name
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from .background_resource_report import background_store_root, list_running_background_processes
    from .control_service import _bound_background_turn_is_running, _request_agent_for_scope

    unknown = ["cancel_delivered", "physical_exit", "terminal_committed", "capacity_released"]
    try:
        owner = _request_agent_for_scope(agent, scope)
        store = owner.conversation_store
        repo = getattr(getattr(owner, "subagents", None), "runtime_db", None)
        owner_home = str(Path(str(owner.home_paths.owner_home_dir)).expanduser().resolve(strict=False))
        running, errors = list_running_background_processes(background_store_root(owner_home, owner_home))
    except Exception:  # noqa: BLE001 - owner 或登记表读不出：全部按未证明
        return [(kind[:-1], target_id, unknown) for kind in ("roots", "turns", "processes") for target_id in acted[kind]]
    running_roots = {str(row.get("root_task_id") or "") for row in running}
    running_sessions = {str(row.get("session_id") or "") for row in running}
    pending = []
    frozen_claims = manifest.get("turn_claims", {})
    frozen_roots = {frozen_claims[turn][1]: frozen_claims[turn]
                    for turn in acted["turns"] if turn in frozen_claims}
    for task_id in acted["roots"]:
        missing = []
        try:
            link, error = store.tasks.load_report(task_id)
        except Exception:  # noqa: BLE001 - 任务链接读不出按未证明
            link, error = None, {"error_type": "unreadable"}
        frozen = frozen_roots.get(task_id)
        if error is not None or (frozen is None and link is not None and link.status == "active"):
            missing += ["cancel_delivered", "terminal_committed"]
        exec_active = False
        if frozen is not None and repo is None:
            pending.append(("root", task_id, unknown))
            continue
        if repo is not None:
            try:
                if frozen is None:
                    row = repo.main_agent_run_for_task(task_id) or repo.agent_run_for_run_id(task_id)
                    exec_active = row is not None and repo.has_active_exec_lock(str(row["agent_run_id"]))
                else:
                    _, _, run, attempt_id = frozen
                    attempt = repo.get_attempt(attempt_id)
                    lock = repo.get_agent_run_exec_lock(run)
                    if (attempt is None or attempt["agent_run_id"] != run
                            or attempt["status"] not in AGENT_RUN_TERMINAL_STATUSES):
                        if "terminal_committed" not in missing:
                            missing.append("terminal_committed")
                    exec_active = lock is not None and lock["attempt_id"] == attempt_id
            except Exception:  # noqa: BLE001 - 执行锁读不出时，根任务的退出证明不完整
                pending.append(("root", task_id, unknown))
                continue
        if (exec_active or errors or task_id in running_roots or _cleanup_unsettled(task_id)
                or is_interruptible_registered(conversation_request_interrupt_name(task_id))):
            missing += ["physical_exit", "capacity_released"]
        if missing:
            pending.append(("root", task_id, missing))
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
        if errors or session_id in running_sessions:
            pending.append(("process", session_id, ["physical_exit", "terminal_committed", "capacity_released"]))
    return pending


# LLM: 只包装本进程起的清理线程；替身或别的入口发起的清理不登记，证明回落到耐久事实。超出上限时先淘汰最早的已结束
#   结果，全部仍在清理时才淘汰最早的在途项：在途项一旦被淘汰，退出证明就看不到这次清理还没结束。
# 函数用途: 记下一个任务资源清理已经开始，供退出证明判断清理是否结束。
def note_cleanup_started(target_id: str) -> None:
    with _LOCK:
        _CLEANUPS[target_id] = None
        _CLEANUPS.move_to_end(target_id)
        while len(_CLEANUPS) > _STOP_CLEANUP_OUTCOME_LIMIT_RECORDS:
            settled = next((key for key, state in _CLEANUPS.items() if state is not None), None)
            if settled is None:
                _CLEANUPS.popitem(last=False)
            else:
                del _CLEANUPS[settled]


# LLM: T4-05：登记了却没能交给清理池（提交抛错，作业不会执行）时调用：在途项改记结束且未确认，不再占着在途名额；
#   退出证明照旧缺 physical_exit（未确认），不会因此被当成清理成功。
# 函数用途: 把一次登记了但没能启动的任务资源清理记为结束且未确认。
def note_cleanup_abandoned(target_id: str) -> None:
    with _LOCK:
        if target_id in _CLEANUPS and _CLEANUPS[target_id] is None:
            _CLEANUPS[target_id] = False


# LLM: T4-05：清理作业里漏出的异常原先随线程退出打到 threading.excepthook；改用池后 Future 无人读取，异常静默消失。
#   作为清理池 Future 的 done 回调记一条告警；清理状态已由 run_tracked_cleanup 的 finally 记成未确认，这里不改。
# 函数用途: 清理池作业结束时报告漏出的异常。
def report_cleanup_escape(future) -> None:
    error = None if future.cancelled() else future.exception()
    if error is not None:
        logger.warning("STOP_CLEANUP_FAILED %s", type(error).__name__, exc_info=error)


# 函数用途: 在清理线程里运行资源清理，并按清理报告记下是否全部确认。
def run_tracked_cleanup(target_id: str, cleanup: Callable[[], dict]) -> dict | None:
    confirmed = False
    report = None
    try:
        report = cleanup()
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
    return report


def _cleanup_unsettled(target_id: str) -> bool:
    with _LOCK:
        state = _CLEANUPS.get(target_id, _NO_CLEANUP)
    return state is not _NO_CLEANUP and state is not True


# LLM: 正面证据：只有本进程起的这次清理已结束且全部确认才为真；没登记（重启后、被淘汰）、仍在清理或未全部确认都为假，
#   调用方不能据耐久事实推断清理成功。
# 函数用途: 判断本进程登记的一次任务资源清理是否已全部确认。
def cleanup_confirmed(target_id: str) -> bool:
    with _LOCK:
        return _CLEANUPS.get(target_id) is True


# 类用途: 本进程对某个 spool 根的停止义务索引：缓存义务的登记时间、下次复查时间与连续未收敛次数，以及本进程放弃过、
#   不再补登记的义务（有界，见 abandon_stop_obligation）。
class _ObligationIndex:
    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.abandoned: OrderedDict[str, None] = OrderedDict()
        self.stamp: int | None = None
        self.dirty = True


def _root_key(paths) -> str:
    return str(Path(paths.root).resolve())


def _obligation_directory(paths) -> Path:
    return Path(paths.root) / _OBLIGATION_DIRECTORY


def _obligation_names(directory: Path) -> list[str]:
    try:
        with os.scandir(directory) as entries:
            return [entry.name for entry in entries if entry.name.endswith(".json") and not entry.name.startswith(".")]
    except FileNotFoundError:
        return []


def _counted(outcome: str) -> str:
    health_metrics.STOP_CONVERGENCE.add(outcome)
    return outcome


# 函数用途: 记一次停止回执的收敛结果（completed / pending / unconfirmed / redriven 等）。
def count_stop_outcome(outcome: str) -> None:
    _counted(outcome)


# LLM: 登记失败（容量、磁盘、权限）绝不抛给停止调用方；回执本身仍是权威，进行中的回执由 GET 与回执保留扫描补登记。
#   noted_at 只由补登记传入回执的冻结时刻，放弃期限仍从首次受理算起；首次登记缺省取当前时刻。
# 函数用途: 首次受理时登记一条停止义务并唤醒收敛车道。
def note_stop_obligation(paths, operation_id: str, *, noted_at: float | None = None) -> bool:
    try:
        directory = _obligation_directory(paths)
        path = directory / f"{operation_id}.json"
        now = time.time()
        anchor = now if noted_at is None else float(noted_at)
        if not path.exists():
            if len(_obligation_names(directory)) >= _STOP_OBLIGATION_LIMIT_RECORDS:
                _counted("obligation_capped")
                logger.warning("GATEWAY_STOP_OBLIGATION_CAPPED")
                return False
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_json_file_atomic_unlocked(path, {
                "schema_version": _OBLIGATION_SCHEMA, "operation_id": operation_id, "noted_at": anchor})
        with _LOCK:
            index = _INDEXES.get(_root_key(paths))
            if index is not None:
                index.records[operation_id] = {"noted_at": anchor, "next_check_at": now, "checks": 0}
        _wake(paths)
        _counted("obligation_noted")
        return True
    except Exception:  # noqa: BLE001 - 义务登记失败不影响停止本身
        logger.warning("GATEWAY_STOP_OBLIGATION_NOTE_FAILED", exc_info=True)
        _counted("obligation_unavailable")
        return False


# LLM: 义务文件只是车道的发现入口：已存在时只做一次 stat，不重置退避；缺失（登记失败、两次写之间崩溃、曾达上限）时
#   补上，登记时间用调用方给的回执冻结时刻，补登记不会重开收敛期限。本进程放弃过的义务不再补登记，否则卡住的回执会
#   "放弃→补登记→再放弃"无界循环；先查文件再查放弃记录，与放弃时先记录再删文件配合。调用方只在回执仍是带清单的
#   进行中 stop 时调用。
# 函数用途: 为仍进行中的 stop 回执补登记缺失的停止义务，返回是否补登记成功。
def restore_stop_obligation(paths, operation_id: str, *, noted_at: float | None = None) -> bool:
    try:
        if (_obligation_directory(paths) / f"{operation_id}.json").exists():
            return False
        key = _root_key(paths)
    except OSError:
        return False
    with _LOCK:
        index = _INDEXES.get(key)
        if index is not None and operation_id in index.abandoned:
            return False
    restored = note_stop_obligation(paths, operation_id, noted_at=noted_at)
    if restored:
        _counted("obligation_restored")
    return restored


def _wake(paths) -> None:
    with _LOCK:
        callbacks = tuple(_WAKERS.get(_root_key(paths), ()))
    for callback in callbacks:
        try:
            callback()
        except Exception:  # noqa: BLE001 - 唤醒失败由车道节拍兜底
            logger.warning("GATEWAY_STOP_OBLIGATION_WAKE_FAILED", exc_info=True)


# 函数用途: 由收敛车道启动时登记唤醒回调，返回注销函数。
def register_stop_obligation_waker(paths, callback: Callable[[], object]) -> Callable[[], None]:
    key = _root_key(paths)
    with _LOCK:
        _WAKERS.setdefault(key, set()).add(callback)

    def unregister() -> None:
        with _LOCK:
            callbacks = _WAKERS.get(key)
            if callbacks is not None:
                callbacks.discard(callback)
                if not callbacks:
                    _WAKERS.pop(key, None)

    return unregister


# LLM: 目录 mtime 未变且本进程没有新登记时只做一次 stat；有变化才补读新出现的义务（重启后的旧义务一律立即到期）。
#   返回按到期先后排的至多一页 operation_id，以及距下一条未到期义务的秒数（账空时 None）。
# 函数用途: 取停止义务里已到期的有界工作页。
def due_stop_obligations(paths, *, now: float | None = None) -> tuple[list[str], float | None]:
    directory = _obligation_directory(paths)
    key = _root_key(paths)
    with _LOCK:
        index = _INDEXES.setdefault(key, _ObligationIndex())
    try:
        stamp = directory.stat().st_mtime_ns
    except FileNotFoundError:
        stamp = None
    current = time.time() if now is None else now
    with _LOCK:
        rescan = index.dirty or stamp != index.stamp
        if rescan:
            # 先清标记再列目录：列目录之后才到的登记会重新置位，下一步补读。
            index.dirty = False
            index.stamp = stamp
            known = set(index.records)
    if rescan:
        names = {name[:-5] for name in _obligation_names(directory)} if stamp is not None else set()
        fresh = {}
        for operation_id in sorted(names - known):
            noted_at = _read_obligation(directory / f"{operation_id}.json", operation_id)
            if noted_at is None:
                (directory / f"{operation_id}.json").unlink(missing_ok=True)
                continue
            fresh[operation_id] = {"noted_at": noted_at, "next_check_at": current, "checks": 0}
        with _LOCK:
            for operation_id in known - names:
                index.records.pop(operation_id, None)
            for operation_id, record in fresh.items():
                index.records.setdefault(operation_id, record)
    with _LOCK:
        items = list(index.records.items())
    due = sorted((float(record["next_check_at"]), operation_id) for operation_id, record in items
                 if float(record["next_check_at"]) <= current)
    return [operation_id for _at, operation_id in due[:_STOP_OBLIGATION_PAGE_RECORDS]], _next_wait(
        [record for _operation_id, record in items], current)


def _read_obligation(path: Path, operation_id: str) -> float | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("GATEWAY_STOP_OBLIGATION_UNREADABLE")
        return None
    noted_at = value.get("noted_at") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or value.get("schema_version") != _OBLIGATION_SCHEMA
            or value.get("operation_id") != operation_id or type(noted_at) not in (int, float)):
        logger.warning("GATEWAY_STOP_OBLIGATION_UNREADABLE")
        return None
    return float(noted_at)


def _next_wait(records, now: float) -> float | None:
    times = [float(record["next_check_at"]) for record in records]
    return max(0.0, min(times) - now) if times else None


# 函数用途: 返回本进程索引里距下一条到期义务的秒数（不做 IO；账空时 None）。
def next_stop_obligation_seconds(paths, *, now: float | None = None) -> float | None:
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        records = None if index is None else list(index.records.values())
    if records is None:
        return None
    return _next_wait(records, time.time() if now is None else now)


# 函数用途: 停止回执已收成非进行中状态（或已不归本账负责）时删除该义务。
def settle_stop_obligation(paths, operation_id: str) -> None:
    (_obligation_directory(paths) / f"{operation_id}.json").unlink(missing_ok=True)
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        if index is not None:
            index.records.pop(operation_id, None)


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
# 函数用途: 推迟一条停止义务（间隔按连续次数翻倍并封顶），返回 (连续失败次数, 是否应放弃)。
def defer_stop_obligation(paths, operation_id: str, *, now: float | None = None,
                          failed: bool = False) -> tuple[int, bool]:
    current = time.time() if now is None else now
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        record = None if index is None else index.records.get(operation_id)
        if record is None:
            return 0, False
        checks = int(record["checks"]) + 1
        failures = int(record.get("failures", 0)) + 1 if failed else 0
        index.records[operation_id] = dict(
            record, checks=checks, failures=failures,
            next_check_at=current + min(_STOP_CHECK_MAX_SECONDS, _STOP_CHECK_BASE_SECONDS * (2 ** (checks - 1))))
    expired = current >= float(record["noted_at"]) + STOP_CONVERGENCE_DEADLINE_SECONDS
    return failures, failures >= _STOP_OBLIGATION_FAILURE_LIMIT_COUNT and expired


# LLM: /status 的停止水位（S0-5 表中的“收尾与停止”一行）：只读本进程索引与计数，不做 IO、不持业务锁。索引还没建
#   （本进程没有收敛车道）时义务相关字段为 None，不用 0 冒充。
# 函数用途: 汇总未结停止义务数、最老义务时长与收敛计数。
def stop_watermark() -> dict:
    with _LOCK:
        loaded = bool(_INDEXES)
        records = [record for index in _INDEXES.values() for record in index.records.values()]
    now = time.time()
    watermark = {"instrumented": True, "counts": health_metrics.STOP_CONVERGENCE.snapshot(),
                 "open_obligations": None, "oldest_open_seconds": None, "next_check_seconds": None}
    if loaded:
        watermark.update(
            open_obligations=len(records),
            oldest_open_seconds=round(max((now - float(record["noted_at"]) for record in records), default=0.0), 3),
            next_check_seconds=_next_wait(records, now),
        )
    return watermark
