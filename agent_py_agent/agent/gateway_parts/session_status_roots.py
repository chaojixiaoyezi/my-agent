"""从正式绑定和活动记录生成会话状态的有限后台根投影。"""

import os
import time

from ..conversation.background_process_owner import canonical_observation_owner_id
from ..conversation.background_process_view import (
    _directory_stat_key,
    _file_snapshot,
    _record_thread_id,
    _summary,
)
from ..conversation.channels import redact_host_absolute_paths
from ..conversation.models import thread_task_run_started_at
from ..conversation.store_threads import _binding_key, _has_succession_binding, _succession_target
from ..conversation.task_promotion import (
    conversation_task_parent_id,
    is_reusable_conversation_workspace,
)
from ..tooling.process_session_store import process_session_store_root
from ..user_space.runtime_paths import runtime_paths_for_agent
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_MS
from .execution_target import _claim_is_current
from .status_projection import background_started_at


def status_lineage(threads, scope, home):
    """逐环核验本次读取的原始会话绑定，不跨刷新拼接旧拓扑。"""
    binding = [scope.channel, scope.user_id, scope.conversation_id]
    key = _binding_key(scope.channel, scope.conversation_id, scope.user_id)
    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    initial_id, error = threads._read_binding_report(key)
    if error:
        return (), "STATUS_ROOTS_BINDING_UNREADABLE"
    if not initial_id:
        return (), ""
    identity = (home.owner_id, str(home.owner_home_dir))
    observed = {}
    thread_id = initial_id
    following = None
    head = None
    lineage = {}
    while thread_id:
        # 当前绑定至少核验一次点读；历史预算只截断额外的继任和前驱。
        if observed and time.monotonic() >= deadline:
            return tuple(lineage.values()), "STATUS_ROOTS_LINEAGE_BUDGET"
        verified_head = (head,) if head is not None else ()
        row = observed.get(thread_id)
        if row is None:
            if len(observed) >= STORAGE_LANE_SLICE_ENTRIES:
                return tuple(lineage.values()), "STATUS_ROOTS_LINEAGE_BUDGET"
            try:
                row, error = threads.load_report(thread_id)
            except (OSError, TypeError, ValueError):
                return verified_head, "STATUS_ROOTS_THREAD_UNREADABLE"
            if error:
                return verified_head, "STATUS_ROOTS_THREAD_UNREADABLE"
            if row is None:
                return (tuple(lineage.values()), "STATUS_ROOTS_PREDECESSOR_MISSING") if head is not None else (
                    (), "STATUS_ROOTS_HEAD_MISSING",
                )
            observed[thread_id] = row
        if (row.thread_id != thread_id or (row.owner_id, row.owner_home) != identity
                or not _has_succession_binding(row, binding)):
            return verified_head, "STATUS_ROOTS_SCOPE_CONFLICT"
        try:
            successor = _succession_target(row, binding)
        except (TypeError, ValueError):
            return verified_head, "STATUS_ROOTS_LINEAGE_CONFLICT"
        if head is None:
            if following is not None and not _is_edge(following, row, binding):
                return (), "STATUS_ROOTS_LINEAGE_CONFLICT"
            if successor:
                if not isinstance(successor, str) or successor in observed:
                    return (), "STATUS_ROOTS_LINEAGE_CONFLICT"
                following, thread_id = row, successor
                continue
            head = row
        elif successor != following.thread_id or row.thread_id in lineage:
            return verified_head, "STATUS_ROOTS_LINEAGE_CONFLICT"
        lineage[row.thread_id] = row
        if row.metadata.get("predecessor_binding") != binding:
            break
        thread_id = row.metadata.get("predecessor_thread_id")
        if not isinstance(thread_id, str) or not thread_id:
            return (head,), "STATUS_ROOTS_LINEAGE_CONFLICT"
        following = row
    return tuple(lineage.values()), ""


def _is_edge(prior, following, binding):
    return (following.metadata.get("predecessor_binding") == binding
            and following.metadata.get("predecessor_thread_id") == prior.thread_id)


def collect_status_roots(store, scope, home, config, lineage, *, lineage_gap, max_task_links):
    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    threads = {row.thread_id: row for row in lineage[1:]}
    if not threads:
        return [], ""
    workspace = runtime_paths_for_agent(config, home.owner_home_dir, home)["subagent_workspace"]
    roots = []
    remaining = max_task_links
    gap = ""

    def add(thread, kind, started_at, identifier):
        if isinstance(identifier, str) and identifier:
            roots.append({"thread_id": thread.thread_id, "title": redact_host_absolute_paths(thread.title), "kind": kind,
                          "started_at": background_started_at(started_at), "run_ids": [identifier],
                          "lineage_complete": not lineage_gap})

    for thread in threads.values():
        if time.monotonic() >= deadline:
            gap = "STATUS_ROOTS_SOURCE_BUDGET"
            break
        claim, error = store.claims.load_report(thread.thread_id)
        if error:
            gap = "STATUS_ROOTS_CLAIM_UNREADABLE"
        live = not error and _claim_is_current(claim, thread.thread_id)
        claimed_task = claim.get("task_id") if live else None
        task_ids = thread.active_task_ids
        # 已标记的已中断链接不是后台根：与活动集取交集后不再核读，也不占读取预算。
        marked = frozenset(getattr(thread, "interrupted_task_ids", ()))
        if marked:
            task_ids = tuple(task_id for task_id in task_ids if task_id not in marked)
        if len(task_ids) > remaining:
            gap = "STATUS_ROOTS_SOURCE_BUDGET"
            break
        task_ids_from_thread = frozenset(task_ids)
        if claimed_task and claimed_task not in task_ids:
            task_ids = (*task_ids, claimed_task)
        for task_id in task_ids:
            if not remaining or time.monotonic() >= deadline:
                gap = "STATUS_ROOTS_SOURCE_BUDGET"
                break
            remaining -= 1
            link, error = store.tasks.link_report(thread.thread_id, task_id)
            if error or (link is None and task_id in task_ids_from_thread):
                gap = "STATUS_ROOTS_TASK_LINK_UNREADABLE"
                continue
            if (link is None or not is_reusable_conversation_workspace(link)
                    or (link.status != "active" and not (link.status == "completed" and task_id == claimed_task))):
                continue
            try:
                parent_id = conversation_task_parent_id(workspace, task_id)
            except (OSError, TypeError, ValueError):
                gap = "STATUS_ROOTS_TASK_LINEAGE_UNREADABLE"
                continue
            if not parent_id:
                add(thread, "main", thread_task_run_started_at(link, fallback=link.created_at), task_id)
        authority = claim.get("runtime_authority") if live else None
        if authority is None:
            continue
        if (not isinstance(authority, dict) or authority.get("schema_version") != "conversation_claim_execution.v1"
                or claim["claim_id"] != authority.get("claim_id")
                or any(not isinstance(authority.get(key), str) or not authority[key]
                       for key in ("task_id", "invocation_run_id", "run_id", "agent_run_id", "attempt_id"))
                or claimed_task and claimed_task != authority["task_id"]):
            gap = "STATUS_ROOTS_CLAIM_AUTHORITY_INVALID"
            continue
        turn_id = authority["invocation_run_id"]
        task_id = authority["task_id"]
        dispatch = store.session_tasks.load(task_id)
        if dispatch:
            if (dispatch.task_id != task_id or dispatch.target_thread_id != thread.thread_id
                    or dispatch.status != "accepted" or dispatch.conversation_request_id != turn_id):
                gap = "STATUS_ROOTS_DISPATCH_SCOPE_CONFLICT"
                continue
            kind = "dispatch"
        elif claim.get("reason") == "session_task":
            gap = "STATUS_ROOTS_DISPATCH_UNAVAILABLE"
            continue
        else:
            kind = "wake"
        add(thread, kind, claim.get("started_at"), authority.get("run_id") or turn_id)

    processes, process_gap = _status_processes(home, threads, deadline)
    gap = gap or process_gap
    for row in processes:
        add(threads[row.thread_id], "process", row.started_at, row.run_id or row.session_id)

    # 只保留这一拍完成了二次复核的头侧链段。超限未访问的旧环永远不给可见性。
    current, current_gap = status_lineage(store.threads, scope, home)
    current_ids = tuple(row.thread_id for row in current)
    lineage_ids = tuple(row.thread_id for row in lineage)
    same_proof = current_ids == lineage_ids and current_gap == lineage_gap
    proven_prefix = (lineage_gap == "STATUS_ROOTS_LINEAGE_BUDGET"
                     and current_gap in {"", "STATUS_ROOTS_LINEAGE_BUDGET", "STATUS_ROOTS_PREDECESSOR_MISSING"}
                     and current_ids[:len(lineage_ids)] == lineage_ids)
    if not (same_proof or proven_prefix):
        return [], "STATUS_ROOTS_LINEAGE_CHANGED"
    return roots, gap


def _status_processes(home, threads, deadline):
    """以统一预算核读本 owner 的三个正式与历史目录。"""
    owner_home = home.owner_home_dir
    if canonical_observation_owner_id(owner_home) != home.owner_id:
        return [], "STATUS_ROOTS_PROCESS_OWNER_MISMATCH"
    roots = (
        process_session_store_root(owner_home, owner_home),
        owner_home / "workspace/runtime/processes/sessions",
        owner_home / ".background_jobs/process_sessions",
    )
    position = 0
    seen = set()
    rows = []
    # 动态注册路径没有 owner 索引。固定目录可给已核行，但不能证明所有注册路径为空。
    gap = "STATUS_ROOTS_PROCESS_DYNAMIC_SCOPE_UNINDEXED"
    for root in roots:
        if time.monotonic() >= deadline or position >= STORAGE_LANE_SLICE_ENTRIES:
            return rows, "STATUS_ROOTS_SOURCE_BUDGET"
        try:
            before = _directory_stat_key(root)
        except FileNotFoundError:
            continue
        except OSError:
            gap = "STATUS_ROOTS_PROCESS_UNREADABLE"
            continue
        directory_rows = []
        directory_seen = set()
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    # 连非会话目录项也计入总预算，避免无关文件绕过扫描上限。
                    if position >= STORAGE_LANE_SLICE_ENTRIES or time.monotonic() >= deadline:
                        gap = "STATUS_ROOTS_SOURCE_BUDGET"
                        break
                    position += 1
                    if not (entry.name.startswith("bg-") and entry.name.endswith(".json")):
                        continue
                    session_id = entry.name[:-5]
                    if session_id in seen:
                        continue
                    snapshot = _file_snapshot(root, session_id, owner_home)
                    if snapshot.error:
                        gap = "STATUS_ROOTS_PROCESS_UNREADABLE"
                        continue
                    directory_seen.add(session_id)
                    if _record_thread_id(snapshot.payload) in threads:
                        row = _summary(root, snapshot.payload)
                        if row.alive:
                            directory_rows.append(row)
            if _directory_stat_key(root) != before:
                gap = "STATUS_ROOTS_PROCESS_CHANGED"
                continue
        except (OSError, TypeError, ValueError):
            gap = "STATUS_ROOTS_PROCESS_UNREADABLE"
            continue
        seen.update(directory_seen)
        rows.extend(directory_rows)
    return rows, gap
