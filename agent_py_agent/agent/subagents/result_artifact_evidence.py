
"""Normalize subagent artifact refs onto the current task-local registry.

This module is deliberately read/registration oriented: it resolves refs that a
subagent reported, registers existing local artifacts, and preserves unresolved
text as recovery hints. It must not turn a missing artifact into a task failure;
closeout and the parent model decide what to do with incomplete delivery.
"""

# LLM: 产物规范化仅登记现有文件；不能从声明生成产物或自动复制到另一个目录。
# 模块用途: 解析结果中的文件引用并登记证据，缺失产物如实交回父级判断。
from __future__ import annotations

import json
import logging
from pathlib import Path

from ..artifacts.registry import ArtifactRegistration, register_artifact
from ..common.bounded_walk import bounded_walk
from ..common.nofollow_fs import NoFollowPathError, is_admin_home, resolve_owner_path
from ..model_visible_refs import has_placeholder_path_segment
from ..path_access_policy import owner_home_by_layout
from ..runtime_errors import runtime_error_report
from .evidence_packet_serializer import serialize_evidence_packet as _packet_payload
from .models import EvidencePacket, SubAgentTask
from .result_artifact_roots import (
    artifact_candidate_roots,
    artifact_suffix_roots,
)
from .services.agent_run_state import read_agent_state_payload
from .utils import _merge_list, _new_id


def artifact_ref(item: dict[str, object]) -> str:
    return str(item.get("path") or "").strip()


def normalize_artifact_items(task: SubAgentTask, artifacts: list[dict[str, object]]) -> list[dict[str, object]]:
    normalized: list[dict[str, object]] = []
    for item in artifacts:
        copied = _normalized_artifact_item(task, item)
        if copied is not None:
            copied = _with_registry_ref(task, copied)
            normalized.append(copied)
    return normalized


def _normalized_artifact_item(task: SubAgentTask, item: object) -> dict[str, object] | None:
    if not isinstance(item, dict):
        return None
    copied = dict(item)
    if has_placeholder_path_segment(copied.get("path")):
        return None
    resolved = normalize_artifact_ref(task, copied.get("path"))
    if resolved:
        copied["path"] = resolved
    return copied


def _with_registry_ref(task: SubAgentTask, item: dict[str, object]) -> dict[str, object]:
    ref = artifact_ref(item)
    path = _existing_local_path(ref)
    root = _registry_workspace_root(task)
    if path is None or root is None:
        return item
    if not _within_reach(task, root, path):
        logging.getLogger(__name__).warning("ARTIFACT_REGISTRATION_REFUSED 未登记该引用：文件不在本人目录，也不在派给它的目录里")
        return item
    try:
        registered = register_artifact(
            ArtifactRegistration(
                workspace_root=resolve_owner_path(root.parent) / root.name,
                path=path,
                artifact_id=str(item.get("artifact_id") or ""),
                run_id=task.id,
                task_id=task.root_id or task.id,
                agent_id=task.id,
                kind=str(item.get("kind") or ""),
                source="subagent_result",
                created_by_tool="subagent_runner",
            )
        )
    except NoFollowPathError as exc:
        logging.getLogger(__name__).warning("ARTIFACT_REGISTRATION_REFUSED 未登记该引用：%s", exc)
        return item
    _append_task_registry_ref(task, registered.to_dict())
    return {**item, "artifact_id": registered.artifact_id, "registry_ref": registered.to_dict()}


def _append_task_registry_ref(task: SubAgentTask, record: dict[str, object]) -> None:
    raw_attrs = getattr(task, "attributes", {})
    attrs = dict(raw_attrs) if isinstance(raw_attrs, dict) else {}
    refs = attrs.get("artifact_registry_refs")
    rows = [item for item in refs if isinstance(item, dict)] if isinstance(refs, list) else []
    artifact_id = str(record.get("artifact_id") or "")
    rows = [item for item in rows if str(item.get("artifact_id") or "") != artifact_id]
    rows.append(record)
    attrs["artifact_registry_refs"] = rows
    task.attributes = attrs


# LLM: 子代理回报的路径只是它写的字，宿主不能因此替它打开机器上别的文件；够得着的只有本人目录和派活时交给它的目录。
# 函数用途: 判断回报的文件是不是这个子代理自己够得着的。
def _within_reach(task: SubAgentTask, root: Path, path: Path) -> bool:
    home = owner_home_by_layout(root.absolute())
    if home is None or is_admin_home(home):
        return True
    target = path.resolve()
    return any(target.is_relative_to(base.resolve()) for base in (home, *artifact_candidate_roots(task)))


def _registry_workspace_root(task: SubAgentTask) -> Path | None:
    task_workspace = _existing_local_path(getattr(task, "task_workspace_dir", ""))
    if task_workspace is not None and task_workspace.is_dir():
        return task_workspace
    task_dir = _existing_local_path(getattr(task, "task_dir", ""))
    if task_dir is not None:
        return task_dir if task_dir.is_dir() else task_dir.parent
    return None


def normalize_artifact_ref(task: SubAgentTask, value: object) -> str:
    text = str(value or "").strip()
    if not text or "://" in text or has_placeholder_path_segment(text):
        return text
    try:
        path = Path(text).expanduser()
    except OSError:
        return text
    if path.is_absolute():
        if path.exists():
            return str(path)
        child_ref = _resolve_child_artifact_ref(task, text)
        return str(child_ref) if child_ref is not None else text
    resolved = _resolve_relative_artifact(task, path)
    if resolved is not None:
        return str(resolved)
    child_ref = _resolve_child_artifact_ref(task, text)
    return str(child_ref) if child_ref is not None else text


def _resolve_relative_artifact(task: SubAgentTask, path: Path) -> Path | None:
    direct_roots = artifact_candidate_roots(task)
    for root in direct_roots:
        candidate = root / path
        if candidate.exists():
            return candidate
    return _resolve_by_suffix(path, artifact_suffix_roots(task))


# LLM: 只在所有根完整遍历且恰好一个匹配时解析；截断与多匹配都返回不确定。
# 函数用途: 在有界扫描内核实后缀唯一性，不把首个匹配冒充唯一产物。
def _resolve_by_suffix(path: Path, roots: list[Path]) -> Path | None:
    parts = path.parts
    if not parts:
        return None
    matches: list[Path] = []
    for root in roots:
        result = bounded_walk(root, include=lambda entry: entry.name == parts[-1] and _path_has_suffix(Path(entry.path), parts))
        if result.truncated:
            return None
        matches.extend(result.paths)
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


def _resolve_child_artifact_ref(task: SubAgentTask, text: str) -> Path | None:
    name = _safe_path_name(text)
    if not name:
        return None
    matches: list[Path] = []
    for child_id in _child_ids_for_ref(task, text):
        matches.extend(_matching_child_artifact_refs(task, child_id, name))
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


def _matching_child_artifact_refs(task: SubAgentTask, child_id: str, name: str) -> list[Path]:
    matches: list[Path] = []
    for ref in _child_task_artifact_refs(task, child_id):
        path = _existing_local_path(ref)
        if path is not None and path.name == name:
            matches.append(path)
    return matches


def _child_ids_for_ref(task: SubAgentTask, text: str) -> list[str]:
    child_ids = [str(item or "").strip() for item in getattr(task, "child_ids", []) or []]
    child_ids = [item for item in child_ids if item]
    hinted = [item for item in child_ids if item in text]
    return hinted or child_ids


def _child_task_artifact_refs(task: SubAgentTask, child_id: str) -> list[str]:
    child_task = _child_task_json_path(task, child_id)
    if child_task is None:
        return []
    try:
        payload = read_agent_state_payload(child_task)
    except (OSError, json.JSONDecodeError, TypeError, FileNotFoundError) as exc:
        _append_artifact_ref_load_error(task, child_id, child_task, exc)
        return []
    refs = payload.get("artifact_refs")
    if not isinstance(refs, list):
        return []
    return [str(ref or "").strip() for ref in refs if str(ref or "").strip()]


def _append_artifact_ref_load_error(
    task: SubAgentTask,
    child_id: str,
    path: Path,
    exc: BaseException,
) -> None:
    report = runtime_error_report(exc, context="subagent.artifact_refs.child_state")
    report["child_run_id"] = child_id
    report["path"] = str(path)
    raw_attrs = getattr(task, "attributes", {})
    attrs = dict(raw_attrs) if isinstance(raw_attrs, dict) else {}
    existing = attrs.get("artifact_ref_load_errors")
    rows = [item for item in existing if isinstance(item, dict)] if isinstance(existing, list) else []
    dedupe_key = (report.get("context"), report.get("child_run_id"), report.get("path"))
    rows = [
        item
        for item in rows
        if (item.get("context"), item.get("child_run_id"), item.get("path")) != dedupe_key
    ]
    rows.append(report)
    attrs["artifact_ref_load_errors"] = rows
    task.attributes = attrs


def _child_task_json_path(task: SubAgentTask, child_id: str) -> Path | None:
    task_dir = _existing_local_path(getattr(task, "task_dir", ""))
    if task_dir is None:
        return None
    root = task_dir if task_dir.is_dir() else task_dir.parent
    candidate = root.parent / child_id / "task.json"
    return candidate if candidate.is_file() else None


def _existing_local_path(value: object) -> Path | None:
    text = str(value or "").strip()
    if not text or "://" in text:
        return None
    try:
        path = Path(text).expanduser()
    except OSError:
        return None
    return path if path.exists() else None


def _safe_path_name(text: str) -> str:
    try:
        return Path(str(text or "").strip()).name
    except OSError:
        return ""


def _path_has_suffix(path: Path, parts: tuple[str, ...]) -> bool:
    return len(path.parts) >= len(parts) and path.parts[-len(parts):] == parts


def _artifact_claim(item: dict[str, object], ref: str) -> str:
    summary = str(item.get("summary") or "").strip()
    if summary:
        return f"artifact produced: {summary}"
    kind = str(item.get("kind") or "artifact").strip() or "artifact"
    return f"{kind} artifact produced: {ref}"


# LLM: 将登记后的本地产物转为标准 EvidencePacket，并通过统一序列化器生成结果载荷。
# 函数用途: 为子代理登记的产物生成证据包，统一复用 serialize_evidence_packet。
def synthesize_artifact_evidence_packets(
    task: SubAgentTask,
    artifacts: list[dict[str, object]],
    now: float,
) -> list[dict[str, object]]:
    packets: list[dict[str, object]] = []
    for item in artifacts:
        ref = normalize_artifact_ref(task, artifact_ref(item))
        if not ref:
            continue
        packet = EvidencePacket(
            id=_new_id("evpkt"),
            claim=_artifact_claim(item, ref),
            checked_scope="runner_artifacts",
            artifact_refs=[ref],
            confidence=0.5,
            created_at=now,
        )
        task.evidence_packets.append(packet)
        task.artifact_refs = _merge_list(task.artifact_refs, packet.artifact_refs)
        packets.append(_packet_payload(packet))
    return packets


def merge_artifact_evidence(
    task: SubAgentTask,
    artifacts: list[dict[str, object]],
    evidence_packets: list[dict[str, object]],
    now: float,
) -> list[dict[str, object]]:
    artifacts = normalize_artifact_items(task, artifacts)
    if not evidence_packets:
        evidence_packets = synthesize_artifact_evidence_packets(task, artifacts, now)
    task.artifact_refs = _merge_list(
        task.artifact_refs,
        [ref for ref in (normalize_artifact_ref(task, artifact_ref(item)) for item in artifacts) if ref],
    )
    return evidence_packets
