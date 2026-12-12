# LLM: 父等待补偿独立实时扫描并只复制匹配者；保留原列表异常及best-effort坏行合同，不跨阶段冻结。
# 模块用途: 管理直属父子等待与唤醒，减少空闲巡检复制但不改变canonical裁决。
from __future__ import annotations

"""LLM: Own the recursive parent-child wait contract for every subagent depth.
Completion handoff content comes from the shared read-only payload projection;
keep this module responsible for wait markers and direct-parent wake decisions.

模块用途: 子代理与孙代理主动让出时登记等待；任一新结果可唤醒直属父级，不等待最慢兄弟。
交接正文复用只读投影，本模块只负责等待和唤醒状态。
"""

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from ..contracts.subagent_completion import COMPLETION_LESSON_COUNT, completion_lesson_facts
from ..runtime_errors import RecoverableRuntimeError
from .model_capabilities import CAPABILITY_REQUEST_OPEN_STATUS
from .models import (
    SUBAGENT_ENDED_STATUSES,
    SUBAGENT_FAILURE_STATUSES,
    SubAgentTask,
    TaskStatus,
    task_has_ended_status,
    task_status_in,
)
from .runner_completion_payload import completion_handoff_payload

# LLM: 交接正文只读共享投影；等待标记和唤醒裁决仍由本模块持有。
# 模块用途: 引用统一完成信封，避免各层父代理各自拼接不同正文。
DIRECT_CHILD_WAIT_ATTR = "direct_child_wait"
_WAIT_SCHEMA_VERSION = "direct-child-wait.v1"
# 直接父上下文最多保留的子任务条数；防止上下文列表无限增长。
_CONTEXT_CHILD_COUNT = 12
# 直接父上下文最多保留的请求条数；只保留最近的请求，防止上下文膨胀。
_CONTEXT_REQUEST_COUNT = 3


# LLM: This decision is derived only from canonical task ids/statuses and the
# durable wait marker; callers must not infer resume from child prose.
# 类用途: 表示一次孩子事件是否应该叫醒直属父级。
@dataclass(frozen=True)
class DirectParentResumeDecision:
    parent_run_id: str = ""
    marker_found: bool = False
    should_resume: bool = False
    reason: str = ""
    active_run_ids: tuple[str, ...] = ()
    terminal_run_ids: tuple[str, ...] = ()
    attention_run_ids: tuple[str, ...] = ()
    missing_run_ids: tuple[str, ...] = ()


# LLM: Persist only exact direct-child ids that are still non-terminal. The
# marker suppresses generic orphan redispatch until a child lifecycle edge.
# 函数用途: 父代理自然让出时登记仍活跃的孩子，不因创建直接暂停执行。
def mark_parent_waiting_for_direct_children(
    manager: Any,
    parent_run_id: str,
    child_run_ids: list[str] | tuple[str, ...] | None = None,
    *,
    observed_children: dict[str, dict[str, object]] | None = None,
) -> tuple[str, ...]:
    parent_id = str(parent_run_id or "").strip()
    if manager is None or not parent_id:
        return ()
    waiting: list[str] = []

    # LLM: 仅在 canonical 父状态锁内登记等待，不覆盖并发工具进度或显式停止。
    # 函数用途: 用最新的父子关系创建精确等待记录。
    def update(parent: Any) -> None:
        if not task_has_ended_status(parent):
            waiting.extend(_mark_parent_wait_state(manager, parent, child_run_ids, observed_children))

    try:
        manager.mutate(parent_id, update)
    except (FileNotFoundError, TypeError, ValueError):
        return ()
    return tuple(waiting)


# LLM: 由持有父状态锁的入口调用，只写等待字段；读取子状态不将正文解释为完成。
# 函数用途: 汇总仍活跃的直属孩子，并记录父级已看到的提醒，供下一次事件释放等待。
def _mark_parent_wait_state(
    manager: Any, parent: Any, child_run_ids: object,
    observed_children: dict[str, dict[str, object]] | None,
) -> tuple[str, ...]:
    parent_id = str(parent.id)
    attrs = dict(getattr(parent, "attributes", {}) or {})
    previous = _wait_record(parent)
    candidate_ids = _unique_ids(
        [
            *list(previous.get("run_ids") or []),
            *list(child_run_ids or []),
            *([] if child_run_ids is not None else list(getattr(parent, "child_ids", []) or [])),
        ]
    )
    active_ids: list[str] = []
    notice_keys: dict[str, str] = {}
    capability_keys: dict[str, str] = {}
    for child_id in candidate_ids:
        child, keep_active = _load_child_or_keep_active(manager, parent_id, child_id, parent=parent)
        if keep_active:
            active_ids.append(child_id)
            continue
        if child is None:
            continue
        status = str(getattr(child, "status", ""))
        observed = observed_children.get(child_id, {}) if observed_children is not None else None
        unseen_terminal = (
            observed is not None and observed.get("status") != status
            and (status == TaskStatus.DONE.value or _child_requires_immediate_parent_attention(child, status))
        )
        if task_status_in(status, SUBAGENT_ENDED_STATUSES) and not unseen_terminal:
            continue
        active_ids.append(child_id)
        # 模型尚未见到的终态/提醒必须留在这次等待里，由下一事件片处理，不能被登记动作吞掉。
        notice = observed.get("activity_diagnostic", {}) if observed is not None else current_activity_diagnostic(child)
        notice_keys[child_id] = str(notice.get("notice_key") or "") if isinstance(notice, dict) else ""
        capability_keys[child_id] = str(
            observed.get("capability_notice_key") or "" if observed is not None
            else direct_child_capability_facts(child)["capability_notice_key"])
    if not active_ids:
        if attrs.pop(DIRECT_CHILD_WAIT_ATTR, None) is not None:
            parent.attributes = attrs
        return ()
    now = time.time()
    attrs[DIRECT_CHILD_WAIT_ATTR] = {
        "schema_version": _WAIT_SCHEMA_VERSION,
        "state": "waiting",
        "run_ids": active_ids,
        "created_at": float(previous.get("created_at") or now),
        "updated_at": now,
        "activity_notice_keys": notice_keys,
        "capability_notice_keys": capability_keys,
    }
    parent.attributes = attrs
    return tuple(active_ids)


# LLM: Dispatch may read only this typed marker; it must not inspect goals,
# summaries, or phrases such as "waiting for children".
# 函数用途: 判断一个 PENDING 父代理是否正在合法等孩子，避免被孤儿恢复器误启。
def parent_wait_blocks_dispatch(task: object) -> bool:
    marker = _wait_record(task)
    return marker.get("state") == "waiting" and bool(_unique_ids(marker.get("run_ids")))


# LLM: A real user message is an explicit control event that may wake this exact
# logical parent before its children finish. Clear only the typed wait marker in
# one canonical mutation; child identities and their durable work keep running,
# and the next parent slice may mark the remaining active children again.
# 函数用途: 用户从代理详情页插话时解除“等待直属孩子”，让同一个父代理立即处理消息。
def release_parent_wait_for_user_guidance(
    manager: Any,
    parent_run_id: str,
) -> tuple[str, ...]:
    parent_id = str(parent_run_id or "").strip()
    if manager is None or not parent_id:
        return ()
    released_run_ids: list[str] = []

    # LLM: The reducer runs under the manager's canonical state guard. It may
    # mutate only the wait marker and must never stop, complete, or rewrite a
    # child from this parent-side control edge.
    # 函数用途: 在锁内复读最新父任务并精确删掉等待标记。
    def release(parent: object) -> None:
        if task_has_ended_status(parent):
            return
        marker = _wait_record(parent)
        run_ids = _unique_ids(marker.get("run_ids"))
        if marker.get("state") != "waiting" or not run_ids:
            return
        attrs = dict(getattr(parent, "attributes", {}) or {})
        attrs.pop(DIRECT_CHILD_WAIT_ATTR, None)
        parent.attributes = attrs
        released_run_ids.extend(run_ids)

    try:
        manager.mutate(parent_id, release)
    except (FileNotFoundError, TypeError, ValueError):
        return ()
    return tuple(released_run_ids)


# LLM: 任一新 DONE、失败或外部取消只解除直属父级的等待；父级执行仍受原 session/attempt 门保护。
#   父级自己取消的孩子不制造额外唤醒，控制来源读取耐久字段而非正文。
# 函数用途: 让已完成结果及时被整合，不把快孩子扣到所有兄弟完成。
def reconcile_parent_wait_for_child(
    manager: Any,
    child_run_id: str,
) -> DirectParentResumeDecision:
    child_id = str(child_run_id or "").strip()
    if not child_id:
        return DirectParentResumeDecision(reason="missing_child_id")
    try:
        child = manager.load(child_id)
    except (FileNotFoundError, TypeError, ValueError):
        return DirectParentResumeDecision(reason="child_not_found")
    parent_id = str(getattr(child, "parent_id", "") or "").strip()
    if not parent_id:
        return DirectParentResumeDecision(reason="root_parent")
    try:
        parent = manager.load(parent_id)
    except (FileNotFoundError, TypeError, ValueError):
        return DirectParentResumeDecision(parent_run_id=parent_id, reason="parent_not_found")
    if _load_exact_direct_child(manager, parent_id, child_id, parent=parent) is None:
        return DirectParentResumeDecision(parent_run_id=parent_id, reason="child_scope_mismatch")
    return _reconcile_parent_wait(manager, parent_id)


# LLM: 只读本进程模型调用准入的关门事实，不读文本、不改状态。
# 函数用途: 判断宿主是否已进入停机结清、不再接新的模型调用。
def _host_stopping() -> bool:
    from ..contracts.model_call_ledger import model_call_admission_closure

    return model_call_admission_closure() is not None


# LLM: 先筛选等待标记再复制；逐文件load_errors仍best-effort，列表自身抛错才返回原unavailable合同。
# 函数用途: 按需补偿父子唤醒，保留扫描失败与健康无等待的区别。
def reconcile_all_parent_waits(manager: Any) -> dict[str, object]:
    from .manager import select_manager_runs

    checked = 0
    released: list[str] = []
    try:
        tasks = select_manager_runs(manager, parent_wait_blocks_dispatch)
    except Exception as exc:
        return {"ok": False, "state": "unavailable", "checked": None, "released": 0,
                "released_run_ids": [], "error_code": "PARENT_WAIT_LOAD_ERROR", "error_type": type(exc).__name__}
    for task in tasks:
        if not parent_wait_blocks_dispatch(task):
            continue
        checked += 1
        decision = _reconcile_parent_wait(manager, str(getattr(task, "id", "") or ""))
        if decision.should_resume:
            released.append(decision.parent_run_id)
    return {
        "ok": True,
        "state": "available",
        "checked": checked,
        "released": len(released),
        "released_run_ids": released,
    }


# LLM: The resumed parent receives bounded host facts for direct children only;
# full model responses and hidden reasoning remain in referenced archives.
# 函数用途: 把直属孩子的状态、结果引用和权限申请放进父级新回合上下文。
def direct_children_context_payload(manager: Any, parent_run_id: str) -> dict[str, object]:
    parent_id = str(parent_run_id or "").strip()
    if not parent_id:
        return {}
    try:
        parent = manager.load(parent_id)
    except (FileNotFoundError, TypeError, ValueError):
        return {}
    children = []
    for child_id in _unique_ids(getattr(parent, "child_ids", []) or []):
        child = _load_exact_direct_child(manager, parent_id, child_id, parent=parent)
        if child is not None:
            children.append(child)
    children.sort(
        key=lambda item: float(getattr(item, "created_at", 0.0) or 0.0)
    )
    rows = [_direct_child_context_row(item) for item in children[-_CONTEXT_CHILD_COUNT:]]
    active_ids = [
        str(getattr(item, "id", "") or "")
        for item in children
        if not task_status_in(getattr(item, "status", ""), SUBAGENT_ENDED_STATUSES)
    ]
    attention_ids = [
        str(getattr(item, "id", "") or "")
        for item in children
        if task_status_in(getattr(item, "status", ""), SUBAGENT_FAILURE_STATUSES)
    ]
    counts: dict[str, int] = {}
    for item in children:
        status = str(getattr(item, "status", "") or "UNKNOWN").strip().upper()
        counts[status] = counts.get(status, 0) + 1
    return {
        "schema_version": "direct-children-context.v2",
        "parent_run_id": parent_id,
        "total": len(children),
        "counts": counts,
        "all_terminal": bool(children) and not active_ids,
        "active_run_ids": active_ids,
        "attention_run_ids": attention_ids,
        "items": rows,
    }


# LLM: Reconciliation clears the marker only when the parent is eligible for
# one event-driven slice; its next slice re-marks any children still active.
#   宿主停机已关闭本进程模型调用准入（contracts.model_call_ledger.model_call_admission_closure）时，要续跑的父级既不释放
#   等待标记也不续跑（reason=host_shutdown）：本进程里启动的父级第一次调用就会被拒、白占尝试次数，还会逐层往上传；
#   保留 PENDING + 等待标记，重启后的等待调和照常续上。父级已结束时照旧释放。改动同步 test_gateway_model_call_shutdown_settlement。
# 函数用途: 核对一个父级的精确等待记录并在需要反应时释放它。
def _reconcile_parent_wait(
    manager: Any,
    parent_run_id: str,
) -> DirectParentResumeDecision:
    parent_id = str(parent_run_id or "").strip()
    try:
        parent = manager.load(parent_id)
    except (FileNotFoundError, TypeError, ValueError):
        return DirectParentResumeDecision(parent_run_id=parent_id, reason="parent_not_found")
    marker = _wait_record(parent)
    run_ids = _unique_ids(marker.get("run_ids"))
    if not run_ids:
        return DirectParentResumeDecision(parent_run_id=parent_id, reason="no_wait_marker")
    active: list[str] = []
    terminal: list[str] = []
    completed: list[str] = []
    attention: list[str] = []
    missing: list[str] = []
    for child_id in run_ids:
        child, keep_active = _load_child_or_keep_active(manager, parent_id, child_id, parent=parent)
        if keep_active:
            active.append(child_id)
            continue
        if child is None:
            missing.append(child_id)
            attention.append(child_id)
            continue
        status = str(getattr(child, "status", "") or "").strip()
        if _child_requires_immediate_parent_attention(child, status):
            terminal.append(child_id)
            attention.append(child_id)
        elif task_status_in(status, SUBAGENT_ENDED_STATUSES):
            terminal.append(child_id)
            if status == TaskStatus.DONE.value:
                completed.append(child_id)
        else:
            active.append(child_id)
            capability_key = direct_child_capability_facts(child)["capability_notice_key"]
            if capability_key and capability_key != (marker.get("capability_notice_keys") or {}).get(child_id):
                attention.append(child_id)
            notice = current_activity_diagnostic(child)
            seen_notices = marker.get("activity_notice_keys") or {}
            if (
                notice.get("state") == "quiet"
                and notice.get("notice_key")
                and notice["notice_key"] != seen_notices.get(child_id)
            ):
                if child_id not in attention:
                    attention.append(child_id)
    parent_terminal = task_has_ended_status(parent)
    should_resume = not parent_terminal and (bool(attention or completed) or not active)
    reason = (
        "parent_terminal"
        if parent_terminal
        else "child_attention_required"
        if attention
        else "all_direct_children_terminal"
        if not active
        else "direct_child_completed"
        if completed
        else "siblings_still_active"
    )
    if should_resume and not parent_terminal and _host_stopping():
        should_resume, reason = False, "host_shutdown"
    if should_resume or parent_terminal:
        released = False

        # LLM: 只消费刚核对过的 marker，锁内保留并发进度与控制；两个孩子同时结束只有一个释放者。
        # 函数用途: 原子解除本次等待，不能删掉父代理刚登记的新一批等待。
        def release(current: Any) -> None:
            nonlocal released
            if _wait_record(current) != marker:
                return
            attrs = dict(getattr(current, "attributes", {}) or {})
            attrs.pop(DIRECT_CHILD_WAIT_ATTR, None)
            current.attributes = attrs
            released = not task_has_ended_status(current)

        manager.mutate(parent_id, release)
        should_resume = should_resume and released
        if not released and not parent_terminal:
            reason = "wait_changed"
    return DirectParentResumeDecision(
        parent_run_id=parent_id,
        marker_found=True,
        should_resume=should_resume,
        reason=reason,
        active_run_ids=tuple(active),
        terminal_run_ids=tuple(terminal),
        attention_run_ids=tuple(attention),
        missing_run_ids=tuple(missing),
    )


# LLM: CANCELLED is normally a parent-owned handled terminal state and must not
# create a duplicate wake. The exact `user_agent_control` source is different:
# an outside user changed the sleeping parent's child set, so the parent must
# observe that event immediately even while siblings remain active. Keeping the
# source in canonical attributes also lets periodic recovery repair a crash
# between cancellation and delivery.
# 函数用途: 区分父代理自己取消和用户从 TUI 停止；只有后者与真实失败一样要求父级立即处理。
def _child_requires_immediate_parent_attention(child: object, status: str) -> bool:
    if task_status_in(status, SUBAGENT_FAILURE_STATUSES):
        return True
    if not task_status_in(status, {TaskStatus.CANCELLED.value}):
        return False
    attrs = getattr(child, "attributes", {}) or {}
    cancel_record = attrs.get("cancel_subagents") if isinstance(attrs, dict) else None
    if not isinstance(cancel_record, dict):
        return False
    return str(cancel_record.get("source") or "").strip() == "user_agent_control"


# LLM: Context rows expose bounded durable fields and refs, never raw prompts or
# unrestricted response bodies.
# 函数用途: 把单个直属孩子整理成父级可读的小型事实包。
def _direct_child_context_row(task: object) -> dict[str, object]:
    capability = direct_child_capability_facts(task)
    handoff = completion_handoff_payload(task)
    return {
        "run_id": str(getattr(task, "id", "") or ""),
        "status": str(getattr(task, "status", "") or ""),
        "turn_end_reason": str(getattr(task, "turn_end_reason", "") or ""),
        "failure_type": str(getattr(task, "failure_type", "") or ""),
        "goal": str(getattr(task, "goal", "") or "")[:500],
        "latest_summary": str(
            getattr(task, "latest_summary", "") or getattr(task, "result", "") or ""
        )[:600],
        "artifact_refs": list(getattr(task, "artifact_refs", []) or [])[:8],
        "evidence_refs": list(getattr(task, "evidence_refs", []) or [])[:8],
        **handoff,
        "activity_diagnostic": current_activity_diagnostic(task),
        **capability,
    }


def direct_child_capability_facts(task: object) -> dict[str, object]:
    """从当前执行的原申请账投影未决事实；指纹只用于已见去重，不授予能力。"""
    requests = []
    request_ids = []
    revocations = {g.request_scope["replacement_request_id"]: g.request_scope["revoked_reason_code"]
                   for g in getattr(task, "capability_grants", ()) if getattr(g, "request_scope", None)
                   and g.request_scope.get("replacement_request_id")
                   and g.request_scope.get("revoked_reason_code")}
    for request in list(getattr(task, "capability_requests", []) or []):
        if (getattr(request, "status", None) != CAPABILITY_REQUEST_OPEN_STATUS
                or str(getattr(request, "from_run_id", "")) != str(getattr(task, "id", ""))):
            continue
        request_id = str(getattr(request, "id", "") or "")
        if not request_id:
            continue
        request_ids.append(request_id)
        if len(requests) >= _CONTEXT_REQUEST_COUNT:
            continue
        requests.append(
            {
                "request_id": request_id,
                **({"reason_code": revocations[request_id]} if request_id in revocations else {}),
                "capability_type": str(getattr(request, "capability_type", "") or ""),
                "needed_capability": str(getattr(request, "needed_capability", "") or "")[:300],
                "tools": list(getattr(request, "requested_tools", []) or [])[:8],
                "skills": list(getattr(request, "requested_skills", []) or [])[:8],
                "path_scope": list(getattr(request, "path_scope", []) or [])[:8],
            }
        )
    key = (hashlib.sha256(json.dumps(sorted(set(request_ids)), separators=(",", ":")).encode()).hexdigest() if request_ids else "")
    return {
        "capability_notice_key": key,
        "open_capability_request_count": len(set(request_ids)),
        "open_capability_requests": requests,
    }


# LLM: 诊断是 exact attempt 的有界展示/模型事实，不是运行终态；通知回执等内部字段不进入模型。
# 函数用途: 主子页面与模型只读取当前执行代的阶段提醒，旧 attempt 不污染新一轮。
def current_activity_diagnostic(task: object) -> dict[str, object]:
    notice = (getattr(task, "attributes", {}) or {}).get("runtime_activity_diagnostic")
    if not isinstance(notice, dict) or notice.get("schema_version") != "subagent-activity-diagnostic.v1":
        return {}
    if notice.get("attempt_id") != str(getattr(task, "runner_active_attempt_id", "") or ""):
        return {}
    if str(getattr(task, "status", "") or "") != "RUNNING":
        return {}
    return {k: v for k, v in notice.items() if k != "notified"}


# LLM: A direct child must match both opaque id and canonical parent_id.
# 函数用途: 读取一个直属孩子，拒绝跨树或跨层误绑。
def _load_child_or_keep_active(
    manager: Any,
    parent_run_id: str,
    child_run_id: str,
    *,
    parent: object,
) -> tuple[object | None, bool]:
    """加载直属孩子记录；遇到短暂存储/索引争用时按仍活跃保守处理，避免误判失踪。"""
    try:
        return _load_exact_direct_child(manager, parent_run_id, child_run_id, parent=parent), False
    except (OSError, TimeoutError, sqlite3.Error):
        return None, True
    except RecoverableRuntimeError as error:
        if str(getattr(error, "error_code", "") or "").strip() != "SUBAGENT_RUN_INDEX_UNAVAILABLE":
            raise
        return None, True


def _load_exact_direct_child(manager: Any, parent_run_id: str, child_run_id: str, *, parent: object) -> object | None:
    try:
        child = manager.load(str(child_run_id or "").strip())
    except (FileNotFoundError, TypeError, ValueError):
        return None
    return child if str(getattr(parent, "id", "")) == parent_run_id and direct_child_scope_matches(parent, child) else None


def direct_child_scope_matches(parent: object, child: object) -> bool:
    """等待与运行时投影共用原直属身份，不让跨用户或跨树记录成为提醒来源。"""
    parent_id = str(getattr(parent, "id", "") or "").strip()
    return bool(parent_id and str(getattr(child, "parent_id", "") or "").strip() == parent_id
        and str(getattr(child, "owner", "")) == str(getattr(parent, "owner", ""))
        and str(getattr(child, "root_id", "")) == str(getattr(parent, "root_id", "") or parent_id))


# 自然收口、取消与补投共用的直属经验交接，不递归加载下级正文。
def _lesson_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def terminal_lessons(task: SubAgentTask, lessons: list, children: dict[str, SubAgentTask]) -> dict:
    """只计已知经验条数；未结束、读不到的来源另计，留给点名补读。"""
    own = list(dict.fromkeys(text for value in lessons if isinstance(value, str) and (text := value.strip())))
    merged = own.copy()
    keys = [_lesson_key(text) for text in own]
    seen = set(keys)
    sources = []
    omitted = pending = 0
    truncated = False
    for child_id in dict.fromkeys(task.child_ids):
        child = children.get(child_id)
        if child is not None and not direct_child_scope_matches(task, child):
            continue
        if child is None or not task_has_ended_status(child):
            pending += 1
            sources.append(child_id)
            continue
        source = child.attributes.get("completion_lessons")
        facts = completion_lesson_facts(source)
        if not facts:
            continue
        sources.append(child.id)
        pending += facts.get("lesson_sources_pending", 0)
        omitted += facts.get("lessons_omitted", 0)
        truncated |= facts.get("lessons_truncated") is True
        fingerprints = source.get("lesson_keys")
        for index, text in enumerate(facts["lessons"]):
            key = (fingerprints[index] if isinstance(fingerprints, list) and index < len(fingerprints)
                   and isinstance(fingerprints[index], str) else _lesson_key(text))
            if key in seen:
                continue
            seen.add(key)
            if len(merged) < COMPLETION_LESSON_COUNT:
                merged.append(text)
                keys.append(key)
            else:
                omitted += 1
    if not merged and not pending and not truncated:
        return {}
    payload = {"lessons": merged, "lesson_keys": keys[:COMPLETION_LESSON_COUNT]}
    if sources:
        payload.update(lessons_own_count=len(own), lesson_child_ids=sources)
    if pending:
        payload["lesson_sources_pending"] = pending
    if pending or omitted or truncated:
        payload.update(lessons_total=len(merged) + omitted, lessons_truncated=True)
    return payload


def terminal_snapshot(payload: dict) -> dict:
    """摘要仅用于跨级按完整正文去重，不属于模型可见字段。"""
    preview = completion_lesson_facts(payload)
    if preview:
        preview["lesson_keys"] = payload.get("lesson_keys", [])
    return preview


# LLM: Read only the current schema marker; malformed or legacy values fail
# closed as no wait authority.
# 函数用途: 从任务 attributes 中读取标准的直属孩子等待记录。
def _wait_record(task: object) -> dict[str, object]:
    attrs = getattr(task, "attributes", {}) or {}
    marker = attrs.get(DIRECT_CHILD_WAIT_ATTR) if isinstance(attrs, dict) else None
    if not isinstance(marker, dict) or marker.get("schema_version") != _WAIT_SCHEMA_VERSION:
        return {}
    return marker


# LLM: Normalize opaque ids without inventing aliases or interpreting prose.
# 函数用途: 对子代理 id 去空白、去重并保持原顺序。
def _unique_ids(values: object) -> list[str]:
    if not isinstance(values, list | tuple | set):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        selected = str(value or "").strip()
        if not selected or selected in seen:
            continue
        seen.add(selected)
        result.append(selected)
    return result


__all__ = [
    "DIRECT_CHILD_WAIT_ATTR",
    "DirectParentResumeDecision",
    "current_activity_diagnostic",
    "direct_children_context_payload",
    "direct_child_capability_facts",
    "direct_child_scope_matches",
    "mark_parent_waiting_for_direct_children",
    "parent_wait_blocks_dispatch",
    "release_parent_wait_for_user_guidance",
    "reconcile_all_parent_waits",
    "reconcile_parent_wait_for_child",
]
