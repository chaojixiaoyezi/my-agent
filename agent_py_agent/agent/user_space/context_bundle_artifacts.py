# LLM: 产物收尾只更新原上下文包引用；源 JSON 和 latest 用同一内存文本私有原子写，不重新构造工具清单。
# 模块用途: 工具循环结束后登记原工具输出引用，供恢复和人工核对。
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.json_io import (
    JsonObjectReadReport,
    read_json_object_report,
    write_private_text_file_atomic,
)
from ..memory_archive.compact_tool_output_refs import tool_output_source_refs
from . import kept_files
from .run_workspace import _identity_values
from .turn_file_source import LooseFirstTurnFile


@dataclass(frozen=True)
class MainContextBundleArtifactUpdateRequest:
    context_bundle_path: str
    workspace_root: str | Path
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""


# LLM: 仅消费匹配 request/run/task 的原工具输出索引；写入快照与 latest，错误保持结构化诊断。
# 函数用途: 将本轮工具产物引用合入原上下文包并原子保存。
def update_main_context_bundle_artifacts(request: MainContextBundleArtifactUpdateRequest) -> dict[str, Any]:
    path = Path(request.context_bundle_path)
    bundle_report = _read_bundle_report(path)
    payload = bundle_report.payload
    if not payload:
        result: dict[str, Any] = {"ok": False, "status": "missing_or_invalid_context_bundle", "artifact_count": 0}
        if bundle_report.load_error:
            result["load_error"] = bundle_report.load_error
        return result
    scope = _identity_values(request)
    if payload.get("tool_index_sources_complete") is False:
        return {"ok": False, "status": "incomplete_tool_index_sources", "artifact_count": 0}
    window = _tool_index_window(path, payload)
    refs = tool_output_source_refs(request.workspace_root, scope, **window) if _has_scope(scope) else []
    if not refs:
        return {"ok": True, "status": "no_matching_tool_output_artifacts", "artifact_count": 0}
    payload["artifact_refs"] = _merged_artifact_refs(payload.get("artifact_refs"), refs)
    text = _write_bundle(path, payload)
    _rewrite_latest_if_needed(path, text)
    return {"ok": True, "status": "updated", "artifact_count": len(refs)}


def _merged_artifact_refs(current: object, refs: list[dict[str, Any]]) -> dict[str, Any]:
    payload = current if isinstance(current, dict) else {}
    items = [item for item in payload.get("items", []) if isinstance(item, dict)]
    seen = {str(item.get("ref") or item.get("path") or "") for item in items}
    for ref in refs:
        path = str(ref.get("path") or "")
        if not path or path in seen:
            continue
        seen.add(path)
        items.append({
            "ref": path,
            "kind": "tool_output",
            "source": "tool_output_index",
            "tool": str(ref.get("tool") or ""),
            "call_id": str(ref.get("call_id") or ""),
            "scoped_call_id": str(ref.get("scoped_call_id") or ""),
            "sha256": str(ref.get("sha256") or ""),
            "size_bytes": int(ref.get("size_bytes", 0) or 0),
        })
    return {
        "items": items,
        "collection_phase": "post_tool_loop",
        "body_policy": "refs_only_read_explicitly",
    }


# LLM: 明确来源的包只读标记键中的索引，续接片继承首片起点；stat 失败也保留这些精确来源。
#   旧包没有来源完整性声明时仍维持原历史查找；不得把新包的空来源或坏标记转成历史枚举。
# 函数用途: 由上下文包的回合起点标记与窗口起点得出本次收尾的索引读取窗口。
def _tool_index_window(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    marks, since = payload.get("tool_index_marks"), payload.get("tool_index_since_ns")
    exact = payload.get("tool_index_sources_complete") is True
    if exact and not isinstance(marks, dict):
        raise ValueError("tool_index_sources_incomplete")
    window = {"index_paths": tuple(Path(item) for item in marks)} if exact else {}
    if not isinstance(marks, dict):
        return window
    try:
        since = since if type(since) is int else _bundle_source(path).mtime_ns()
    except OSError:
        return window
    payload["tool_index_since_ns"] = since
    return {**window, "marks": marks, "modified_since_ns": since}


def _has_scope(scope: dict[str, str]) -> bool:
    return any(scope.values())


def _packed_bundle(path: Path):
    # SA-5 的同一读口：散件不在才需要装入月段存储；坏件与其它 IO 错误照常报告。
    from . import read_packed_turn_file

    return read_packed_turn_file(path)


def _bundle_source(path: Path):
    from .turn_file_pack import TurnFileSource

    return TurnFileSource(path)


def _read_bundle_report(path: Path) -> JsonObjectReadReport:
    if path.name != "latest_context_bundle.json":
        from .kept_file_families import resolve_kept_path

        ref = resolve_kept_path(path)
        if ref is not None and kept_files.is_family_marked(ref.root, ref.family) and kept_files.exists(path):
            return read_json_object_report(path, context="context_bundle_artifacts.context_bundle")
    return read_json_object_report(_bundle_source(path), context="context_bundle_artifacts.context_bundle")


# LLM: 回写快照必须与首写同口径（私有 0600、temp+replace 原子），崩溃不留下半截 JSON；返回文本供 latest 复用。
# 函数用途: 以私有原子写替换快照 JSON，并返回序列化文本。
def _write_bundle(path: Path, payload: dict[str, Any]) -> str:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    write_private_text_file_atomic(path, text, ensure_parent_private=False)
    return text


# LLM: 数据库保管快照不另存 latest 副本（latest 即时间倒序首行）；磁盘散件模式仅在已有 latest 时用内存文本刷新。
# 函数用途: 磁盘散件模式下若同目录已有 latest 副本，用内存文本原子刷新它。
def _rewrite_latest_if_needed(path: Path, text: str) -> None:
    if kept_files.active_ref(path) is not None:
        return
    latest = path.parent / "latest_context_bundle.json"
    if latest.exists():
        write_private_text_file_atomic(latest, text, ensure_parent_private=False)


__all__ = ["MainContextBundleArtifactUpdateRequest", "update_main_context_bundle_artifacts"]
