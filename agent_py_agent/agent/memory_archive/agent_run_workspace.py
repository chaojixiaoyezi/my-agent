
# LLM: agent-run 工作区路径与同步写入的唯一入口；findings/lessons 等工具账本只在这里登记路径，
#   同步写入只合并 findings，从不创建或覆盖工具独占的 lessons.jsonl。
# 模块用途: 为每个子代理 run 建立并同步 tasks/<task_id>/work/agents/<run_id>/ 下的恢复与接管文件。
from __future__ import annotations

"""minimal agent-run workspaces inside a runtime-memory task workspace.

Human version:
Each subagent run now gets a small filesystem workspace under
`tasks/<task_id>/work/agents/<run_id>/`. This workspace is the recovery and
takeover surface for the run.
"""

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common import nofollow_fs
from ..common.json_io import (
    _locked_json_path,
    append_private_jsonl_records,
    write_private_json_file_atomic,
    write_private_jsonl_records,
    write_private_text_file_atomic,
)
from ..path_access_policy import PathAccessPolicy, owner_home_by_layout, real_path


# LLM: 这里是 agent-run 工作区各文件路径的唯一声明；lessons_jsonl 只登记位置，由 record_lesson 工具经
#   subagents/lesson_ledger.py 追加，本模块的同步写入（ensure_agent_run_workspace）不得创建或覆盖它。
# 类用途: 列出一个子代理 run 工作区里的全部固定文件与目录路径。
@dataclass(frozen=True)
class AgentRunWorkspacePaths:
    """Concrete files for one task-local agent run workspace."""

    root: Path
    agent_yaml: Path
    state_json: Path
    task_md: Path
    timeline_jsonl: Path
    events_jsonl: Path
    checkpoint_json: Path
    summary_md: Path
    final_report_md: Path
    findings_jsonl: Path
    lessons_jsonl: Path
    artifacts_jsonl: Path
    inbox_dir: Path
    outbox_dir: Path
    artifacts_dir: Path


@dataclass(frozen=True)
class EnsureAgentRunWorkspaceRequest:
    """Bundle inputs for syncing one agent-run workspace."""

    root: Path
    task: Any
    task_id: str
    now: float
    published_root: Path | None = None


def ensure_agent_run_workspace(
    request: EnsureAgentRunWorkspaceRequest | Path | None = None,
    task: Any | None = None,
    *,
    root: Path | None = None,
    task_id: str | None = None,
    now: float | None = None,
) -> AgentRunWorkspacePaths:
    """Create/update the Phase 1 agent-run workspace skeleton for a subagent task.

    LLM: 唯一物化入口：写目录、任务与子运行状态、共享账本、产物索引和日账；不能为创建前估算调用。
      这些文件都带子代理正文（目标、摘要、最终报告），落盘一律走私有原子写（文件 0600、目录 0700），
      增量账本走私有追加；原子替换由 json_io 的私有写封装完成，替换时不抄回旧权限。
    函数用途: 保存子代理对应的工作区和运行引用，保留父任务状态的锁内合并及原写入顺序。
    """

    inputs = _coerce_ensure_request(request, task, root=root, task_id=task_id, now=now)
    anchor_root, root_parts = resolve_agent_run_subpath(inputs.root, task_root=field_path_text(inputs.task, "task_workspace_dir"), create_home=True, for_write=True)
    paths, canonical = agent_run_workspace_paths(inputs.root), agent_run_workspace_paths(anchor_root.joinpath(*root_parts))
    _ensure_directories(anchor_root, root_parts)
    run_aux_write(lambda: _write_agent_yaml_if_missing(anchor_root, (*root_parts, "agent.yaml"), inputs.task, inputs.task_id, inputs.now))
    write_private_json_file_atomic(canonical.state_json, _state_payload(inputs.task, inputs.task_id, inputs.now), sort_keys=False)
    _write_markdown(canonical.task_md, _task_markdown(inputs.task, inputs.task_id))
    write_private_json_file_atomic(canonical.checkpoint_json, _checkpoint_payload(inputs.task, inputs.task_id, inputs.now), sort_keys=False)
    _write_markdown(canonical.summary_md, _summary_markdown(inputs.task, inputs.task_id))
    run_aux_write(lambda: _write_final_report(canonical.final_report_md, inputs.task, inputs.task_id, resolved=(anchor_root, (*root_parts, "final_report.md"))))
    _write_findings(canonical.findings_jsonl, inputs.task, inputs.now)
    event = _timeline_event(inputs.task, inputs.task_id, inputs.now)
    for path in (canonical.timeline_jsonl, canonical.events_jsonl):
        if inputs.published_root is None:
            _append_timeline(path, event)
        else:
            # 暂存目录是本次独占的空目录，首行和其它文件一样在发布前刷盘。
            write_private_jsonl_records(path, [event])
    records = agent_run_artifact_records(canonical, inputs.task, inputs.task_id, inputs.now, published_root=inputs.published_root or inputs.root)
    write_private_jsonl_records(canonical.artifacts_jsonl, records)
    return paths


def _coerce_ensure_request(
    request: EnsureAgentRunWorkspaceRequest | Path | None,
    task: Any | None,
    *,
    root: Path | None,
    task_id: str | None,
    now: float | None,
) -> EnsureAgentRunWorkspaceRequest:
    if isinstance(request, EnsureAgentRunWorkspaceRequest):
        return request
    resolved_root = root if root is not None else request
    if resolved_root is None or task is None or task_id is None or now is None:
        raise TypeError("ensure_agent_run_workspace requires root, task, task_id, and now")
    return EnsureAgentRunWorkspaceRequest(
        root=Path(resolved_root),
        task=task,
        task_id=task_id,
        now=now,
    )


# LLM: 纯路径计算、不触碰文件；lessons.jsonl 与 findings.jsonl 同在 run 根目录，改名会让已有账本失联。
# 函数用途: 按 run 工作区根目录算出全部固定文件路径。
def agent_run_workspace_paths(root: Path) -> AgentRunWorkspacePaths:
    """Return all Phase 1 files for an agent-run workspace root."""

    return AgentRunWorkspacePaths(
        root=root,
        agent_yaml=root / "agent.yaml",
        state_json=root / "state.json",
        task_md=root / "task.md",
        timeline_jsonl=root / "timeline.jsonl",
        events_jsonl=root / "events.jsonl",
        checkpoint_json=root / "checkpoint.json",
        summary_md=root / "summary.md",
        final_report_md=root / "final_report.md",
        findings_jsonl=root / "findings.jsonl",
        lessons_jsonl=root / "lessons.jsonl",
        artifacts_jsonl=root / "artifacts.jsonl",
        inbox_dir=root / "inbox",
        outbox_dir=root / "outbox",
        artifacts_dir=root / "artifacts",
    )


def field_path_text(obj: object, first: str, second: str = "") -> str:
    # absent: 本地非托管运行、只读投影或阶段化任务对象未挂载可选路径字段时为空
    return next((str(v).strip() for k in (first, second) if k and isinstance(v := getattr(obj, k, ""), str | Path) and str(v).strip()), "")


def run_file_homes(manager: Any) -> tuple[str, ...]:
    """子代理文件归哪些目录管。本人目录在前。配置把子代理目录放到别处时，配置的目录也算。两者都由宿主给出，不取自任务记录。"""
    homes = field_path_text(manager, "owner_scope_root", "owner_home_dir"), field_path_text(manager, "workspace")
    return tuple(filter(None, homes)) if homes[0] else ()


def run_aux_write(step: Any) -> None:
    try:
        step()
    except nofollow_fs.NoFollowPathError as exc:  # keep: 单个辅助文件遇链接拒写并告警，不阻断子代理启动与权威终态收口
        logging.getLogger(__name__).warning("拒绝通过符号链接写入子代理辅助文件: %s", exc)


def resolve_agent_run_subpath(
    path: str | Path, *, task_root: object = "", homes: tuple[str, ...] = (), create_home: bool = False, for_write: bool = False,
) -> tuple[Path, tuple[str, ...]]:
    target = Path(os.path.abspath(path))
    tw = Path(os.path.abspath(s)) if isinstance(task_root, str | Path) and (s := str(task_root).strip()) else None
    known = [Path(os.path.abspath(home)) for home in homes]
    cand = next((home for home in known if target.is_relative_to(home) or target.is_relative_to(real_path(home))),
                known[0] if known else owner_home_by_layout(tw) if tw is not None else None)
    home = cand if cand is not None else owner_home_by_layout(target)
    if home is not None and os.path.islink(home):
        raise nofollow_fs.NoFollowPathError(f"拒绝跟随个人目录根链接: {home}")
    if cand is not None:
        rc = real_path(cand)
        if not (target.is_relative_to(cand) or target.is_relative_to(rc)):
            raise nofollow_fs.NoFollowPathError(f"拒绝访问越出个人目录的路径: {target}")
        home = cand if target.is_relative_to(cand) else rc
    if home is not None and not os.path.lexists(home):
        if not create_home:
            return home, target.relative_to(home).parts
        nofollow_fs.ensure_private_dir(home.parent)
        nofollow_fs.ensure_private_dir(home, canonical_root=home.parent)
    wa = next((i for i in range(1, len(target.parts) - 1) if target.parts[i:i + 2] == ("work", "agents")), 0)
    anchor = (Path(*target.parts[:wa]) if wa and (home is None or Path(*target.parts[:wa]).is_relative_to(home))
              else tw if tw is not None and target != tw and target.is_relative_to(tw) and (home is None or tw.is_relative_to(home))
              else home if home is not None and target != home and target.is_relative_to(home) and target.relative_to(home).parts[0] == "agents"
              else target.parent.parent if target.parent.name in {"reports", "logs"} and len(target.parent.parts) > 1 and (home is None or target.parent.parent.is_relative_to(home))
              else target.parent)
    existing, missing = nofollow_fs.split_existing_anchor(anchor, resolve_parent=False)
    real_existing, rel = real_path(existing), target.relative_to(anchor).parts
    if os.path.islink(existing) and not real_existing.is_dir():
        raise nofollow_fs.NoFollowPathError(f"拒绝跟随指向非目录目标的链接: {target}")
    if home is None:
        real_dir, extra = nofollow_fs.split_existing_anchor(real_existing, resolve_parent=False)
        return real_dir, (*extra, *missing, *rel)
    real_home = real_path(home)
    if not real_existing.is_relative_to(real_home):
        raise nofollow_fs.NoFollowPathError(f"拒绝跟随越出个人目录的链接: {target}")
    if existing.is_relative_to(home) and real_existing != real_home.joinpath(*existing.relative_to(home).parts):
        pol = PathAccessPolicy.from_values(owner_scope_root=real_home)
        if not (decision := (pol.check_write if for_write else pol.check)(real_existing.joinpath(*missing, *rel))).allowed:
            raise nofollow_fs.NoFollowPathError(decision.message or f"拒绝跟随指向受保护目录的链接: {target}")
    return real_home, (*real_existing.relative_to(real_home).parts, *missing, *rel)


def write_agent_run_text_nofollow(
    path: str | Path, text: str, *, task_root: object = "", homes: tuple[str, ...] = (), resolved: tuple[Path, tuple[str, ...]] | None = None,
) -> None:
    root, parts = resolved or resolve_agent_run_subpath(path, task_root=task_root, homes=homes, create_home=True, for_write=True)
    try:
        nofollow_fs.write_text_atomic_beneath(root, parts, text)
    except nofollow_fs.NoFollowPathError as exc:
        raise nofollow_fs.NoFollowPathError(f"拒绝通过符号链接或非常规文件写入子代理文件: {path}") from exc


def read_agent_run_bytes_nofollow(path: str | Path, *, task_root: object = "", homes: tuple[str, ...] = ()) -> bytes | None:
    root, parts = resolve_agent_run_subpath(path, task_root=task_root, homes=homes, create_home=False, for_write=False)
    try:
        return nofollow_fs.read_bytes_beneath(root, parts)
    except nofollow_fs.NoFollowPathError as exc:
        raise nofollow_fs.NoFollowPathError(f"拒绝通过符号链接或非常规文件读取子代理文件: {path}") from exc


# 函数用途: 建好运行目录和固定的几个子目录；从锚点起逐级不跟链接，已有的目录不动，没有目录句柄的平台也能建。
def _ensure_directories(anchor_root: Path, root_parts: tuple[str, ...]) -> None:
    root = anchor_root.joinpath(*root_parts)
    try:
        for sub in ((), ("inbox",), ("outbox",), ("artifacts", "tool_outputs"), ("artifacts", "reports")):
            nofollow_fs.ensure_private_dir(root.joinpath(*sub), canonical_root=anchor_root)
    except nofollow_fs.NoFollowPathError as exc:
        raise nofollow_fs.NoFollowPathError(f"拒绝跟随子代理运行工作区内的链接: {root}") from exc


def agent_run_artifact_records(
    paths: AgentRunWorkspacePaths,
    task: Any,
    task_id: str,
    now: float,
    *,
    published_root: Path | None = None,
) -> list[dict[str, object]]:
    run_id = str(getattr(task, "id", ""))
    records: list[dict[str, object]] = [
        {
            "version": 1,
            "kind": "final_report",
            "task_id": task_id,
            "run_id": run_id,
            "path": str((published_root or paths.root) / paths.final_report_md.name),
            "exists": paths.final_report_md.exists(),
            "scope": "task_local_subagent",
            "updated_at": now,
        }
    ]
    for kind, refs in (
        ("artifact_ref", list(getattr(task, "artifact_refs", []) or [])),
        ("evidence_ref", list(getattr(task, "evidence_refs", []) or [])),
    ):
        records.extend(_agent_run_ref_records(kind, refs, {"task_id": task_id, "run_id": run_id, "updated_at": now}))
    return records


def _agent_run_ref_records(kind: str, refs: list[object], context: dict[str, object]) -> list[dict[str, object]]:
    return [
        {
            "version": 1,
            "kind": kind,
            "task_id": context["task_id"],
            "run_id": context["run_id"],
            "ref": str(ref),
            "scope": "task_local_subagent",
            "updated_at": context["updated_at"],
        }
        for ref in refs
    ]


def _state_payload(task: Any, task_id: str, now: float) -> dict[str, object]:
    return {
        "version": 1,
        "task_id": task_id,
        "run_id": str(getattr(task, "id", "")),
        "parent_run_id": str(getattr(task, "parent_id", "")),
        "root_task_id": task_id,
        "depth": int(getattr(task, "depth", 0) or 0),
        "status": str(getattr(task, "status", "")),
        "verification_status": str(getattr(task, "verification_status", "")),
        "progress": float(getattr(task, "progress", 0.0) or 0.0),
        "current_step": str(getattr(task, "current_step", "")),
        "latest_summary": str(getattr(task, "latest_summary", "")),
        "blockers": list(getattr(task, "blockers", []) or []),
        "artifact_refs": list(getattr(task, "artifact_refs", []) or []),
        "evidence_refs": list(getattr(task, "evidence_refs", []) or []),
        "updated_at": now,
    }


def _checkpoint_payload(task: Any, task_id: str, now: float) -> dict[str, object]:
    return {
        "version": 1,
        "task_id": task_id,
        "run_id": str(getattr(task, "id", "")),
        "status": str(getattr(task, "status", "")),
        "progress": float(getattr(task, "progress", 0.0) or 0.0),
        "current_step": str(getattr(task, "current_step", "")),
        "latest_summary": str(getattr(task, "latest_summary", "")),
        "blockers": list(getattr(task, "blockers", []) or []),
        "artifact_refs": list(getattr(task, "artifact_refs", []) or []),
        "evidence_refs": list(getattr(task, "evidence_refs", []) or []),
        "task_checkpoint_ref": str(getattr(task, "checkpoint_json", "")),
        "task_status_report_ref": str(getattr(task, "status_report_json", "")),
        "updated_at": now,
    }


def _timeline_event(task: Any, task_id: str, now: float) -> dict[str, object]:
    return {
        "ts": now,
        "event": "agent_run_workspace_synced",
        "task_id": task_id,
        "run_id": str(getattr(task, "id", "")),
        "status": str(getattr(task, "status", "")),
        "summary": str(getattr(task, "latest_summary", "")),
    }


def _write_agent_yaml_if_missing(root: Path, parts: tuple[str, ...], task: Any, task_id: str, now: float) -> None:
    if nofollow_fs.regular_file_exists_beneath(root, parts):
        return
    content = (
        "version: 1\n"
        f'run_id: "{_yaml_quote(str(getattr(task, "id", "")))}"\n'
        f'root_task_id: "{_yaml_quote(task_id)}"\n'
        f'parent_run_id: "{_yaml_quote(str(getattr(task, "parent_id", "")))}"\n'
        f'agent_name: "{_yaml_quote(str(getattr(task, "agent_name", "")))}"\n'
        f'role: "{_yaml_quote(str(getattr(task, "role", "")))}"\n'
        f'owner: "{_yaml_quote(str(getattr(task, "owner", "")))}"\n'
        f"depth: {int(getattr(task, 'depth', 0) or 0)}\n"
        f"created_at: {float(getattr(task, 'created_at', 0.0) or now)}\n"
        "visibility: task-local\n"
        "memory_scope: run_workspace\n"
    )
    write_agent_run_text_nofollow(root.joinpath(*parts), content, resolved=(root, parts))


def _task_markdown(task: Any, task_id: str) -> str:
    plan_lines = "\n".join(f"- {item}" for item in list(getattr(task, "plan", []) or [])) or "- 暂无"
    acceptance_checks = list(getattr(task, "acceptance_checks", []) or [])
    acceptance_lines = "\n".join(f"- [ ] {item}" for item in acceptance_checks) or "- [ ] 未设置"
    return (
        "# Task\n\n"
        f"- task_id: {task_id}\n"
        f"- run_id: {getattr(task, 'id', '')}\n"
        f"- agent_run_workspace: {getattr(task, 'agent_run_workspace_dir', '')}\n\n"
        "## Goal\n\n"
        f"{getattr(task, 'goal', '') or '待填写'}\n\n"
        "## Plan\n\n"
        f"{plan_lines}\n\n"
        "## Acceptance\n\n"
        f"{acceptance_lines}\n"
    )


def _summary_markdown(task: Any, task_id: str) -> str:
    latest = str(getattr(task, "latest_summary", "")) or "暂无"
    return (
        "# Summary\n\n"
        f"- task_id: {task_id}\n"
        f"- run_id: {getattr(task, 'id', '')}\n"
        f"- status: {getattr(task, 'status', '')}\n"
        f"- current_step: {getattr(task, 'current_step', '') or getattr(task, 'status', '')}\n\n"
        "## Latest\n\n"
        f"{latest}\n"
    )


def _write_final_report(path: Path, task: Any, task_id: str, *, resolved: tuple[Path, tuple[str, ...]] | None = None) -> None:
    result = str(getattr(task, "result", ""))
    # final_report 可由代理/用户发表；宿主仅拥有缺失文件与同身份旧模板占位。
    # 正常write_file的同一宿主报告叶共用此发布锁；外部编辑不在此互斥合同内。
    content = (
        "# Final Report\n\n"
        f"- task_id: {task_id}\n"
        f"- run_id: {getattr(task, 'id', '')}\n"
        f"- status: {getattr(task, 'status', '')}\n\n"
        "## Result\n\n"
        f"{result or '待完成后填写'}\n"
    )
    root, parts = resolved or resolve_agent_run_subpath(path, task_root=field_path_text(task, "task_workspace_dir"), create_home=True, for_write=True)
    if not _host_report_can_publish(root, parts, task, task_id, bool(result)):
        return
    with _locked_json_path(root.joinpath(*parts)):
        if _host_report_can_publish(root, parts, task, task_id, bool(result)):
            write_agent_run_text_nofollow(path, content, resolved=(root, parts))


def _host_report_can_publish(root: Path, parts: tuple[str, ...], task: Any, task_id: str, has_result: bool) -> bool:
    """有界核对宿主旧模板；锁外只作跳过优化，发表前同锁重核。"""
    try:
        previous = nofollow_fs.read_bytes_beneath(root, parts, max_bytes=2048)
    except nofollow_fs.NoFollowPathError as exc:
        raise nofollow_fs.NoFollowPathError(f"拒绝跟随链接读取或覆盖终态报告: {root.joinpath(*parts)}") from exc
    except ValueError:  # 超过旧模板上界的正文归用户/代理，不读全文。
        return False
    if previous is None:
        return True
    if not has_result:
        return False
    prefix = ("# Final Report\n\n" + f"- task_id: {task_id}\n"
              + f"- run_id: {getattr(task, 'id', '')}\n" + "- status: ").encode()
    return re.fullmatch(re.escape(prefix) + rb"[^\r\n]*\n\n## Result\n\n"
                        + "待完成后填写\n".encode(), previous) is not None


def _write_findings(path: Path, task: Any, now: float) -> None:
    # 增量结论账(收尾一公里):findings.jsonl 里可能有宿主审计链边干边写的行,
    # task.findings 只有最终结果块解析出的行。曾整文件覆盖写——收尾一崩/最终块缺失,
    # 工具行全灭。改按 id 幂等合并(与 shared 侧同一把尺),两边都留。
    from .shared_workspace import _finding_records, _merge_jsonl_by_id

    _merge_jsonl_by_id(path, _finding_records(task, now))


def _write_markdown(path: Path, content: str) -> None:
    write_private_text_file_atomic(path, content)


def _append_timeline(path: Path, payload: dict[str, object]) -> None:
    if _last_event_signature(path) == _event_signature(payload):
        return
    append_private_jsonl_records(path, [payload])


def _last_event_signature(path: Path) -> tuple[object, ...] | None:
    from .tail_lines import last_event_signature

    return last_event_signature(path, _event_signature)


def _event_signature(payload: dict[str, object]) -> tuple[object, ...]:
    return (
        payload.get("event"),
        payload.get("task_id"),
        payload.get("run_id"),
        payload.get("status"),
        payload.get("summary"),
    )


def _yaml_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


__all__ = ["AgentRunWorkspacePaths", "EnsureAgentRunWorkspaceRequest", "agent_run_workspace_paths",
           "ensure_agent_run_workspace", "field_path_text", "read_agent_run_bytes_nofollow",
           "resolve_agent_run_subpath", "run_aux_write", "run_file_homes", "write_agent_run_text_nofollow"]
