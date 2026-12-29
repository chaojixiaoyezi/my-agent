
from __future__ import annotations

from ..common.json_io import jsonl_lines, read_private_text

"""Runtime handoff facts for compact/resume.

The handoff may point to recent guidance and active child agents, but its
suggestion must not teach the parent to poll subagents every model turn.
Only current protocol states decide whether a child is active; terminal
failure/cancel states stay visible as recent evidence, not runnable work.
"""

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..common.nofollow_fs import read_bytes_snapshot_beneath, read_tail_snapshot_beneath
from ..contracts.protocol_status import SUBAGENT_TERMINAL_STATUSES
from ..subagents.models import TaskStatus, task_status_in, task_status_reason_code
from .compact import ScopedActivityReader

# 当前任务引导只读取末尾这段字节。
_GUIDANCE_TAIL_BYTES = 64 * 1024
# 当前范围内单份子代理状态的读取字节上限。
_AGENT_STATE_MAX_BYTES = 1024 * 1024


def build_runtime_handoff(workspace: Path, ids: list[str]) -> dict[str, Any]:
    guidance, partial = _recent_guidance(workspace, ids)
    tree = _agent_tree_handoff(workspace, ids)
    if not partial and not guidance and not tree["active_agents"] and tree["counts"]["total"] == 0:
        return {}
    handoff = _runtime_handoff(guidance, tree)
    if partial:
        handoff["source_coverage"] = {"guidance": "partial"}
    return handoff


def build_scoped_runtime_handoff(workspace: Path, ids: list[str], roots: list[Path],
                                 refs: dict[str, str], *, request_id: str,
                                 state_reader: Callable[[Path], dict[str, Any]],
                                 activity_reader: ScopedActivityReader | None = None) -> dict[str, Any]:
    """当前回合只点读原任务定位、相关子代理索引及本作用域的指导末尾。"""
    from ..conversation.models import GUIDANCE_TARGET_TYPES
    from ..conversation.store_io import safe_file_stem

    workspace = workspace.resolve()
    guide_dirs = [workspace / "guidance", workspace / "conversations" / "guidance", workspace / "work" / "guidance"]
    guide_dirs.extend(root / "work" / "guidance" for root in roots)
    partial = False
    if refs.get("guidance_dir"):
        guide_dirs.append(Path(refs["guidance_dir"]))
    else:
        marked, partial = _marked_guidance_dirs_in_workspace(workspace)
        guide_dirs.extend(marked)
    id_set = set(ids)
    guidance = []
    seen_guidance_ids: set[str] = set()
    for directory in _dedupe_paths(guide_dirs):
        if not _inside_workspace(directory, workspace):
            continue
        migrated_store, unavailable = _migrated_guidance_store(directory)
        if unavailable:
            partial = True
            continue
        if migrated_store is not None:
            for item_id in ids:
                if not item_id:
                    continue
                for target_type in sorted(GUIDANCE_TARGET_TYPES):
                    entries, errors = migrated_store.guidance.recent_readonly_report(
                        target_type, item_id, limit=8
                    )
                    for entry in entries:
                        if entry.target_id == item_id and (
                            not entry.guidance_id or entry.guidance_id not in seen_guidance_ids
                        ):
                            if entry.guidance_id:
                                seen_guidance_ids.add(entry.guidance_id)
                            guidance.append(entry.to_dict())
                    partial |= bool(errors)
            continue
        for item_id in ids:
            for target_type in sorted(GUIDANCE_TARGET_TYPES):
                path = directory / f"{target_type}.{safe_file_stem(item_id)}.jsonl"
                rows, tail_partial = _guidance_tail(workspace, path)
                for row in rows:
                    if row.get("target_id") == item_id:
                        gid = str(row.get("guidance_id") or "")
                        if not gid or gid not in seen_guidance_ids:
                            if gid:
                                seen_guidance_ids.add(gid)
                            guidance.append(row)
                partial |= tail_partial
    guidance.sort(key=lambda row: _safe_float(row.get("created_at")), reverse=True)

    index_root = Path(refs["run_index_root"]) if refs.get("run_index_root") else None
    coverage = "exact_refs_only"
    candidates = []
    if activity_reader is not None and index_root is not None and _inside_workspace(index_root, workspace):
        candidates, complete = activity_reader(ids, request_id, 20)
        coverage = "scoped" if complete else "partial"
    run_ids = list(dict.fromkeys([*ids, *candidates]))
    paths = [workspace / "canonical_state.json"]
    paths.extend(root / "canonical_state.json" for root in roots)
    for run_id in run_ids:
        if run_id in {"", ".", ".."} or Path(run_id).name != run_id:
            continue
        if index_root is not None:
            paths.append(index_root / run_id / "task.json")
        paths.extend(root / "work" / "agents" / run_id / "canonical_state.json" for root in roots)
    agents = {}
    for path in _dedupe_paths(paths):
        if _inside_workspace(path, workspace):
            row = _agent_state_payload(path, state_reader=state_reader)
            if row and _agent_related_to_scope(row, id_set):
                agents.setdefault(row["run_id"], row)
    if any(run_id not in agents for run_id in run_ids if run_id not in id_set):
        coverage = "partial"
    rows = sorted(agents.values(), key=lambda row: row["updated_at"], reverse=True)
    handoff = _runtime_handoff([_guidance_row(row) for row in guidance[:8]], _agent_tree_payload(rows))
    handoff["source_coverage"] = {"guidance": "partial" if partial else "scoped", "agent_tree": coverage}
    return handoff


def _guidance_tail(workspace: Path, path: Path) -> tuple[list[dict[str, Any]], bool]:
    try:
        snapshot = read_tail_snapshot_beneath(workspace, path.relative_to(workspace).parts, max_bytes=_GUIDANCE_TAIL_BYTES)
    except FileNotFoundError:
        return [], False
    except (OSError, ValueError):
        return [], True
    if snapshot is None:
        return [], False
    raw = snapshot.content
    partial = snapshot.stat.st_size > len(raw)
    if partial:
        raw = raw.partition(b"\n")[2]
    try:
        lines = jsonl_lines(raw.decode("utf-8"))
    except UnicodeError:
        return [], True
    rows = []
    for line in lines:
        row = _json_line(line)
        if isinstance(row, dict):
            rows.append(row)
        else:
            partial = True
    return rows, partial


def _runtime_handoff(guidance: list[dict[str, Any]], tree: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": "runtime_handoff.v1",
        "recent_guidance": guidance,
        "agent_tree": tree,
        "next_suggestion": (
            "继续推进当前任务；只有缺少最新事实、到验收/接管节点或已有状态明显变化时，才查看进度账本和下级状态，避免高频轮询。"
        ),
        "soft_only": True,
    }


def runtime_handoff_payload(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    guidance = payload.get("recent_guidance") if isinstance(payload.get("recent_guidance"), list) else []
    tree = payload.get("agent_tree") if isinstance(payload.get("agent_tree"), dict) else {}
    active = tree.get("active_agents") if isinstance(tree.get("active_agents"), list) else []
    recent = tree.get("recent_agents") if isinstance(tree.get("recent_agents"), list) else []
    return {
        "schema_version": str(payload.get("schema_version") or ""),
        "soft_only": bool(payload.get("soft_only", True)),
        "next_suggestion": str(payload.get("next_suggestion") or ""),
        "recent_guidance_count": len(guidance),
        **({"source_coverage": dict(payload["source_coverage"])} if isinstance(payload.get("source_coverage"), dict) else {}),
        "recent_guidance": [_short_guidance(row) for row in guidance[:5] if isinstance(row, dict)],
        "agent_tree": {
            "counts": dict(tree.get("counts", {}) if isinstance(tree.get("counts"), dict) else {}),
            "active_agents": [_short_agent(row) for row in active[:8] if isinstance(row, dict)],
            "recent_agents": [_short_agent(row) for row in recent[:12] if isinstance(row, dict)],
        },
    }


def render_runtime_handoff_lines(value: Any, *, title: str = "Runtime Handoff") -> list[str]:
    payload = value if isinstance(value, dict) else {}
    guidance = payload.get("recent_guidance") if isinstance(payload.get("recent_guidance"), list) else []
    tree = payload.get("agent_tree") if isinstance(payload.get("agent_tree"), dict) else {}
    active = tree.get("active_agents") if isinstance(tree.get("active_agents"), list) else []
    recent = tree.get("recent_agents") if isinstance(tree.get("recent_agents"), list) else []
    if not guidance and not active and not recent:
        return []
    lines = [f"## {title}", ""]
    suggestion = str(payload.get("next_suggestion") or "")
    if suggestion:
        lines.append(f"- next_suggestion: {suggestion}")
    lines.extend(_guidance_lines(guidance))
    lines.extend(_active_agent_lines(active))
    if not active:
        lines.extend(_recent_agent_lines(recent))
    lines.append("")
    return lines


def _migrated_guidance_store(guidance_dir: Path):
    if guidance_dir.name != "guidance":
        return None, False
    from ..conversation.store import ConversationStore

    try:
        store = ConversationStore(guidance_dir.parent, initialize=False)
        return (store if store.guidance.is_db_backed_readonly() else None), False
    except (OSError, ValueError, sqlite3.Error):
        return None, True


def _marked_guidance_dirs_in_workspace(workspace: Path) -> tuple[list[Path], bool]:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import extract_user_owner_root

    split = extract_user_owner_root(workspace.parts)
    if split is None:
        return [], False
    owner_root, _ = split
    db_path = kept_files.db_path_for_root(owner_root, "user")

    def ask(conn: sqlite3.Connection) -> list:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone() is None:
            return []
        return conn.execute(
            "SELECT family FROM kept_families WHERE family LIKE 'user_guidance_table:%' AND enabled=1"
        ).fetchall()

    try:
        db_path.stat()
    except FileNotFoundError:  # absent: 这个人还没有 runtime.db。
        return [], False
    except OSError:
        return [], True
    try:
        rows = kept_files.peek(owner_root, ask)
    except (OSError, ValueError, sqlite3.Error):
        return [], True
    prefix_len = len("user_guidance_table:")
    found: list[Path] = []
    for (family_name,) in rows:
        conv_scope = str(family_name)[prefix_len:]
        gdir = owner_root.joinpath(*conv_scope.split("/"), "guidance")
        if _inside_workspace(gdir, workspace):
            found.append(gdir)
    return found, False


def _recent_guidance(workspace: Path, ids: list[str]) -> tuple[list[dict[str, Any]], bool]:
    from ..conversation.models import GUIDANCE_TARGET_TYPES

    workspace_resolved = workspace.resolve()
    id_set = {item for item in ids if item}
    if not id_set:
        return [], False
    guidance_dirs, partial = _guidance_dirs(workspace_resolved)
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    legacy_dirs: list[Path] = []
    for directory in guidance_dirs:
        migrated_store, unavailable = _migrated_guidance_store(directory)
        if unavailable:
            partial = True
            continue
        if migrated_store is None:
            legacy_dirs.append(directory)
            continue
        for item_id in ids:
            if not item_id:
                continue
            for target_type in sorted(GUIDANCE_TARGET_TYPES):
                entries, errors = migrated_store.guidance.recent_readonly_report(
                    target_type, item_id, limit=8
                )
                partial |= bool(errors)
                for entry in entries:
                    if entry.target_id in id_set and (
                        not entry.guidance_id or entry.guidance_id not in seen_ids
                    ):
                        if entry.guidance_id:
                            seen_ids.add(entry.guidance_id)
                        rows.append(entry.to_dict())
    if legacy_dirs:
        paths, unavailable = _guidance_candidate_files(legacy_dirs, ids)
        partial |= unavailable
        for path in paths:
            if not _inside_workspace(path, workspace_resolved):
                continue
            records, unreadable = _read_jsonl_dicts(path)
            partial |= unreadable
            for row in records:
                if str(row.get("target_id") or "").strip() in id_set:
                    gid = str(row.get("guidance_id") or "")
                    if not gid or gid not in seen_ids:
                        if gid:
                            seen_ids.add(gid)
                        rows.append(row)
    rows.sort(key=lambda row: _safe_float(row.get("created_at")), reverse=True)
    return [_guidance_row(row) for row in rows[:8]], partial


def _directory_children(directory: Path) -> tuple[list[Path], bool]:
    try:
        return sorted(directory.iterdir()), False
    except (FileNotFoundError, NotADirectoryError):  # absent: 这些普通布局都是可选的。
        return [], False
    except OSError:
        return [], True


def _guidance_candidate_files(guidance_dirs: list[Path], ids: list[str]) -> tuple[list[Path], bool]:
    candidates = []
    partial = False
    for directory in guidance_dirs:
        children, unavailable = _directory_children(directory)
        partial |= unavailable
        present = set(children)
        candidates.extend(path for item_id in ids for path in _guidance_exact_paths(directory, item_id) if unavailable or path in present)
        candidates.extend([path for path in children if path.match("*.jsonl")][:32])
    return _dedupe_paths(candidates), partial


def _guidance_dirs(workspace: Path) -> tuple[list[Path], bool]:
    marked, partial = _marked_guidance_dirs_in_workspace(workspace)
    candidates = [workspace / "guidance", workspace / "conversations/guidance", workspace / "work/guidance"]
    spaces_root = workspace / "workspace/runtime/workspaces"
    task_root = workspace / "tasks"
    for base, suffix in ((spaces_root, "conversations/guidance"), (task_root, "work/guidance")):
        if not _inside_workspace(base, workspace):
            continue
        children, unavailable = _directory_children(base)
        partial |= unavailable
        for child in children:
            if not _inside_workspace(child, workspace):
                continue
            candidates.append(child / suffix)
            if base == task_root:
                deeper, unavailable = _directory_children(child)
                partial |= unavailable
                candidates.extend(entry / suffix for entry in deeper)
    existing = []
    for path in candidates:
        if not _inside_workspace(path, workspace):
            continue
        present, unreadable = _guidance_directory_present(path)
        partial |= unreadable
        if present:
            existing.append(path)
    return _dedupe_paths([*marked, *existing]), partial


def _guidance_directory_present(path: Path) -> tuple[bool, bool]:
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False, False
    except OSError:
        return False, True
    return True, False


def _guidance_exact_paths(guidance_dir: Path, item_id: str) -> list[Path]:
    safe = _safe_file_stem(item_id)
    return [
        guidance_dir / f"{target_type}.{safe}.jsonl"
        for target_type in ("thread", "agent_run", "task", "case", "request")
    ]


def _guidance_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "guidance_id": str(row.get("guidance_id") or ""),
        "target_type": str(row.get("target_type") or ""),
        "target_id": str(row.get("target_id") or ""),
        "message": str(row.get("message") or ""),
        "sender": str(row.get("sender") or ""),
        "priority": str(row.get("priority") or ""),
        "created_at": _safe_float(row.get("created_at")),
    }


def _agent_tree_handoff(workspace: Path, ids: list[str]) -> dict[str, Any]:
    id_set = {item for item in ids if item}
    rows = [
        row
        for path in _agent_state_files(workspace, ids)
        if (row := _agent_state_payload(path)) and _agent_related_to_scope(row, id_set)
    ]
    return _agent_tree_payload(rows)


def _agent_tree_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "source": "workspace_task_agents",
        "counts": _agent_counts(rows),
        "active_agents": [row for row in rows if _active_status(row)][:12],
        "recent_agents": rows[:20],
    }


def _agent_state_files(workspace: Path, ids: list[str]) -> list[Path]:
    paths: list[Path] = []
    for item_id in ids:
        if item_id:
            paths.extend(_task_agent_state_files_for_task(workspace, item_id))
            paths.extend(_task_agent_state_files_for_id(workspace, item_id))
    paths.extend(_recent_task_agent_state_files(workspace))
    return _dedupe_paths([path for path in paths if path.exists() and _inside_workspace(path, workspace)])


def _task_agent_state_files_for_task(workspace: Path, item_id: str) -> list[Path]:
    task_dirs = [
        workspace / "tasks" / item_id,
        *sorted((workspace / "tasks").glob(f"*/{_safe_file_stem(item_id)}")),
    ]
    return [
        state_path
        for task_dir in task_dirs
        for state_path in sorted((task_dir / "work" / "agents").glob("*/canonical_state.json"))
    ]


def _task_agent_state_files_for_id(workspace: Path, item_id: str) -> list[Path]:
    return [
        path / "canonical_state.json"
        for pattern in ("*/work/agents/*", "*/*/work/agents/*")
        for path in sorted((workspace / "tasks").glob(pattern))
        if path.is_dir() and path.name == item_id and (path / "canonical_state.json").exists()
    ]


def _recent_task_agent_state_files(workspace: Path) -> list[Path]:
    tasks_dir = workspace / "tasks"
    if not tasks_dir.exists():
        return []
    paths = [
        path
        for pattern in ("*/work/agents/*/canonical_state.json", "*/*/work/agents/*/canonical_state.json")
        for path in tasks_dir.glob(pattern)
        if path.is_file()
    ]
    return sorted(paths, key=_path_mtime, reverse=True)[:512]


def _agent_state_payload(path: Path, *, state_reader: Callable[[Path], dict[str, Any]] | None = None) -> dict[str, Any]:
    try:
        payload = state_reader(path) if state_reader is not None else _read_json_dict(path)
    except (OSError, ValueError):
        return {}
    if not payload:
        return {}
    attrs = payload.get("attributes")
    return {
        "run_id": str(payload.get("run_id") or payload.get("id") or path.parent.name),
        "parent_run_id": str(payload.get("parent_run_id") or payload.get("parent_id") or ""),
        "root_run_id": str(payload.get("root_run_id") or payload.get("root_id") or ""),
        "task_id": str(payload.get("task_id") or ""),
        **({"request_id": str(attrs.get("conversation_request_id") or "")} if state_reader is not None and isinstance(attrs, dict) else {}),
        "status": str(payload.get("status") or ""),
        "current_tool": str(payload.get("current_tool") or ""),
        "last_progress_summary": str(payload.get("last_progress_summary") or payload.get("latest_summary") or ""),
        "state_ref": str(path),
        "updated_at": _safe_float(payload.get("updated_at")),
    }


def read_scoped_fact_text(path: Path, workspace: Path) -> str:
    from ..user_space import kept_files, read_packed_turn_file

    relative = path.absolute().relative_to(workspace)
    if ".." in relative.parts or not _inside_workspace(path, workspace):
        raise ValueError("runtime fact outside workspace")
    if kept_files.active_ref(path) is not None:
        try:
            info = kept_files.stat_file(path)
        except FileNotFoundError:  # absent: 这一份可能仍是磁盘散件或已归到月段。
            info = None
        if info is not None:
            if info.st_size > _AGENT_STATE_MAX_BYTES:
                raise OSError("kept fact exceeds scoped read budget")
            data, _ = kept_files.read_slice(path, 0, info.st_size)
            if len(data) != info.st_size or kept_files.stat_file(path) != info:
                raise OSError("kept fact changed during scoped read")
            return data.decode("utf-8")
    snapshot = read_bytes_snapshot_beneath(workspace, relative.parts, max_bytes=_AGENT_STATE_MAX_BYTES)
    if snapshot is None:
        # 原件已结算打包的运行事实读月段原字节；其它文件缺失照旧。
        packed = read_packed_turn_file(path)
        if packed is None:
            raise FileNotFoundError(path)
        if len(packed.data) > _AGENT_STATE_MAX_BYTES:
            raise OSError("packed fact exceeds scoped read budget")
        return packed.data.decode("utf-8")
    return snapshot.content.decode("utf-8")


def _agent_related_to_scope(row: dict[str, Any], id_set: set[str]) -> bool:
    if not id_set:
        return False
    return any(
        str(row.get(field) or "").strip() in id_set
        for field in ("run_id", "parent_run_id", "root_run_id", "task_id", "request_id")
    )


def _agent_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {"total": len(rows)}
    for row in rows:
        status = _agent_status_bucket(row.get("status"))
        counts[status] = counts.get(status, 0) + 1
    return counts


def _agent_status_bucket(value: object) -> str:
    status = str(value or "").strip()
    bucket_statuses = frozenset({
        TaskStatus.DONE.value,
        TaskStatus.RUNNING.value,
        TaskStatus.PLANNING.value,
        TaskStatus.PENDING.value,
        TaskStatus.BLOCKED.value,
        TaskStatus.FAILED.value,
        TaskStatus.TIMEOUT.value,
        TaskStatus.CHANNEL_ERROR.value,
        TaskStatus.ABANDONED.value,
        TaskStatus.CANCELLED.value,
        TaskStatus.TAKEN_OVER.value,
    })
    if task_status_in(status, bucket_statuses):
        return task_status_reason_code(status)
    return "unknown"


def _active_status(row: dict[str, Any]) -> bool:
    # Terminal child states stay in recent evidence but must not be resumed as active work.
    return not task_status_in(row.get("status"), SUBAGENT_TERMINAL_STATUSES)


def _short_guidance(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "target_type": str(row.get("target_type") or ""),
        "target_id": str(row.get("target_id") or ""),
        "message": str(row.get("message") or ""),
        "sender": str(row.get("sender") or ""),
    }


def _short_agent(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": str(row.get("run_id") or ""),
        "parent_run_id": str(row.get("parent_run_id") or ""),
        "root_run_id": str(row.get("root_run_id") or ""),
        "status": str(row.get("status") or ""),
        "current_tool": str(row.get("current_tool") or ""),
        "last_progress_summary": str(row.get("last_progress_summary") or ""),
        "state_ref": str(row.get("state_ref") or ""),
    }


def _guidance_lines(rows: list[Any]) -> list[str]:
    return [f"- guidance: {row.get('message')}" for row in rows[:5] if isinstance(row, dict) and row.get("message")]


def _active_agent_lines(rows: list[Any]) -> list[str]:
    return [
        f"- active_agent: {row.get('run_id', '')} status={row.get('status', '')} "
        f"tool={row.get('current_tool', '')} note={row.get('last_progress_summary', '')}"
        for row in rows[:5]
        if isinstance(row, dict)
    ]


def _recent_agent_lines(rows: list[Any]) -> list[str]:
    return [
        f"- recent_agent: {row.get('run_id', '')} status={row.get('status', '')} "
        f"tool={row.get('current_tool', '')} note={row.get('last_progress_summary', '')}"
        for row in rows[:8]
        if isinstance(row, dict)
    ]


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(read_private_text(path))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_jsonl_dicts(path: Path) -> tuple[list[dict[str, Any]], bool]:
    try:
        # JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
        lines = jsonl_lines(read_private_text(path))
    except (OSError, UnicodeError):
        return [], True
    rows = []
    partial = False
    for line in lines:
        if not line.strip():
            continue
        payload = _json_line(line)
        if isinstance(payload, dict):
            rows.append(payload)
        else:
            partial = True
    return rows, partial


def _json_line(line: str) -> object:
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return None


def _inside_workspace(path: Path, workspace: Path) -> bool:
    try:
        resolved = path.resolve()
        root = workspace.resolve()
    except OSError:
        return False
    return root in (resolved, *resolved.parents)


def _dedupe_paths(values: list[Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[str] = set()
    for value in values:
        key = str(value)
        if key not in seen:
            result.append(value)
            seen.add(key)
    return result


def _safe_file_stem(value: str) -> str:
    return "".join(char if char.isalnum() or char in "._-" else "-" for char in str(value or "")).strip("-") or "run"


def _safe_float(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _path_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


__all__ = ["build_runtime_handoff", "render_runtime_handoff_lines", "runtime_handoff_payload"]
