# LLM: 上下文合同投影同一 run 的冻结事实；工具清单存为 owner 内容寻址引用，不能产生第二执行权威。
# 模块用途: 构造上下文包的范围、工具、产物与自检字段，支持新引用及旧快照读取。
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..common.value_parsing import text_value as _text
from .context_bundle_tool_manifest import build_snapshot_manifest_summary

# 主上下文捆的最大提示段 1600 字符：够放身份/范围/契约摘要，又不至于挤占实际对话预算。
MAIN_CONTEXT_BUNDLE_PROMPT_MAX_CHARS = 1600
MAIN_CONTEXT_BUNDLE_REQUIRED_FIELDS = [
    "identity",
    "scope",
    "run_scope",
    "tool_manifest",
    "acceptance_contract",
    "self_check",
]
# LLM: request.save 是快照与工具清单共同的落盘控制；不保存时所有合同构造必须无写入。
# 函数用途: 从原运行事实构造上下文合同段，保存时复用 owner 工具清单。
def main_context_contract_sections(
    request: Any,
    home_paths: Any | None,
    *,
    path_resolver: Any | None = None,
    archive_clean: bool = False,
) -> dict[str, Any]:
    return {
        "schema_policy": _schema_policy(),
        "owner_model": _owner_model(request, home_paths, path_resolver=path_resolver),
        "run_scope": _run_scope(request, path_resolver=path_resolver),
        "tool_manifest": _tool_manifest(request, home_paths, archive_clean=archive_clean),
        "artifact_refs": _artifact_refs(request),
        "acceptance_contract": _acceptance_contract(request),
        "prompt_budget": _prompt_budget(0),
    }


def finalize_context_bundle_contracts(
    bundle: dict[str, Any],
    prompt_section: str,
    *,
    path_resolver: Any | None = None,
) -> dict[str, Any]:
    result = dict(bundle)
    result["prompt_budget"] = _prompt_budget(len(prompt_section))
    result["self_check"] = _self_check(result, path_resolver=path_resolver)
    return result


def _schema_policy() -> dict[str, Any]:
    return {
        "schema": "main_context_bundle.v1",
        "version": 1,
        "required_fields": list(MAIN_CONTEXT_BUNDLE_REQUIRED_FIELDS),
        "required_reader_policy": "missing_required_field_sets_self_check_false_but_reader_must_degrade",
        "optional_reader_policy": "missing_optional_field_defaults_to_empty",
        "future_fields": "additive_only_until_v2",
    }


def _owner_model(request: Any, home_paths: Any | None, *, path_resolver: Any | None = None) -> dict[str, Any]:
    run_id = _text(getattr(request, "run_id", ""))  # absent: lightweight request objects may omit run_id
    return {
        "owner_type": _text(getattr(request, "owner_type", "")) or "main_agent",  # absent: lightweight request objects may omit owner_type
        "owner_id": _text(getattr(request, "owner_id", "")) or "root",  # absent: lightweight request objects may omit owner_id
        "root_run_id": _text(getattr(request, "root_run_id", "")) or run_id,  # absent: lightweight request objects may omit root_run_id
        "parent_run_id": _text(getattr(request, "parent_run_id", "")),  # absent: lightweight request objects may omit parent_run_id
        "task_workspace_refs": _task_workspace_refs(home_paths, path_resolver=path_resolver),
        "memory_scope": "main_agent_home",
    }


def _run_scope(request: Any, *, path_resolver: Any | None = None) -> dict[str, Any]:
    raw_root = Path(getattr(request, "root", "")).expanduser()  # absent: lightweight request objects may omit root
    root = Path(path_resolver.resolve_str(raw_root)) if path_resolver is not None else raw_root.resolve()
    raw_ws = getattr(request, "workspace_roots", ())  # absent: lightweight request objects may omit workspace_roots
    workspace_roots = _paths(raw_ws or (str(root),), base=root, path_resolver=path_resolver)
    raw_wb = getattr(request, "write_boundary", None)  # absent: lightweight request objects may omit write_boundary
    write_boundary = raw_wb if isinstance(raw_wb, dict) else {}
    allowed = _paths(
        write_boundary.get("allowed_write_roots") or workspace_roots or [root],
        base=root,
        path_resolver=path_resolver,
    )
    forbidden = _paths(write_boundary.get("forbidden_write_roots"), base=root, path_resolver=path_resolver)
    locked = _paths(write_boundary.get("locked_files"), base=root, path_resolver=path_resolver)
    return {
        "primary_workspace_root": str(root),
        "workspace_roots": [str(item) for item in workspace_roots],
        "allowed_write_roots": [str(item) for item in allowed],
        "forbidden_write_roots": [str(item) for item in forbidden],
        "locked_files": [str(item) for item in locked],
        "path_style": "windows" if os.name == "nt" else "posix",
        "permission_mode": "workspace_scoped",
    }


# LLM: 快照只存摘要（小字段 + manifest_sha256 + manifest_ref）；只有保存快照（request.save）时才把
#   完整清单按内容哈希写入本用户目录，同一工具集跨请求复用同一个文件，不保存则没有落盘副作用。
#   需要完整清单的读者走 context_bundle_tool_manifest.load_bundle_tool_manifest（传入快照文件自己的路径）。
# 函数用途: 生成快照的 tool_manifest 段：投影本 run 的不可变工具快照，并按需把完整清单落到本用户目录。
def _tool_manifest(request: Any, home_paths: Any | None, *, archive_clean: bool = False) -> dict[str, Any]:
    from ..tooling.models import ToolRuntimeSnapshot

    snapshot = getattr(request, "tool_runtime_snapshot", None)  # absent: lightweight request objects may omit tool_runtime_snapshot
    if not isinstance(snapshot, ToolRuntimeSnapshot):
        snapshot = ToolRuntimeSnapshot(
            run_id=_text(getattr(request, "run_id", "")),  # absent: lightweight request objects may omit run_id
            runtimes=(),
            available_tool_names=frozenset(),
            unavailable_tools=(),
            allowed_tools=None,
            owner_type=_owner_type(request),
        )
    raw_errors = getattr(request, "tool_runtime_errors", ())  # absent: lightweight request objects may omit tool_runtime_errors
    errors = [
        dict(item)
        for item in _sequence(raw_errors)
        if isinstance(item, dict)
    ]
    do_save = bool(getattr(request, "save", True))  # absent: lightweight request objects may omit save
    return build_snapshot_manifest_summary(
        snapshot, home_paths, errors, save=do_save, archive_clean=archive_clean,
    )


def _artifact_refs(request: Any) -> dict[str, Any]:
    items = [
        {"ref": ref, "kind": "artifact_ref", "source": "context_bundle_request"}
        for ref in _context_texts(getattr(request, "artifact_refs", ()))
    ]
    return {
        "items": items,
        "collection_phase": "pre_tool_loop",
        "body_policy": "refs_only_read_explicitly",
    }


def _acceptance_contract(request: Any) -> dict[str, Any]:
    attrs = getattr(request, "task_attributes", None) if isinstance(getattr(request, "task_attributes", None), dict) else {}
    items = _context_texts(attrs.get("acceptance"))
    constraints = _context_texts(attrs.get("constraints"))
    latest_tests = _context_texts(attrs.get("latest_tests"))
    return {
        "source_status": "explicit_from_task_attributes" if items or constraints or latest_tests else "not_recorded",
        "items": items,
        "constraints": constraints,
        "latest_tests": latest_tests,
    }


def _self_check(bundle: dict[str, Any], *, path_resolver: Any | None = None) -> dict[str, Any]:
    existing = bundle.get("self_check")
    cached_paths = None
    if isinstance(existing, dict) and isinstance(existing.get("checks"), list):
        cached = [
            item for item in existing["checks"]
            if isinstance(item, dict) and str(item.get("name") or "").endswith("_exists")
        ]
        if len(cached) == 4:
            cached_paths = cached
    checks = [
        *_required_field_checks(bundle),
        *(cached_paths if cached_paths is not None else _path_checks(bundle, path_resolver=path_resolver)),
        _prompt_budget_check(bundle),
    ]
    return {
        "ok": all(item["ok"] for item in checks if item["severity"] == "hard"),
        "checks": checks,
    }


def _required_field_checks(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": f"required_{field}",
            "ok": isinstance(bundle.get(field), dict) and bool(bundle.get(field)),
            "severity": "hard",
        }
        for field in MAIN_CONTEXT_BUNDLE_REQUIRED_FIELDS
        if field != "self_check"
    ]


def _path_checks(bundle: dict[str, Any], *, path_resolver: Any | None = None) -> list[dict[str, Any]]:
    workspace = _dict(bundle.get("workspace_refs"))
    recovery = _dict(bundle.get("recovery_refs"))
    return [
        _exists_check("workspace_root_exists", workspace.get("primary_workspace_root"), "hard", path_resolver),
        _exists_check("my_agent_home_exists", workspace.get("my_agent_home"), "soft", path_resolver),
        _exists_check("owner_memory_root_exists", workspace.get("owner_memory_root"), "soft", path_resolver),
        _exists_check("compact_applies_root_exists", recovery.get("compact_applies_root"), "soft", path_resolver),
    ]


def _prompt_budget_check(bundle: dict[str, Any]) -> dict[str, Any]:
    budget = _dict(bundle.get("prompt_budget"))
    actual = int(budget.get("prompt_section_chars", 0) or 0)
    maximum = int(budget.get("max_prompt_section_chars", MAIN_CONTEXT_BUNDLE_PROMPT_MAX_CHARS) or 0)
    return {"name": "prompt_section_within_budget", "ok": actual <= maximum, "severity": "hard"}


def _prompt_budget(chars: int) -> dict[str, Any]:
    return {
        "max_prompt_section_chars": MAIN_CONTEXT_BUNDLE_PROMPT_MAX_CHARS,
        "prompt_section_chars": int(chars),
        "full_json_policy": "persist_to_file_not_prompt",
    }


def _task_workspace_refs(home_paths: Any | None, *, path_resolver: Any | None = None) -> dict[str, str]:
    if home_paths is None:
        return {}
    owner_tasks_dir = getattr(home_paths, "owner_tasks_dir", None)  # absent: minimal home_paths fixtures may omit owner_tasks_dir
    if owner_tasks_dir is None:
        return {}
    resolved = (
        path_resolver.resolve_str(owner_tasks_dir)
        if path_resolver is not None
        else str(Path(owner_tasks_dir).resolve())
    )
    return {
        "owner_tasks_root": resolved,
    }


def _exists_check(name: str, value: object, severity: str, path_resolver: Any | None = None) -> dict[str, Any]:
    path = _text(value)
    if not path:
        ok = False
    elif path_resolver is not None:
        ok = path_resolver.exists_resolved(path)
    else:
        ok = Path(path).exists()
    return {"name": name, "ok": bool(ok), "severity": severity, "path": path}


def _paths(value: object, *, base: Path, path_resolver: Any | None = None) -> list[Path]:
    result: list[Path] = []
    for item in _sequence(value):
        raw = _text(item)
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = base / path
        resolved = (
            Path(path_resolver.resolve_str(path))
            if path_resolver is not None
            else path.resolve(strict=False)
        )
        if resolved not in result:
            result.append(resolved)
    return result


def _context_texts(value: object) -> list[str]:
    return [_text(item) for item in _sequence(value) if _text(item)]


def _sequence(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list | tuple | set):
        return list(value)
    return [value]


def _dict(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}

def _owner_type(request: Any) -> str:
    return _text(getattr(request, "owner_type", "")) or "main_agent"


__all__ = ["finalize_context_bundle_contracts", "main_context_contract_sections"]
