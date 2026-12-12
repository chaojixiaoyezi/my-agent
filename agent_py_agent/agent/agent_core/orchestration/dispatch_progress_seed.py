"""create_subagents 派工时把子代理与 task_progress 结构化关联。

派工是模型自己声明的计划——显式 covers 沿用已有清单项，未绑定的真实子代理才按 run id
落成 in_progress 账本，
不猜任务类型、不外加固定收口步骤或数量配额。是否还要整合、验证、调查或直接汇报，
由主代理依据用户目标和当前事实自主决定。种子失败绝不影响派工本身。

covers 绑定侧(P1 + P-bigbuild)也在本模块:绑定回执(dispatch_coverage_binding)、清单账本
的主账本回落(_binding_ledger_targets:子/孙代理派工现场也看得到任务主清单 open 项)。
主代理读账时只用 canonical DONE、lineage 和调用方显式提交的 covers id 更新对应进度；
不读取 goal/summary/artifact 正文，不承担任务完成判断。
"""

from __future__ import annotations

import json
import logging
import os
import stat
from collections import OrderedDict
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Any

from ...common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ...runtime_context import current_subagent_run_id
from ...subagents.models import (
    SUBAGENT_FAILURE_STATUSES,
    SUBAGENT_HANDLED_TERMINAL_STATUSES,
    TaskStatus,
    task_status_in,
)
from ...task_progress import (
    progress_path,
    read_task_progress,
    task_progress_display_identity,
    task_progress_display_items,
    task_progress_status_is_closed,
    with_task_progress_display_plan,
    write_task_progress,
)
from ..runtime.task_identity import (
    durable_task_id,
    progress_display_generation_id,
    progress_ledger_id,
)

# 派活进度种子最多同时打开的目标数，防并发目标过多。
_MAX_BINDING_OPEN_TARGET_COUNT = 24

# 子代理进度缓存最多保留的规范状态数，按 owner 和路径独立计键，只存 UTF-8 字节。
_CANONICAL_PROGRESS_CACHE_MAX_COUNT = 1024
# 大状态仍可参与进度对账，限制单条常驻的源文件字节数。
_CANONICAL_PROGRESS_CACHE_MAX_ITEM_BYTES = 64 * 1024
_canonical_progress_cache: OrderedDict[
    tuple[Path, Path],
    tuple[tuple[int, int, int, int, int], bytes],
] = OrderedDict()
_canonical_progress_cache_lock = Lock()

DISPATCH_SEED_NOTE = (
    "已把派工与 task_progress 结构化关联；有 covers 的子代理沿用原清单项，"
    "其余子代理按真实 run_id 登记为独立待办，不会关闭现有计划项。"
    "子代理终态会按精确 run_id/covers id 回写；后续如何整合、验证或汇报由当前代理依据目标决定。"
)

COVERS_BINDING_NOTE = (
    "covers 是可选的精确进度映射。凡 child 原样承接一个仍 open 的清单项，都应在对应 item "
    '带 covers=[该项 id](如 covers:["req-03"]);DONE 后系统会按 exact id 打勾。只有额外工作或关系不能'
    "确定时才省略；未绑定 child 完成后，父级仍要用 task_progress 按原 exact id 更新已经由证据证实完成"
    "的计划项。返工已关闭项时，先用 "
    "task_progress 将原 id 以 correction=true 重开为 in_progress，再绑定原 id；也可以省略 covers，让该 "
    "child 按真实 run_id 成为独立进度项。绝不能拿无关的下一个 open id 顶替。"
)

COVERS_UNKNOWN_NOTE = (
    "unknown_covers_ids 里的 id 在当前 task_progress items/coverage.targets 清单里不存在,绑定不会生效;"
    "用 task_progress(action=read) 查正确的清单项 id 后重绑。"
)

COVERS_PARENT_LEDGER_UNKNOWN_NOTE = (
    "unknown_covers_ids 里的 id 在任务主清单(ledger_run_id 那本账)里不存在,绑定不会生效;"
    '用 task_progress(action=read, run_id=ledger_run_id 的值) 查正确的清单项 id 后重绑。'
)

PLANNED_DISPATCH_CONTRACT_VERSION = "planned_dispatch.v3"


def seed_dispatch_task_progress(agent: object, tasks: list) -> dict[str, Any] | None:
    """复用 covers 项并把未绑定子代理种进当前 task_progress 账本。"""
    try:
        return _seed(agent, tasks)
    except Exception:  # noqa: BLE001 - 账本种子是增强,失败绝不影响派工
        logging.getLogger(__name__).warning("dispatch task_progress seed failed", exc_info=True)
        return None


# LLM: The seed writes one canonical progress ledger and returns a bounded
# structured display snapshot; the returned items do not become a second ledger.
# 函数用途: 将新建子代理登记为进度项，并把同一次写入结果回给工具/TUI 展示。
def _seed(agent: object, tasks: list) -> dict[str, Any] | None:
    root = _progress_root(agent)
    run_id = _current_run_id(agent)
    if root is None or not run_id or not tasks:
        return None
    current = read_task_progress(root, run_id)
    existing_ids = {
        str(item.get("id") or "")
        for item in current.get("items", [])
        if isinstance(item, dict)
    }
    covered_ids = list(
        dict.fromkeys(
            item_id
            for task in tasks
            for item_id in _task_covers(task)
            if item_id in existing_ids
        )
    )
    items = [
        _task_item(task)
        for task in tasks
        if not set(_task_covers(task)).intersection(existing_ids)
    ]
    items = [item for item in items if item["id"] and item["id"] not in existing_ids]
    display_ids = [*covered_ids, *(str(item.get("id") or "") for item in items)]
    if not items and not covered_ids:
        return None
    written = write_task_progress(
        root,
        run_id,
        with_task_progress_display_plan(
            {
                "items": items,
                "summary": f"已派 {len(tasks)} 个子代理并登记为待办",
            },
            generation_id=progress_display_generation_id(agent),
            item_ids=display_ids,
        ),
    )
    generation_id, plan_revision = task_progress_display_identity(written)
    return {
        "run_id": run_id,
        "seeded": len(items),
        "generation_id": generation_id,
        "plan_revision": plan_revision,
        "items": _visible_progress_items(written),
    }


# LLM: Tool/TUI snapshots expose only stable progress identity, title and status
# from the just-read canonical ledger; notes, evidence and coverage stay private.
# 函数用途: 生成派工回执里有界的 Todo 清单快照。
def _visible_progress_items(progress: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {
            "id": str(item.get("id") or ""),
            "title": str(item.get("title") or ""),
            "status": str(item.get("status") or "pending"),
        }
        for item in task_progress_display_items(progress)[:64]
        if isinstance(item, dict)
    ]


def dispatch_coverage_binding(agent: object, tasks: list) -> dict[str, Any] | None:
    """派工回执里的 coverage 绑定反馈(P1):回显各子代理绑了哪些清单项 id、警示绑错的 id、
    没绑且清单还有 open 项时给一次结构化用法提醒。纯回显/校对,不拦派工;永不抛错。"""
    try:
        return _coverage_binding(agent, tasks)
    except Exception:  # noqa: BLE001 - 回执反馈是增强,失败绝不影响派工
        logging.getLogger(__name__).warning("dispatch coverage binding feedback failed", exc_info=True)
        return None


# LLM: Optional covers are validated exactly before any run is persisted;
# unbound children remain legal and receive their own run-id progress row. This
# reader never infers a relationship from titles or goals.
# 函数用途: 创建子代理前校验调用方主动提供的 covers；未绑定项只做记录，不冒充现有 Todo。
def planned_dispatch_contract(agent: object, items: list) -> dict[str, Any] | None:
    root = _progress_root(agent)
    run_id = _current_run_id(agent)
    if root is None or not run_id or not items:
        return None
    ledger_run_id, targets = _binding_ledger_targets(agent, root, run_id)
    child_run_ids = _known_child_run_ids(agent, [str(target.get("id") or "").strip() for target in targets])
    plan_targets = [
        target
        for target in targets
        if str(target.get("id") or "").strip() not in child_run_ids
    ]
    if not plan_targets:
        return None
    known_id_list = list(dict.fromkeys(
        target_id
        for target in plan_targets
        if (target_id := str(target.get("id") or "").strip())
    ))
    known_ids = set(known_id_list)
    open_ids = [
        target_id
        for target in plan_targets
        if (target_id := str(target.get("id") or "").strip())
        and not task_progress_status_is_closed(target.get("status"))
        and not _target_has_open_checks(target)
    ]
    open_id_set = set(open_ids)
    parent_id = current_subagent_run_id(agent) or _run_task_id(agent) or run_id
    active_cover_owners = _active_direct_cover_owners(agent, parent_id)
    (
        unbound_indexes,
        unknown_by_item,
        unavailable_by_item,
        duplicate_bindings,
        active_bindings,
    ) = _planned_binding_issues(
        items,
        known_ids=known_ids,
        open_ids=open_id_set,
        active_cover_owners=active_cover_owners,
    )
    valid = not any(
        (unknown_by_item, unavailable_by_item, duplicate_bindings, active_bindings)
    )
    return {
        "schema_version": PLANNED_DISPATCH_CONTRACT_VERSION,
        "ledger_run_id": ledger_run_id,
        "ledger_ref": str(progress_path(root, ledger_run_id)),
        "plan_target_ids": known_id_list[:_MAX_BINDING_OPEN_TARGET_COUNT],
        "plan_target_count": len(known_ids),
        "open_target_ids": open_ids[:_MAX_BINDING_OPEN_TARGET_COUNT],
        "open_count": len(open_ids),
        "item_count": len(items),
        "binding_mode": "optional_exact",
        "unbound_item_indexes": unbound_indexes,
        "unknown_covers_by_item": unknown_by_item,
        "unavailable_covers_by_item": unavailable_by_item,
        "duplicate_covers": duplicate_bindings,
        "active_covers_by_item": active_bindings,
        "valid": valid,
    }


# LLM: Binding diagnostics use only caller-supplied covers and canonical plan
# id sets. Missing bindings are observability, while invalid supplied bindings
# remain an atomic error.
# 函数用途: 逐项记录未绑定项，并找出错绑、绑到关闭项和多个 child 抢同一 Todo 的问题。
def _planned_binding_issues(
    items: list,
    *,
    known_ids: set[str],
    open_ids: set[str],
    active_cover_owners: dict[str, list[str]],
) -> tuple[
    list[int],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
]:
    unbound: list[int] = []
    unknown: list[dict[str, object]] = []
    unavailable: list[dict[str, object]] = []
    active: list[dict[str, object]] = []
    owners: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        params = getattr(item, "params", None)
        covers = _params_covers(params) if isinstance(params, dict) else []
        replacements = (
            set(_params_replacement_ids(params)) if isinstance(params, dict) else set()
        )
        if not covers:
            unbound.append(index)
            continue
        unknown_ids = [target_id for target_id in covers if target_id not in known_ids]
        unavailable_ids = [
            target_id
            for target_id in covers
            if target_id in known_ids and target_id not in open_ids
        ]
        if unknown_ids:
            unknown.append({"index": index, "ids": list(dict.fromkeys(unknown_ids))})
        if unavailable_ids:
            unavailable.append({"index": index, "ids": list(dict.fromkeys(unavailable_ids))})
        for target_id in dict.fromkeys(covers):
            owners.setdefault(target_id, []).append(index)
            occupied_by = [
                run_id
                for run_id in active_cover_owners.get(target_id, [])
                if run_id not in replacements
            ]
            if occupied_by:
                active.append(
                    {
                        "index": index,
                        "id": target_id,
                        "run_ids": occupied_by,
                    }
                )
    duplicates = [
        {"id": target_id, "item_indexes": indexes}
        for target_id, indexes in owners.items()
        if len(indexes) > 1
    ]
    return unbound, unknown, unavailable, duplicates, active


# LLM: covers 仅按规范直接父代、精确绑定和状态判断；持久索引故障向上报告，不能当作无人占用。
# 函数用途: 找出同一个父代理下仍占用 Todo 的旧 child，阻止后续唤醒重复派同一项。
def _active_direct_cover_owners(agent: object, parent_id: str) -> dict[str, list[str]]:
    manager = getattr(agent, "subagents", None)
    if manager is None or not parent_id:
        return {}
    from ...subagents.manager import creation_run_index, read_after_pending_commit

    index = creation_run_index(manager)
    if index is not None:
        run_ids = read_after_pending_commit(partial(index.active_child_ids, parent_id))
        report = manager.list_runs_by_ids_report(run_ids)
        if report.load_errors:
            raise RuntimeError("subagent covers index canonical rows unavailable")
        tasks = report.runs
    else:
        try:
            tasks = list(manager.list_runs())
        except (AttributeError, OSError, TypeError, ValueError):
            return {}
    closed = {TaskStatus.DONE.value, *SUBAGENT_HANDLED_TERMINAL_STATUSES}
    owners: dict[str, list[str]] = {}
    for task in tasks:
        if str(getattr(task, "parent_id", "") or "").strip() != parent_id:
            continue
        if task_status_in(getattr(task, "status", ""), closed):
            continue
        run_id = str(getattr(task, "id", "") or "").strip()
        if not run_id:
            continue
        for target_id in dict.fromkeys(_task_covers(task)):
            owners.setdefault(target_id, []).append(run_id)
    return owners


# LLM: 创建路径显式传候选 ID，仅点查；None 保留既有非创建读口的完整集合合同，不是索引失败回退。
# 函数用途: 收集当前任务树里已存在的真实子代理 id，供计划合同排除自动派工展示项。
def _known_child_run_ids(agent: object, candidate_ids=None) -> set[str]:
    from ...subagents.manager import creation_run_index

    run_ids: set[str] = set()
    manager = getattr(agent, "subagents", None)
    index = creation_run_index(manager) if candidate_ids is not None else None
    if index is not None:
        run_ids.update(index.known_ids(candidate_ids))
    else:
        try:
            tasks = list(manager.list_runs()) if manager is not None else []
        except (AttributeError, OSError, TypeError, ValueError):
            tasks = []
        run_ids.update(
            run_id for task in tasks
            if (run_id := str(getattr(task, "id", "") or "").strip())
        )
    task_root = _current_task_root(agent)
    if task_root is not None:
        run_ids.update(_canonical_child_rows(task_root, candidate_ids))
    return run_ids


# LLM: This is a best-effort projection from exact DONE descendants and their
# structured covers ids; it never accepts the task or controls continuation.
# 函数用途: 将子代理明确声明并已完成的覆盖项同步到父级软进度。
def reconcile_completed_child_covers(
    agent: object,
    root: Path,
    run_id: str,
    *,
    task_root: Path | None = None,
) -> list[str]:
    """Credit exact ``covers`` ids from DONE descendants into the parent progress ledger.

    This is task-progress bookkeeping, not task acceptance.  It reads only the canonical
    child status, lineage, and explicitly declared coverage ids; artifact paths, summaries,
    goals, and ordinary prose never participate.
    """
    try:
        return _reconcile_completed_child_covers(
            agent,
            root,
            run_id,
            task_root=task_root,
        )
    except Exception:  # noqa: BLE001 - progress projection must never break a read
        logging.getLogger(__name__).warning("completed child covers reconcile failed", exc_info=True)
        return []


# LLM: Match dispatch-seeded item ids directly against canonical child run ids;
# ledger ids and lineage ids are separate namespaces and must not be compared.
# 函数用途: 按精确 run id 把子代理终态同步到派工时登记的进度项。
def reconcile_completed_child_items(
    agent: object,
    root: Path,
    run_id: str,
    *,
    task_root: Path | None = None,
) -> list[str]:
    """Project exact durable child state into dispatch-seeded progress items.

    The dispatch seed uses the child ``run_id`` as the progress item id.  Once
    that same child reaches canonical ``DONE`` the bookkeeping item is done;
    an explicitly handled terminal child (cancelled/abandoned/taken over) is
    skipped; a failure terminal is blocked and remains open.  No goal, summary,
    artifact text, or model prose participates. The ledger key may be a
    task-path fingerprint while canonical parent ids are run ids, so this
    projection matches the exact ids seeded into the ledger instead of
    comparing those unrelated namespaces. This does not accept the parent task.
    """
    try:
        return _reconcile_completed_child_items(
            agent,
            root,
            run_id,
            task_root=task_root,
        )
    except Exception:  # noqa: BLE001 - progress projection must never break a read
        logging.getLogger(__name__).warning("completed child item reconcile failed", exc_info=True)
        return []


# LLM: This internal writer consumes only canonical status and exact seeded ids;
# summaries, artifacts, and model completion prose carry no authority here.
# 函数用途: 计算并落盘子代理进度项的 done、skipped 或 blocked 投影。
def _reconcile_completed_child_items(
    agent: object,
    root: Path,
    run_id: str,
    *,
    task_root: Path | None,
) -> list[str]:
    selected_root = task_root or _current_task_root(agent)
    if selected_root is None:
        return []
    progress = read_task_progress(root, run_id)
    open_items = {
        str(item.get("id") or "").strip(): item
        for item in progress.get("items", [])
        if isinstance(item, dict)
        and str(item.get("id") or "").strip()
        and not task_progress_status_is_closed(item.get("status"))
    }
    if not open_items:
        return []
    children = _canonical_child_rows(selected_root, owner_root=root)
    exact_seeded_children = set(open_items).intersection(children)
    updates: list[dict[str, object]] = []
    for child_id in sorted(exact_seeded_children):
        child_status = str(children[child_id].get("status") or "").strip().upper()
        if task_status_in(child_status, {TaskStatus.DONE.value}):
            updates.append(
                {
                    "id": child_id,
                    "status": "done",
                    "evidence": [f"subagent-done:{child_id}"],
                    "notes": "独立子代理已进入 canonical DONE",
                }
            )
            continue
        if task_status_in(child_status, SUBAGENT_HANDLED_TERMINAL_STATUSES):
            updates.append(
                {
                    "id": child_id,
                    "status": "skipped",
                    "evidence": [
                        f"subagent-handled:{child_status.lower()}:{child_id}"
                    ],
                    "notes": (
                        "独立子代理已进入由主代理处理的 canonical "
                        f"{child_status}"
                    ),
                }
            )
            continue
        if (
            task_status_in(child_status, SUBAGENT_FAILURE_STATUSES)
            and str(open_items[child_id].get("status") or "").strip() != "blocked"
        ):
            updates.append(
                {
                    "id": child_id,
                    "status": "blocked",
                    "evidence": [
                        f"subagent-blocked:{child_status.lower()}:{child_id}"
                    ],
                    "notes": (
                        "独立子代理已进入失败终态 "
                        f"{child_status}，父代理仍需修复、重派或接管"
                    ),
                }
            )
    if not updates:
        return []
    write_task_progress(
        root,
        run_id,
        {"items": updates},
    )
    return [str(item["id"]) for item in updates]


# LLM: A nested runner sees descendants of its exact run id; the root ledger is
# already task-root scoped and may consider every canonical row under that root.
# 函数用途: 核对子代理 covers 绑定并写回当前进度账本。
def _reconcile_completed_child_covers(
    agent: object,
    root: Path,
    run_id: str,
    *,
    task_root: Path | None,
) -> list[str]:
    selected_root = task_root or _current_task_root(agent)
    if selected_root is None:
        return []
    progress = read_task_progress(root, run_id)
    open_items, open_coverage_targets = _open_covers_targets(progress)
    if not open_items and not open_coverage_targets:
        return []
    children = _canonical_child_rows(selected_root, owner_root=root)
    descendants = _relevant_descendant_ids(agent, children)
    credited_items: list[dict[str, object]] = []
    credited_targets: list[dict[str, object]] = []
    for child_id in sorted(descendants):
        child = children[child_id]
        if not task_status_in(child.get("status"), {TaskStatus.DONE.value}):
            continue
        attrs = child.get("attributes")
        attrs = attrs if isinstance(attrs, dict) else {}
        covers = attrs.get("covers")
        if not isinstance(covers, list | tuple):
            continue
        for raw in covers:
            target_id = str(raw or "").strip()
            credited = _completed_covers_credit(child_id, target_id)
            if target_id in open_items:
                credited_items.append(credited)
                open_items.pop(target_id, None)
            if target_id in open_coverage_targets:
                credited_targets.append(credited)
                open_coverage_targets.pop(target_id, None)
    update: dict[str, object] = {}
    if credited_items:
        update["items"] = credited_items
    if credited_targets:
        update["coverage"] = {"targets": credited_targets}
    if update:
        write_task_progress(root, run_id, update)
    return list(
        dict.fromkeys(
            str(item["id"])
            for item in [*credited_items, *credited_targets]
        )
    )


# LLM: A covers reconciliation credit carries only typed lineage evidence and
# the exact ledger id; callers must not add task titles or infer completion prose.
# 函数用途: 生成一条子代理 DONE 后写回进度账本的标准结构化记录。
def _completed_covers_credit(child_id: str, target_id: str) -> dict[str, object]:
    return {
        "id": target_id,
        "status": "done",
        "evidence": [f"subagent-done:{child_id}"],
        "source_ref": "auto:dispatch-covers-binding",
        "notes": "显式 covers 绑定的子代理已进入 DONE，按结构化 id 更新进度",
    }


# LLM: Plain Todo and coverage have distinct close conditions; keep that typed
# distinction while presenting one exact-id namespace to covers reconciliation.
# 函数用途: 分别找出可由已完成子代理关闭的普通 Todo 和 coverage 目标。
def _open_covers_targets(
    progress: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    open_items = {
        item_id: item
        for item in _progress_items(progress)
        if (item_id := str(item.get("id") or "").strip())
        and not task_progress_status_is_closed(item.get("status"))
    }
    open_coverage = {
        item_id: item
        for item in _coverage_targets(progress)
        if (item_id := str(item.get("id") or "").strip())
        and not task_progress_status_is_closed(item.get("status"))
        and not _target_has_open_checks(item)
    }
    return open_items, open_coverage


def _current_task_root(agent: object) -> Path | None:
    params = getattr(agent, "_current_run_params", None)
    attrs = getattr(params, "task_attributes", None)
    workspace = attrs.get("run_workspace") if isinstance(attrs, dict) else None
    value = workspace.get("task_root") if isinstance(workspace, dict) else None
    text = str(value or "").strip()
    return Path(text).expanduser().resolve(strict=False) if text else None


def _read_canonical_progress_row(owner_root: Path, path: Path) -> dict[str, object] | None:
    key = (owner_root.absolute(), path.absolute())
    initial = path.stat()
    signature = cache_stat_signature(initial)
    cacheable = (
        stat.S_ISREG(initial.st_mode)
        and initial.st_size <= _CANONICAL_PROGRESS_CACHE_MAX_ITEM_BYTES
        and cache_entry_trustworthy(initial.st_mtime_ns)
    )
    with _canonical_progress_cache_lock:
        entry = _canonical_progress_cache.get(key)
        if cacheable and entry is not None and entry[0] == signature:
            _canonical_progress_cache.move_to_end(key)
        else:
            _canonical_progress_cache.pop(key, None)
            entry = None
    if entry is not None:
        return json.loads(entry[1].decode("utf-8"))

    # 路径在 stat、打开或读取之间可能被替换。只接纳同一稳定版本，缺证留待下一次对账。
    raw = None
    with (path.open("rb") if cacheable else path.open(encoding="utf-8")) as handle:
        if cache_stat_signature(os.fstat(handle.fileno())) != signature:
            return None
        if cacheable:
            raw = handle.read()
            # 不能直接交给 JSON 字节解码，它还会接受 BOM 及 UTF-16/32。
            payload = json.loads(raw.decode("utf-8"))
        else:
            payload = json.load(handle)
        if cache_stat_signature(os.fstat(handle.fileno())) != signature:
            return None
    if cache_stat_signature(path.stat()) != signature or not isinstance(payload, dict):
        return None
    if raw is not None:
        with _canonical_progress_cache_lock:
            _canonical_progress_cache[key] = (signature, raw)
            _canonical_progress_cache.move_to_end(key)
            if len(_canonical_progress_cache) > _CANONICAL_PROGRESS_CACHE_MAX_COUNT:
                _canonical_progress_cache.popitem(last=False)
    return payload


# LLM: 派工只按当前清单候选点查；离线谱系协调保留全树接口；候选必须是合法路径分量。
# 函数用途: 读取规范孩子行，不让创建新任务扫描无关历史。
def _canonical_child_rows(
    task_root: Path, candidate_ids=None, *, owner_root: Path | None = None,
) -> dict[str, dict[str, object]]:
    from ...common.nofollow_fs import NoFollowPathError, read_bytes_beneath
    from ...common.opaque_id import validate_opaque_id

    rows: dict[str, dict[str, object]] = {}
    directory = task_root / "work" / "agents"
    if candidate_ids is None:
        paths = sorted(directory.glob("*/canonical_state.json"))
    else:
        paths = []
        for candidate in dict.fromkeys(candidate_ids):
            try:
                run_id = validate_opaque_id(candidate, kind="candidate_id")
            except ValueError:
                continue
            paths.append(directory / run_id / "canonical_state.json")
    for path in paths:
        try:
            if candidate_ids is None and owner_root is not None:
                payload = _read_canonical_progress_row(owner_root, path)
            elif candidate_ids is None:
                payload = json.loads(path.read_text(encoding="utf-8"))
            else:
                raw = read_bytes_beneath(task_root, ("work", "agents", path.parent.name, "canonical_state.json"))
                if raw is None:
                    continue
                payload = json.loads(raw)
        except (OSError, UnicodeError, json.JSONDecodeError, NoFollowPathError):
            continue
        if not isinstance(payload, dict):
            continue
        child_id = str(payload.get("run_id") or payload.get("id") or "").strip()
        if candidate_ids is not None and child_id != path.parent.name:
            continue
        if child_id:
            rows[child_id] = payload
    return rows


def _descendant_ids(rows: dict[str, dict[str, object]], root_id: str) -> set[str]:
    descendants: set[str] = set()
    changed = True
    while changed:
        changed = False
        for child_id, row in rows.items():
            parent_id = str(row.get("parent_id") or "").strip()
            if child_id not in descendants and (parent_id == root_id or parent_id in descendants):
                descendants.add(child_id)
                changed = True
    return descendants


# LLM: A task-path progress ledger id is not a subagent lineage id. Nested
# runners use their exact run id; the root is already fenced to one task root.
# 函数用途: 为 covers 对账选出当前代理的真实后代，避免拿账本路径指纹去和 parent_id 硬比。
def _relevant_descendant_ids(
    agent: object,
    rows: dict[str, dict[str, object]],
) -> set[str]:
    current_run_id = current_subagent_run_id(agent)
    if current_run_id:
        return _descendant_ids(rows, current_run_id)
    return set(rows)


def _target_has_open_checks(target: dict[str, Any]) -> bool:
    checks = target.get("checks")
    return isinstance(checks, dict) and any(
        not task_progress_status_is_closed(status) for status in checks.values()
    )


# LLM: This projection reconciles only explicit stable ids from the canonical
# task_progress ledger; never infer bindings from titles or task prose here.
# 函数用途: 汇总本次派工绑定、遗漏和未知的 Todo/coverage id，返回给父代理纠正。
def _coverage_binding(agent: object, tasks: list) -> dict[str, Any] | None:
    root = _progress_root(agent)
    run_id = _current_run_id(agent)
    if root is None or not run_id or not tasks:
        return None
    ledger_run_id, targets = _binding_ledger_targets(agent, root, run_id)
    if not targets:
        return None
    plan_targets = _plan_targets_without_child_rows(agent, targets)
    known_ids = {str(target.get("id") or "").strip() for target in plan_targets}
    open_ids = [
        str(target.get("id") or "").strip()
        for target in plan_targets
        if not task_progress_status_is_closed(target.get("status"))
        and not _target_has_open_checks(target)
    ]
    bound, unbound_child_run_ids, unknown = _dispatch_task_bindings(tasks, known_ids)
    if not bound and not open_ids:
        return None
    payload: dict[str, Any] = {
        "schema_version": "dispatch-coverage-binding.v2",
        "binding_mode": "optional_exact",
        "open_target_ids": open_ids[:_MAX_BINDING_OPEN_TARGET_COUNT],
        "open_count": len(open_ids),
    }
    if ledger_run_id != run_id:
        payload["ledger_run_id"] = ledger_run_id
    if bound:
        payload["bound"] = bound
    if unbound_child_run_ids:
        payload["unbound_child_run_ids"] = unbound_child_run_ids[:_MAX_BINDING_OPEN_TARGET_COUNT]
    if unknown:
        payload["unknown_covers_ids"] = list(dict.fromkeys(unknown))[:12]
        payload["note"] = COVERS_PARENT_LEDGER_UNKNOWN_NOTE if ledger_run_id != run_id else COVERS_UNKNOWN_NOTE
    elif not bound and open_ids:
        payload["note"] = COVERS_BINDING_NOTE
    return payload


# LLM: Child-seeded progress rows are recognized only by exact canonical run ids;
# the model-facing open-id list must contain the original plan, not its TUI roster.
# 函数用途: 从绑定回执中剔除已由真实 child run_id 占用的派工展示行。
def _plan_targets_without_child_rows(
    agent: object,
    targets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    child_run_ids = _known_child_run_ids(agent, [str(target.get("id") or "").strip() for target in targets])
    return [
        target
        for target in targets
        if str(target.get("id") or "").strip() not in child_run_ids
    ]


# LLM: This helper classifies only explicit child ids and covers parameters; it
# never maps goal or description prose onto plan ids.
# 函数用途: 汇总本批已绑定、未绑定和未知的子代理进度关系。
def _dispatch_task_bindings(
    tasks: list,
    known_ids: set[str],
) -> tuple[dict[str, list[str]], list[str], list[str]]:
    bound: dict[str, list[str]] = {}
    unbound: list[str] = []
    unknown: list[str] = []
    for task in tasks:
        task_id = str(getattr(task, "id", "") or "").strip()
        covers = _task_covers(task)
        if not task_id:
            continue
        if not covers:
            unbound.append(task_id)
            continue
        bound[task_id] = covers
        unknown.extend(target_id for target_id in covers if target_id not in known_ids)
    return bound, unbound, unknown


# LLM: Resolve exactly one authoritative ledger for covers; nested runs may read
# the root task ledger, but completion writes remain on the parent reconciliation path.
# 函数用途: 选择当前派工应绑定的进度账本，并同时读取普通 Todo 与 coverage 项。
def _binding_ledger_targets(agent: object, root: Path, run_id: str) -> tuple[str, list[dict[str, Any]]]:
    """covers 绑定对账用的清单账本:本 run 的账优先;本 run 没立 items/coverage 且这是任务树里的
    深层 run(params.task_id≠run_id,子代理/孙代理)时,回落读【任务主账本】(task_id 那本,
    A2 种需求清单的账)。为什么(P-bigbuild):大工程模型递归乱派、层层转包,主代理大现场
    绑不上 covers;树深处的派工小现场反而干净(一次派几个具体活)——把主清单 open 项带到
    每一层派工现场,孙代理绑的 covers 由收口树归并(own_done_children 后代闭包)收回父清单。
    只读不写:主账本的打勾仍只由主代理侧对账完成,单写者纪律不破。"""
    targets = _binding_targets(read_task_progress(root, run_id))
    if targets:
        return run_id, targets
    task_id = _run_task_id(agent)
    if task_id and task_id != run_id:
        targets = _binding_targets(read_task_progress(root, task_id))
        if targets:
            return task_id, targets
    return run_id, []


# LLM: covers binds exact ids from both task_progress surfaces. Keep items first
# and deduplicate by id so a malformed ledger cannot credit two logical rows from
# one child completion.
# 函数用途: 汇总普通 Todo 和 coverage 目标，供派工绑定提示与 exact-id 自动补参使用。
def _binding_targets(progress: dict[str, Any]) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in [*_progress_items(progress), *_coverage_targets(progress)]:
        item_id = str(item.get("id") or "").strip()
        if not item_id or item_id in seen:
            continue
        targets.append(item)
        seen.add(item_id)
    return targets


# LLM: Plain Todo rows and coverage targets are separate projections with one
# shared stable-id namespace for covers; this reader never mutates the ledger.
# 函数用途: 读取 task_progress 的普通 Todo items，过滤掉损坏的非对象条目。
def _progress_items(progress: dict[str, Any]) -> list[dict[str, Any]]:
    items = progress.get("items") if isinstance(progress, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _coverage_targets(progress: dict[str, Any]) -> list[dict[str, Any]]:
    coverage = progress.get("coverage") if isinstance(progress, dict) else None
    targets = coverage.get("targets") if isinstance(coverage, dict) else None
    return [target for target in targets if isinstance(target, dict)] if isinstance(targets, list) else []


def _run_task_id(agent: object) -> str:
    return durable_task_id(getattr(agent, "_current_run_params", None))


def _task_covers(task: object) -> list[str]:
    attrs = getattr(task, "attributes", None)
    covers = attrs.get("covers") if isinstance(attrs, dict) else None
    if not isinstance(covers, list | tuple):
        return []
    return [str(item).strip() for item in covers if str(item or "").strip()]


def _params_covers(params: dict[str, Any]) -> list[str]:
    covers = params.get("covers")
    if not isinstance(covers, list | tuple):
        return []
    return [str(item).strip() for item in covers if str(item or "").strip()]


# LLM: Replacement authorization is an explicit run-id list; callers may not infer it
# from a new goal, a matching cover, or a failed/blocked display label.
# 函数用途: 读取本次派工明确声明要接管的旧子代理编号。
def _params_replacement_ids(params: dict[str, Any]) -> list[str]:
    values = params.get("replacement_for_run_ids")
    if not isinstance(values, list | tuple):
        return []
    return [str(item).strip() for item in values if str(item or "").strip()]


def _task_item(task: object) -> dict[str, str]:
    task_id = str(getattr(task, "id", "") or "").strip()
    goal = " ".join(str(getattr(task, "goal", "") or "").split())
    return {
        "id": task_id,
        "title": f"子代理[{task_id[-8:] or '?'}]:{goal[:60] or '(无goal)'}",
        "status": "in_progress",
        "next": "完成后验收其产出并整合",
    }


def _progress_root(agent: object) -> Path | None:
    # 与 task_progress_gate._progress_root 同规:owner home 优先,回落 agent.root。
    owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    if owner_home:
        return Path(owner_home).expanduser().resolve(strict=False)
    root = getattr(agent, "root", None)
    return Path(root).expanduser().resolve(strict=False) if root else None


def _current_run_id(agent: object) -> str:
    # 与 task_progress 工具、需求 seed、收口闸共用唯一账本键。主代理停止后恢复会换
    # request/run_id，但 conversation_task_id 不变；子代理仍按自己的 scoped run 隔离。
    params = getattr(agent, "_current_run_params", None)
    return progress_ledger_id(
        agent,
        params,
        scoped_id=current_subagent_run_id(agent),
    ) or "main"


__all__ = [
    "COVERS_BINDING_NOTE",
    "COVERS_PARENT_LEDGER_UNKNOWN_NOTE",
    "COVERS_UNKNOWN_NOTE",
    "DISPATCH_SEED_NOTE",
    "PLANNED_DISPATCH_CONTRACT_VERSION",
    "dispatch_coverage_binding",
    "planned_dispatch_contract",
    "reconcile_completed_child_covers",
    "seed_dispatch_task_progress",
]
